import argparse
import html
import json
import os
import re
import smtplib
import sqlite3
import threading
import time
import traceback
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
import requests
from requests.adapters import HTTPAdapter

TIMEOUT = 15
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json",
}
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"

DEFAULT_PROFILE: dict[str, Any] = {
    "target_role": "Software Engineer",
    "short_role_label": "Software Engineer",
    "years_of_experience": "relevant industry experience",
    "domain_focus": "tech stack overlap, domain relevance, and years of experience",
    "cover_letter_words": "150-190",
    "cover_letter_guidelines": "3 short paragraphs separated by blank lines. Reference only real experience, systems, and metrics from the candidate's resume—never invent skills or projects.",
    "digest_title": "Daily Job Digest",
    "email_subject_prefix": "Daily Job Digest",
    "gemini_models": [
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
        "gemini-2.0-flash",
        "gemini-2.0-flash-lite",
    ],
}


@dataclass
class Job:
    uid: str
    raw_id: str
    company: str
    tier: int
    company_order: int
    title: str
    team: str
    location: str
    workplace_type: str
    url: str
    posted_at: str = ""
    age_label: str = ""
    description: str = ""
    match_score: int | None = None
    match_summary: str = ""
    matching_skills: list[str] = field(default_factory=list)
    missing_skills: list[str] = field(default_factory=list)
    cover_letter: str = ""


@dataclass
class PipelineState:
    completed_stage: str = "init"
    stage_jobs: list[Job] = field(default_factory=list)
    stage_notes: list[str] = field(default_factory=list)
    failure_reason: str = ""


# --- THREAD-SAFE HTTP CLIENT WITH CONNECTION POOLING & PER-HOST PACING ---

class RateLimitedHttpClient:
    """Thread-safe HTTP client with per-thread keep-alive pools and per-host pacing."""

    def __init__(self, per_host_interval: float = 0.25, host_overrides: dict[str, float] | None = None):
        self.per_host_interval = per_host_interval
        self.host_overrides = host_overrides or {}
        self._local = threading.local()
        self._host_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._last_request_ts: dict[str, float] = {}
        self._guard = threading.Lock()

    def _get_session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            self._local.session = session
        return session

    def _pace_host(self, url: str) -> None:
        host = urlparse(url).netloc.lower()
        interval = self.host_overrides.get(host, self.per_host_interval)
        with self._guard:
            lock = self._host_locks[host]
        with lock:
            now = time.monotonic()
            last = self._last_request_ts.get(host, 0.0)
            wait = interval - (now - last)
            if wait > 0:
                time.sleep(wait)
            self._last_request_ts[host] = time.monotonic()

    def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        self._pace_host(url)
        return self._get_session().request(method, url, **kwargs)


HTTP = RateLimitedHttpClient(
    per_host_interval=0.25,
    host_overrides={"generativelanguage.googleapis.com": 4.2},
)


# --- JSON PATH, HTML & TEMPLATE HELPERS ---

def render_template(node: Any, context: dict[str, Any]) -> Any:
    if isinstance(node, str):
        for k, v in context.items():
            node = node.replace(f"{{{k}}}", str(v))
        return node
    if isinstance(node, list):
        return [render_template(item, context) for item in node]
    if isinstance(node, dict):
        return {k: render_template(v, context) for k, v in node.items()}
    return node


def get_by_path(obj: Any, path: str) -> Any:
    if not path or path == "$":
        return obj

    parts = path.split(".")
    curr = obj
    for idx, part in enumerate(parts):
        if curr is None:
            return None
        if part.endswith("[]"):
            key = part[:-2]
            items = curr.get(key, []) if isinstance(curr, dict) else []
            rest = ".".join(parts[idx + 1 :])
            return [get_by_path(el, rest) for el in items] if rest else items
        if isinstance(curr, dict):
            curr = curr.get(part)
        else:
            return None
    return curr


def build_lookups(raw_json: Any, lookup_specs: dict[str, Any]) -> dict[str, dict[str, str]]:
    lookups: dict[str, dict[str, str]] = {}
    for name, spec in lookup_specs.items():
        table: dict[str, str] = {}
        for row in get_by_path(raw_json, spec["items_path"]) or []:
            key = get_by_path(row, spec["key"])
            if key is None:
                continue
            val_fields = spec["value"] if isinstance(spec["value"], list) else [spec["value"]]
            resolved = next((get_by_path(row, vf) for vf in val_fields if get_by_path(row, vf)), "")
            table[str(key)] = str(resolved)
        lookups[name] = table
    return lookups


def extract_field(item: dict[str, Any], spec: Any, lookups: dict[str, dict[str, str]]) -> str:
    if not spec:
        return ""
    if isinstance(spec, list):
        values: list[str] = []
        for sub in spec:
            val = extract_field(item, sub, lookups)
            if val and val not in values:
                values.append(val)
        return "\n".join(values)
    if isinstance(spec, str) and spec.startswith("@"):
        lookup_name, key_path = spec[1:].split(":", 1)
        key = get_by_path(item, key_path)
        return lookups.get(lookup_name, {}).get(str(key), "") if key is not None else ""

    val = get_by_path(item, spec)
    if isinstance(val, list):
        return ", ".join(str(v) for v in val if v)
    return str(val) if val is not None else ""


def clean_html_text(raw: str) -> str:
    if not raw:
        return ""
    text = html.unescape(raw)
    text = re.sub(r"<(br|p|div|li|h[1-6])[^>]*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# --- DATE PARSING & AGE CALCULATION ---

def parse_age_hours(raw_date: str, now_utc: datetime) -> tuple[float | None, str]:
    if not raw_date:
        return (None, "")

    text = raw_date.strip()
    lower = text.lower()

    if "today" in lower:
        return (0.0, "Today")
    if "yesterday" in lower:
        return (24.0, "Yesterday")
    hour_match = re.search(r"(\d+)\+?\s*hours?\s*ago", lower)
    if hour_match:
        hrs = float(hour_match.group(1))
        return (hrs, f"{int(hrs)}h ago")
    day_match = re.search(r"(\d+)\+?\s*days?\s*ago", lower)
    if day_match:
        days = int(day_match.group(1))
        return (float(days * 24), f"{days}d ago")

    if re.fullmatch(r"\d+(\.\d+)?", text):
        ts = float(text)
        if ts > 1e11:
            ts /= 1000.0
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        age_hrs = max(0.0, (now_utc - dt).total_seconds() / 3600.0)
        return (age_hrs, format_age_label(age_hrs))

    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        dt = datetime.fromisoformat(f"{text}T23:59:59+00:00")
        if now_utc <= dt:
            return (0.0, "Today")
        age_hrs = (now_utc - dt).total_seconds() / 3600.0
        return (age_hrs, format_age_label(age_hrs))

    try:
        iso_str = text.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_hrs = max(0.0, (now_utc - dt.astimezone(timezone.utc)).total_seconds() / 3600.0)
        return (age_hrs, format_age_label(age_hrs))
    except ValueError:
        return (None, text)


def format_age_label(age_hrs: float) -> str:
    if age_hrs < 1.0:
        return "<1h ago"
    if age_hrs < 48.0:
        return f"{int(round(age_hrs))}h ago"
    return f"{int(age_hrs // 24)}d ago"


# --- ATS LIGHTWEIGHT LIST & TARGETED DETAIL FETCHERS ---

def fetch_target(
    target: dict[str, Any],
    fetcher: dict[str, Any],
    company_order: int,
    debug: bool = False,
) -> list[Job]:
    """Fetches lightweight job metadata ONLY (no descriptions downloaded here)."""
    slug = target["slug"]
    company = target["company"]
    ats = target["ats"]
    tier = int(target.get("tier", 999))
    ctx = {k: str(v) for k, v in target.items() if isinstance(v, (str, int, float))}

    url = render_template(fetcher["url_template"], ctx)
    headers = {**DEFAULT_HEADERS, **render_template(fetcher.get("headers", {}), ctx)}
    method = fetcher.get("method", "GET").upper()

    t0 = time.monotonic()
    if method == "POST":
        body = render_template(fetcher.get("body_template", {}), ctx)
        resp = HTTP.request("POST", url, json=body, headers=headers, timeout=TIMEOUT)
    else:
        resp = HTTP.request("GET", url, headers=headers, timeout=TIMEOUT)

    elapsed = time.monotonic() - t0
    if debug:
        print(f"[DEBUG] [{company}] (Tier {tier}) {method} {url} -> {resp.status_code} ({elapsed:.2f}s)")

    resp.raise_for_status()
    raw_json = resp.json()

    lookups = build_lookups(raw_json, fetcher.get("lookups", {}))
    postings = get_by_path(raw_json, fetcher.get("items_path", "$")) or []
    fields = fetcher["fields"]

    jobs: list[Job] = []
    for item in postings:
        if item.get("isListed") is False:
            continue

        job_id = extract_field(item, fields["id"], lookups)
        if not job_id:
            continue

        if "url_field" in fields:
            job_url = extract_field(item, fields["url_field"], lookups)
        else:
            job_url = render_template(fields["url_template"], {**ctx, "id": job_id})

        jobs.append(
            Job(
                uid=f"{ats}:{slug}:{job_id}",
                raw_id=job_id,
                company=company,
                tier=tier,
                company_order=company_order,
                title=extract_field(item, fields.get("title"), lookups),
                team=extract_field(item, fields.get("team"), lookups),
                location=extract_field(item, fields.get("location"), lookups).replace("\n", ", "),
                workplace_type=extract_field(item, fields.get("workplace_type"), lookups) or "Unspecified",
                url=job_url,
                posted_at=extract_field(item, fields.get("posted_at"), lookups),
            )
        )
    return jobs


def enrich_job_description(
    target: dict[str, Any],
    job: Job,
    fetcher: dict[str, Any],
    debug: bool = False,
) -> None:
    """Downloads full JD ONLY for a net-new job that already passed all filters."""
    if job.description or "detail_fetcher" not in fetcher:
        return

    detail_cfg = fetcher["detail_fetcher"]
    ctx = {
        **{k: str(v) for k, v in target.items() if isinstance(v, (str, int, float))},
        "id": job.raw_id,
    }
    url = render_template(detail_cfg["url_template"], ctx)
    headers = {**DEFAULT_HEADERS, **render_template(detail_cfg.get("headers", {}), ctx)}
    method = detail_cfg.get("method", "GET").upper()

    if method == "POST":
        body = render_template(detail_cfg.get("body_template", {}), ctx)
        resp = HTTP.request("POST", url, json=body, headers=headers, timeout=TIMEOUT)
    else:
        resp = HTTP.request("GET", url, headers=headers, timeout=TIMEOUT)
    resp.raise_for_status()
    raw_desc = extract_field(resp.json(), detail_cfg["description_field"], {})
    job.description = clean_html_text(raw_desc)
    if debug:
        print(f"[DEBUG] [{job.company}] Fetched JD ({len(job.description)} chars) for '{job.title}'")


# --- GEMINI RESUME MATCHER & COVER LETTER GENERATOR ---

_MODEL_LOCK = threading.Lock()


def resolve_gemini_models(
    api_key: str,
    preferred_models: list[str],
    debug: bool = False,
) -> list[str]:
    preferred = list(preferred_models) if preferred_models else list(DEFAULT_PROFILE["gemini_models"])
    try:
        resp = HTTP.request(
            "GET",
            f"{GEMINI_BASE_URL}/models",
            headers={"x-goog-api-key": api_key},
            timeout=10,
        )
        if resp.ok:
            available = {
                m.get("name", "").removeprefix("models/")
                for m in resp.json().get("models", [])
                if "generateContent" in m.get("supportedGenerationMethods", [])
            }
            matched = [m for m in preferred if m in available]
            if matched:
                if debug:
                    print(f"[DEBUG] Selected Gemini models: {matched}")
                return matched
    except Exception as exc:
        if debug:
            print(f"[DEBUG] Gemini model list lookup failed ({exc}); using config list.")
    return preferred


def evaluate_job_with_gemini(
    job: Job,
    resume_text: str,
    api_key: str,
    candidate_models: list[str],
    profile: dict[str, Any],
    debug: bool = False,
) -> None:
    target_role = profile.get("target_role", DEFAULT_PROFILE["target_role"])
    yoe = profile.get("years_of_experience", DEFAULT_PROFILE["years_of_experience"])
    domain_focus = profile.get("domain_focus", DEFAULT_PROFILE["domain_focus"])
    cl_words = profile.get("cover_letter_words", DEFAULT_PROFILE["cover_letter_words"])
    cl_guidelines = profile.get("cover_letter_guidelines", DEFAULT_PROFILE["cover_letter_guidelines"])

    jd_snippet = (job.description or "No detailed job description provided.")[:10000]
    prompt = f"""You are an expert technical recruiter and career coach evaluating a {target_role} candidate's resume against a job posting.

CANDIDATE RESUME:
{resume_text}

JOB POSTING:
Company: {job.company}
Role Title: {job.title}
Team: {job.team or 'Not specified'}
Location: {job.location} ({job.workplace_type})
Job Description:
{jd_snippet}

TASKS:
1. Score the candidate's fit from 0 to 100 based on {domain_focus} ({yoe}).
2. Write a crisp 1-2 sentence match_summary explaining why they are a strong or weak fit.
3. List up to 6 key matching_skills found in both the resume and JD.
4. List up to 4 missing_skills or potential gaps mentioned in the JD.
5. Write a tailored, authentic, high-impact cover_letter ({cl_words} words; {cl_guidelines}) addressed to the {job.company} Hiring Team."""

    base_gen_config: dict[str, Any] = {
        "temperature": 0.3,
        "maxOutputTokens": 1200,
        "responseMimeType": "application/json",
        "thinkingConfig": {"thinkingBudget": 0},
        "responseSchema": {
            "type": "OBJECT",
            "properties": {
                "match_score": {"type": "INTEGER"},
                "match_summary": {"type": "STRING"},
                "matching_skills": {"type": "ARRAY", "items": {"type": "STRING"}},
                "missing_skills": {"type": "ARRAY", "items": {"type": "STRING"}},
                "cover_letter": {"type": "STRING"},
            },
            "required": [
                "match_score",
                "match_summary",
                "matching_skills",
                "missing_skills",
                "cover_letter",
            ],
        },
    }

    last_error = "No candidate Gemini models available"
    with _MODEL_LOCK:
        models_snapshot = list(candidate_models)

    backoff_delays = [10]

    for model in models_snapshot:
        url = f"{GEMINI_BASE_URL}/models/{model}:generateContent"
        gen_config = dict(base_gen_config)
        if debug:
            print(f"[DEBUG] [{job.company}] Scoring '{job.title}' via {model}...")

        for attempt in range(2):
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": gen_config,
            }
            try:
                resp = HTTP.request(
                    "POST",
                    url,
                    headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
                    json=payload,
                    timeout=30,
                )
            except requests.RequestException as exc:
                last_error = f"Request error ({model}): {exc}"
                if attempt < len(backoff_delays):
                    time.sleep(backoff_delays[attempt])
                    continue
                break

            if resp.status_code == 404:
                last_error = f"404 Not Found for model '{model}'"
                with _MODEL_LOCK:
                    if model in candidate_models:
                        candidate_models.remove(model)
                break

            if resp.status_code == 400 and "thinking" in resp.text.lower() and "thinkingConfig" in gen_config:
                gen_config.pop("thinkingConfig", None)
                continue

            if resp.status_code in (429, 500, 502, 503, 504):
                last_error = f"HTTP {resp.status_code} ({model}): {resp.text[:200]}"
                if attempt < len(backoff_delays):
                    wait_s = backoff_delays[attempt]
                    if debug:
                        print(f"[DEBUG] [{job.company}] HTTP {resp.status_code} on {model}; retrying in {wait_s}s...")
                    time.sleep(wait_s)
                    continue
                with _MODEL_LOCK:
                    if model in candidate_models and len(candidate_models) > 1:
                        candidate_models.remove(model)
                        candidate_models.append(model)
                break

            if not resp.ok:
                last_error = f"HTTP {resp.status_code} ({model}): {resp.text[:300]}"
                break

            try:
                parts = resp.json()["candidates"][0]["content"]["parts"]
                text_parts = [p["text"] for p in parts if "text" in p and not p.get("thought")]
                parsed = json.loads(text_parts[-1])
            except Exception as exc:
                last_error = f"Parse error ({model}): {exc}"
                if attempt < len(backoff_delays):
                    time.sleep(2)
                    continue
                break

            job.match_score = max(0, min(100, int(parsed.get("match_score", 0))))
            job.match_summary = parsed.get("match_summary", "").strip()
            job.matching_skills = parsed.get("matching_skills", [])
            job.missing_skills = parsed.get("missing_skills", [])
            job.cover_letter = parsed.get("cover_letter", "").strip()
            return

    raise RuntimeError(last_error)


# --- FILTERING, RANKING & DEDUPLICATION ---

def _has_keyword(text: str, keywords: list[str]) -> bool:
    for kw in keywords:
        pattern = r"\b" + re.escape(kw.strip().lower()) + r"\b"
        if re.search(pattern, text):
            return True
    return False


def matches_preferences(
    job: Job,
    filters: dict[str, Any],
    now_utc: datetime,
    ignore_excludes: bool = False,
) -> bool:
    age_hrs, age_label = parse_age_hours(job.posted_at, now_utc)
    job.age_label = age_label

    max_age_hours = filters.get("max_age_hours")
    if not ignore_excludes and max_age_hours is not None and age_hrs is not None:
        if age_hrs > float(max_age_hours):
            return False

    title_kws = filters.get("title_keywords", [])
    exclude_title_kws = [] if ignore_excludes else filters.get("exclude_title_keywords", [])
    loc_kws = filters.get("location_keywords", [])
    exclude_loc_kws = [] if ignore_excludes else filters.get("exclude_location_keywords", [])

    title_l = job.title.lower()
    loc_l = f"{job.location} {job.workplace_type}".lower()

    if exclude_title_kws and _has_keyword(title_l, exclude_title_kws):
        return False
    if exclude_loc_kws and _has_keyword(loc_l, exclude_loc_kws):
        return False

    title_ok = not title_kws or _has_keyword(title_l, title_kws)
    loc_ok = not loc_kws or _has_keyword(loc_l, loc_kws)
    return title_ok and loc_ok


def location_rank(job: Job, loc_priority: list[str]) -> int:
    loc_l = f"{job.location} {job.workplace_type}".lower()
    for idx, kw in enumerate(loc_priority):
        if _has_keyword(loc_l, [kw]):
            return idx
    return len(loc_priority)


def job_sort_key(job: Job, loc_priority: list[str]) -> tuple[int, int, str]:
    score_key = -(job.match_score if job.match_score is not None else -1)
    return (score_key, location_rank(job, loc_priority), job.title.lower())


def company_group_sort_key(
    company_jobs: list[Job], loc_priority: list[str]
) -> tuple[int, int, int, int]:
    first = company_jobs[0]
    best_score = max((j.match_score if j.match_score is not None else -1) for j in company_jobs)
    best_loc = min(location_rank(j, loc_priority) for j in company_jobs)
    return (first.tier, -best_score, best_loc, first.company_order)


def filter_unseen_jobs(jobs: list[Job], db_path: str = "seen_jobs.db") -> list[Job]:
    seen_in_run: set[str] = set()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS seen (uid TEXT PRIMARY KEY, first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
        new_jobs = []
        for job in jobs:
            if job.uid in seen_in_run:
                continue
            seen_in_run.add(job.uid)
            exists = conn.execute("SELECT 1 FROM seen WHERE uid = ?", (job.uid,)).fetchone()
            if not exists:
                new_jobs.append(job)
        return new_jobs


def mark_jobs_seen(jobs: list[Job], db_path: str = "seen_jobs.db") -> None:
    if not jobs:
        return
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS seen (uid TEXT PRIMARY KEY, first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
        conn.executemany(
            "INSERT OR IGNORE INTO seen (uid) VALUES (?)",
            [(j.uid,) for j in jobs],
        )


# --- TERMINAL & COLLAPSIBLE HTML EMAIL RENDERERS ---

STAGE_LABELS = {
    "init": "Initialization",
    "metadata_scan": "Stage 1: Board Metadata Scan",
    "filter_dedup": "Stage 2: Title / Location / Deduplication Filter",
    "jd_ai_enrichment": "Stage 3: JD Download & AI Resume Scoring",
}


def build_plain_digest(
    jobs: list[Job],
    loc_priority: list[str],
    state: PipelineState | None = None,
) -> str:
    grouped = defaultdict(list)
    for job in jobs:
        grouped[job.company].append(job)

    ordered_groups = sorted(
        grouped.items(),
        key=lambda item: company_group_sort_key(item[1], loc_priority),
    )

    lines = [f"=== {len(jobs)} New Job Postings ==="]
    if state and (state.failure_reason or state.stage_notes):
        stage_name = STAGE_LABELS.get(state.completed_stage, state.completed_stage)
        lines.append(f"[PARTIAL RUN] Last Completed Stage: {stage_name}")
        if state.failure_reason:
            lines.append(f"[ERROR] {state.failure_reason}")
        for note in state.stage_notes:
            lines.append(f"[WARN] {note}")
    lines.append("")

    for company, company_jobs in ordered_groups:
        sorted_jobs = sorted(company_jobs, key=lambda j: job_sort_key(j, loc_priority))
        tier = sorted_jobs[0].tier
        tier_label = f"[Tier {tier}] " if tier != 999 else ""
        lines.append(f"{tier_label}{company} ({len(sorted_jobs)})")
        for j in sorted_jobs:
            team_tag = f" [{j.team}]" if j.team else ""
            age_tag = f" • {j.age_label}" if j.age_label else ""
            score_tag = f" [Match: {j.match_score}/100]" if j.match_score is not None else ""
            lines.append(f"  - {j.title}{team_tag} | {j.location} ({j.workplace_type}){age_tag}{score_tag}")
            lines.append(f"    {j.url}")
            if j.match_summary:
                lines.append(f"    Fit: {j.match_summary}")
            if j.matching_skills:
                lines.append(f"    Matched: {', '.join(j.matching_skills)}")
            if j.missing_skills:
                lines.append(f"    Gaps: {', '.join(j.missing_skills)}")
            if j.cover_letter:
                indented_cl = "\n".join(f"      {line}" for line in j.cover_letter.splitlines())
                lines.append(f"    Cover Letter:\n{indented_cl}")
        lines.append("")
    return "\n".join(lines)


def print_digest(
    jobs: list[Job],
    loc_priority: list[str],
    state: PipelineState | None = None,
) -> None:
    print("\n" + build_plain_digest(jobs, loc_priority, state))


def _score_pill_html(score: int | None) -> str:
    if score is None:
        return ""
    if score >= 80:
        bg, fg, border = "#dcfce7", "#166534", "#86efac"
    elif score >= 65:
        bg, fg, border = "#fef3c7", "#92400e", "#fcd34d"
    else:
        bg, fg, border = "#f1f5f9", "#475569", "#cbd5e1"
    return (
        f"<span style='display:inline-block; background-color:{bg}; color:{fg}; "
        f"border:1px solid {border}; padding:4px 10px; border-radius:999px; "
        f"font-size:12px; font-weight:700; letter-spacing:0.2px;'>{score}% Match</span>"
    )


def _tier_pill_html(tier: int) -> str:
    if tier == 999:
        return ""
    if tier == 1:
        bg, fg = "#dbeafe", "#1e40af"
    elif tier <= 3:
        bg, fg = "#e0e7ff", "#3730a3"
    else:
        bg, fg = "#f1f5f9", "#334155"
    return (
        f"<span style='display:inline-block; background-color:{bg}; color:{fg}; "
        f"padding:2px 8px; border-radius:4px; font-size:11px; font-weight:700; "
        f"text-transform:uppercase; letter-spacing:0.5px; vertical-align:middle; "
        f"margin-right:8px;'>Tier {tier}</span>"
    )


def _skill_pills_html(skills: list[str], kind: str) -> str:
    if not skills:
        return ""
    if kind == "match":
        bg, fg, border = "#ecfdf5", "#065f46", "#a7f3d0"
    else:
        bg, fg, border = "#fffbeb", "#92400e", "#fde68a"
    return "".join(
        f"<span style='display:inline-block; background-color:{bg}; color:{fg}; "
        f"border:1px solid {border}; padding:2px 8px; border-radius:4px; "
        f"font-size:11px; font-weight:600; margin:2px 4px 2px 0;'>{html.escape(s)}</span>"
        for s in skills
    )


def _cover_letter_paragraphs_html(text: str) -> str:
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]
    if not paragraphs:
        return ""
    blocks = []
    for idx, para in enumerate(paragraphs):
        margin = "0" if idx == len(paragraphs) - 1 else "0 0 12px 0"
        safe_para = html.escape(para).replace("\n", "<br>")
        blocks.append(
            f"<p style='margin:{margin}; font-size:14px; line-height:1.65; color:#1e293b;'>"
            f"{safe_para}</p>"
        )
    return "".join(blocks)


def _ai_insights_collapsible_html(j: Job) -> str:
    has_ai = bool(j.match_summary or j.matching_skills or j.missing_skills or j.cover_letter)
    if not has_ai:
        return ""

    fit_block = ""
    if j.match_summary:
        fit_block = (
            f"<div style='padding:10px 14px; background-color:#eff6ff; "
            f"border-left:3px solid #2563eb; border-radius:0 6px 6px 0; "
            f"font-size:13px; line-height:1.55; color:#1e3a8a;'>"
            f"<b>Resume Fit:</b> {html.escape(j.match_summary)}</div>"
        )

    skills_block = ""
    if j.matching_skills or j.missing_skills:
        rows = []
        if j.matching_skills:
            rows.append(
                f"<div style='margin-bottom:4px;'>"
                f"<span style='font-size:11px; font-weight:700; color:#475569; "
                f"text-transform:uppercase; margin-right:6px;'>Matched:</span>"
                f"{_skill_pills_html(j.matching_skills, 'match')}</div>"
            )
        if j.missing_skills:
            rows.append(
                f"<div>"
                f"<span style='font-size:11px; font-weight:700; color:#475569; "
                f"text-transform:uppercase; margin-right:6px;'>Gaps:</span>"
                f"{_skill_pills_html(j.missing_skills, 'gap')}</div>"
            )
        skills_block = f"<div style='margin-top:12px;'>{''.join(rows)}</div>"

    cover_letter_block = ""
    if j.cover_letter:
        cover_letter_block = (
            f"<table width='100%' cellpadding='0' cellspacing='0' border='0' "
            f"style='margin-top:14px; background-color:#ffffff; border:1px solid #cbd5e1; "
            f"border-radius:8px; border-collapse:separate;'>"
            f"<tr><td style='padding:8px 14px; background-color:#f1f5f9; "
            f"border-bottom:1px solid #e2e8f0; border-radius:7px 7px 0 0;'>"
            f"<table width='100%' cellpadding='0' cellspacing='0' border='0'><tr>"
            f"<td style='font-size:11px; font-weight:700; text-transform:uppercase; "
            f"letter-spacing:0.6px; color:#1e293b;'>Tailored Cover Letter</td>"
            f"<td align='right' style='font-size:11px; color:#64748b;'>Ready to copy &amp; paste</td>"
            f"</tr></table></td></tr>"
            f"<tr><td style='padding:12px 14px;'>"
            f"{_cover_letter_paragraphs_html(j.cover_letter)}"
            f"</td></tr></table>"
        )

    matched_count = len(j.matching_skills)
    subtitle_bits = []
    if matched_count:
        subtitle_bits.append(f"{matched_count} matched skills")
    if j.cover_letter:
        subtitle_bits.append("Cover letter")
    subtitle_text = " &bull; ".join(subtitle_bits) if subtitle_bits else "Fit &amp; cover letter"

    return (
        f"<details style='margin-top:14px; background-color:#f8fafc; border:1px solid #e2e8f0; "
        f"border-radius:8px;'>"
        f"<summary style='list-style:none; cursor:pointer; padding:9px 14px; "
        f"font-size:12px; font-weight:700; color:#1e40af; user-select:none;'>"
        f"<table width='100%' cellpadding='0' cellspacing='0' border='0'><tr>"
        f"<td valign='middle'>"
        f"<span class='chevron-closed' style='display:inline-block; width:14px; color:#2563eb;'>&#9656;</span>"
        f"<span class='chevron-open' style='display:none; width:14px; color:#2563eb;'>&#9662;</span>"
        f"AI Insights &amp; Tailored Cover Letter"
        f"</td>"
        f"<td align='right' valign='middle' style='font-size:11px; font-weight:500; color:#64748b;'>"
        f"{subtitle_text}</td>"
        f"</tr></table>"
        f"</summary>"
        f"<div style='padding:12px 14px 14px 14px; border-top:1px solid #e2e8f0;'>"
        f"{fit_block}{skills_block}{cover_letter_block}"
        f"</div>"
        f"</details>"
    )


def _status_banner_html(state: PipelineState | None) -> str:
    if not state or (not state.failure_reason and not state.stage_notes):
        return ""
    stage_name = html.escape(STAGE_LABELS.get(state.completed_stage, state.completed_stage))
    items: list[str] = [
        f"<div style='font-size:13px; font-weight:700; color:#92400e; margin-bottom:4px;'>"
        f"Partial Pipeline Digest &mdash; Completed through {stage_name}</div>"
    ]
    if state.failure_reason:
        items.append(
            f"<div style='font-size:12px; color:#78350f; margin-bottom:4px;'>"
            f"<b>Stage Issue:</b> {html.escape(state.failure_reason)}</div>"
        )
    if state.stage_notes:
        notes_preview = "; ".join(state.stage_notes[:4])
        if len(state.stage_notes) > 4:
            notes_preview += f" (+{len(state.stage_notes) - 4} more)"
        items.append(
            f"<div style='font-size:12px; color:#78350f;'>"
            f"<b>Notes:</b> {html.escape(notes_preview)}</div>"
        )
    return (
        f"<tr><td style='padding-top:14px;'>"
        f"<div style='background-color:#fffbeb; border:1px solid #fcd34d; "
        f"border-left:4px solid #f59e0b; border-radius:8px; padding:12px 16px;'>"
        f"{''.join(items)}</div></td></tr>"
    )


def build_html_digest(
    jobs: list[Job],
    loc_priority: list[str],
    profile: dict[str, Any],
    state: PipelineState | None = None,
) -> str:
    grouped = defaultdict(list)
    for job in jobs:
        grouped[job.company].append(job)

    ordered_groups = sorted(
        grouped.items(),
        key=lambda item: company_group_sort_key(item[1], loc_priority),
    )

    digest_title = html.escape(profile.get("digest_title", DEFAULT_PROFILE["digest_title"]))
    role_label = html.escape(profile.get("short_role_label", DEFAULT_PROFILE["short_role_label"]))
    date_str = datetime.now().strftime("%b %d, %Y")
    scored_vals = [j.match_score for j in jobs if j.match_score is not None]
    top_score_str = f"{max(scored_vals)}%" if scored_vals else "Unscored"
    tier1_count = sum(1 for j in jobs if j.tier == 1)

    company_sections: list[str] = []
    for company, company_jobs in ordered_groups:
        sorted_jobs = sorted(company_jobs, key=lambda j: job_sort_key(j, loc_priority))
        tier = sorted_jobs[0].tier
        role_word = "role" if len(sorted_jobs) == 1 else "roles"

        comp_scores = [j.match_score for j in sorted_jobs if j.match_score is not None]
        comp_top_badge = ""
        if comp_scores:
            comp_top_badge = (
                f"<span style='display:inline-block; background-color:#eff6ff; color:#1d4ed8; "
                f"border:1px solid #bfdbfe; padding:2px 8px; border-radius:999px; "
                f"font-size:11px; font-weight:700; margin-right:8px;'>Top {max(comp_scores)}%</span>"
            )

        cards: list[str] = []
        for j in sorted_jobs:
            meta_parts = [html.escape(j.location or "Location Unspecified")]
            if j.workplace_type and j.workplace_type != "Unspecified":
                meta_parts.append(html.escape(j.workplace_type))
            if j.team:
                meta_parts.append(html.escape(j.team))
            if j.age_label:
                meta_parts.append(f"<b>{html.escape(j.age_label)}</b>")
            meta_line = " &nbsp;&bull;&nbsp; ".join(meta_parts)

            safe_url = html.escape(j.url)
            safe_title = html.escape(j.title)

            score_html = _score_pill_html(j.match_score)
            score_block = f"<div style='margin-bottom:8px;'>{score_html}</div>" if score_html else ""
            right_cell = (
                f"<td align='right' valign='top' width='150' style='padding-left:12px;'>"
                f"{score_block}"
                f"<a href='{safe_url}' target='_blank' style='display:inline-block; "
                f"background-color:#2563eb; color:#ffffff; font-size:13px; font-weight:600; "
                f"text-decoration:none; padding:8px 14px; border-radius:6px; "
                f"white-space:nowrap;'>Apply Now &rarr;</a>"
                f"</td>"
            )

            ai_drawer = _ai_insights_collapsible_html(j)

            footer_strip = (
                f"<div style='margin-top:12px; padding-top:10px; border-top:1px dashed #e2e8f0; "
                f"font-size:11px; color:#64748b; word-break:break-all;'>"
                f"Direct link: <a href='{safe_url}' target='_blank' "
                f"style='color:#2563eb; text-decoration:underline;'>{safe_url}</a></div>"
            )

            cards.append(
                f"<table width='100%' cellpadding='0' cellspacing='0' border='0' "
                f"style='background-color:#ffffff; border:1px solid #e2e8f0; border-radius:10px; "
                f"margin-bottom:14px; border-collapse:separate;'>"
                f"<tr><td style='padding:16px 18px;'>"
                f"<table width='100%' cellpadding='0' cellspacing='0' border='0'><tr>"
                f"<td valign='top'>"
                f"<a href='{safe_url}' target='_blank' style='font-size:16px; font-weight:700; "
                f"color:#0f172a; text-decoration:none; line-height:1.35;'>{safe_title}</a>"
                f"<div style='margin-top:5px; font-size:13px; color:#64748b; line-height:1.4;'>"
                f"{meta_line}</div>"
                f"</td>"
                f"{right_cell}"
                f"</tr></table>"
                f"{ai_drawer}{footer_strip}"
                f"</td></tr></table>"
            )

        company_sections.append(
            f"<details open style='margin-top:22px; background-color:#f8fafc; "
            f"border:1px solid #cbd5e1; border-radius:12px;'>"
            f"<summary style='list-style:none; cursor:pointer; padding:12px 16px; "
            f"background-color:#ffffff; border-radius:11px; user-select:none;'>"
            f"<table width='100%' cellpadding='0' cellspacing='0' border='0'><tr>"
            f"<td valign='middle'>"
            f"<span class='chevron-open' style='display:inline-block; width:16px; font-size:14px; "
            f"color:#475569; vertical-align:middle;'>&#9662;</span>"
            f"<span class='chevron-closed' style='display:none; width:16px; font-size:14px; "
            f"color:#475569; vertical-align:middle;'>&#9656;</span>"
            f"{_tier_pill_html(tier)}"
            f"<span style='font-size:17px; font-weight:700; color:#0f172a; vertical-align:middle;'>"
            f"{html.escape(company)}</span>"
            f"</td>"
            f"<td align='right' valign='middle' style='font-size:12px; font-weight:600; color:#64748b;'>"
            f"{comp_top_badge}{len(sorted_jobs)} {role_word}"
            f"</td>"
            f"</tr></table>"
            f"</summary>"
            f"<div style='padding:14px 14px 2px 14px; border-top:1px solid #e2e8f0;'>"
            f"{''.join(cards)}"
            f"</div>"
            f"</details>"
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{digest_title}</title>
<style>
  details > summary {{ list-style: none; cursor: pointer; }}
  details > summary::-webkit-details-marker {{ display: none; }}
  details[open] > summary .chevron-closed {{ display: none !important; }}
  details[open] > summary .chevron-open {{ display: inline-block !important; }}
  details:not([open]) > summary .chevron-open {{ display: none !important; }}
  details:not([open]) > summary .chevron-closed {{ display: inline-block !important; }}
</style>
</head>
<body style="margin:0; padding:0; background-color:#f1f5f9; font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif; color:#0f172a;">
  <table width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color:#f1f5f9; padding:24px 12px;">
    <tr>
      <td align="center">
        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:680px;">
          <tr>
            <td style="background-color:#0f172a; border-radius:12px; padding:24px 26px; color:#ffffff;">
              <div style="font-size:11px; font-weight:700; text-transform:uppercase; letter-spacing:1px; color:#93c5fd;">
                Automated Career Pipeline &bull; {html.escape(date_str)}
              </div>
              <h1 style="margin:6px 0 14px 0; font-size:22px; font-weight:700; color:#ffffff; line-height:1.3;">
                {len(jobs)} New {role_label} Opportunities Found
              </h1>
              <table width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color:#1e293b; border-radius:8px;">
                <tr>
                  <td width="33%" style="padding:10px 14px; border-right:1px solid #334155;">
                    <div style="font-size:11px; color:#94a3b8; text-transform:uppercase;">New Matches</div>
                    <div style="font-size:16px; font-weight:700; color:#ffffff; margin-top:2px;">{len(jobs)}</div>
                  </td>
                  <td width="33%" style="padding:10px 14px; border-right:1px solid #334155;">
                    <div style="font-size:11px; color:#94a3b8; text-transform:uppercase;">Top Fit Score</div>
                    <div style="font-size:16px; font-weight:700; color:#4ade80; margin-top:2px;">{top_score_str}</div>
                  </td>
                  <td width="34%" style="padding:10px 14px;">
                    <div style="font-size:11px; color:#94a3b8; text-transform:uppercase;">Tier 1 Roles</div>
                    <div style="font-size:16px; font-weight:700; color:#60a5fa; margin-top:2px;">{tier1_count}</div>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          {_status_banner_html(state)}
          <tr>
            <td>
              {''.join(company_sections)}
            </td>
          </tr>
          <tr>
            <td align="center" style="padding:20px 10px 8px 10px; font-size:12px; color:#94a3b8;">
              Ranked by Company Tier &rarr; Resume Fit Score &rarr; Location Preference
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


def send_email_digest(
    jobs: list[Job],
    recipient: str,
    sender: str,
    app_password: str,
    loc_priority: list[str],
    profile: dict[str, Any],
    state: PipelineState | None = None,
) -> None:
    plain_body = build_plain_digest(jobs, loc_priority, state)
    html_body = build_html_digest(jobs, loc_priority, profile, state)

    is_partial = bool(state and (state.failure_reason or state.stage_notes))
    prefix = "[Partial] " if is_partial else ""
    subj_prefix = profile.get("email_subject_prefix", DEFAULT_PROFILE["email_subject_prefix"])

    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"{prefix}{subj_prefix}: {len(jobs)} new roles"
    msg["From"] = sender
    msg["To"] = recipient
    msg.attach(MIMEText(plain_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
        smtp.login(sender, app_password)
        smtp.send_message(msg)


# --- CLI & ENTRYPOINT ---

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Daily multi-ATS job scraper with AI resume matching")
    parser.add_argument("-m", "--mode", choices=["print", "email"], default="print")
    parser.add_argument("-c", "--config", default="config.json", help="Path to config.json")
    parser.add_argument("-r", "--resume", default="resume.txt", help="Path to resume text file")
    parser.add_argument("-l", "--location", nargs="+", help="Override location_keywords")
    parser.add_argument("--hours", type=float, help="Override max_age_hours")
    parser.add_argument("--min-score", type=int, help="Minimum AI match score (0-100) to include")
    parser.add_argument("--workers", type=int, default=10, help="Concurrent board fetch workers (default: 10)")
    parser.add_argument("--skip-ai", action="store_true", help="Skip Gemini scoring & cover letters")
    parser.add_argument("--save-html", default="", help="Optional path to save HTML preview")
    parser.add_argument(
        "-a", "--all", "--no-exclude",
        dest="ignore_excludes",
        action="store_true",
        help="Bypass exclude lists and max_age_hours",
    )
    parser.add_argument("--exclude-title", nargs="+", default=[])
    parser.add_argument("--exclude-location", nargs="+", default=[])
    parser.add_argument("--dry-run", action="store_true", help="Do not write to seen_jobs.db")
    parser.add_argument("-d", "--debug", action="store_true", help="Verbose debug logging")
    return parser.parse_args()


if __name__ == "__main__":
    run_start = time.monotonic()
    args = parse_args()
    now_utc = datetime.now(timezone.utc)
    state = PipelineState()
    loc_priority: list[str] = []
    profile: dict[str, Any] = dict(DEFAULT_PROFILE)

    try:
        config = json.loads(Path(args.config).read_text(encoding="utf-8"))
        profile = {**DEFAULT_PROFILE, **config.get("profile", {})}
        fetchers = config["fetchers"]
        default_filters = config.get("filters", {})
        loc_priority = default_filters.get("location_priority", [])
        min_score = args.min_score if args.min_score is not None else default_filters.get("min_match_score", 0)

        resume_text = ""
        gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not args.skip_ai:
            resume_path = Path(args.resume)
            if resume_path.exists():
                resume_text = resume_path.read_text(encoding="utf-8").strip()
            else:
                msg = f"Resume file '{args.resume}' not found; AI scoring skipped."
                print(f"[WARN] {msg}")
                state.stage_notes.append(msg)
            if not gemini_key:
                msg = "GEMINI_API_KEY env var is missing; AI scoring skipped."
                print(f"[WARN] {msg}")
                state.stage_notes.append(msg)

        use_ai = bool(resume_text and gemini_key and not args.skip_ai)

        # --- STAGE 1: Lightweight Metadata Scan across all boards ---
        fetch_start = time.monotonic()
        targets = config["targets"]
        fetched_by_idx: dict[int, list[Job]] = {}

        def _fetch_worker(idx: int, target: dict[str, Any]) -> tuple[int, list[Job]]:
            ats = target["ats"]
            company = target["company"]
            if ats not in fetchers:
                warn = f"Unknown ATS '{ats}' for {company}"
                print(f"[WARN] {warn}")
                state.stage_notes.append(warn)
                return (idx, [])
            try:
                return (idx, fetch_target(target, fetchers[ats], company_order=idx, debug=args.debug))
            except Exception as exc:
                warn = f"Board fetch failed for {company} ({ats}): {exc}"
                print(f"[WARN] {warn}")
                state.stage_notes.append(warn)
                return (idx, [])

        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futures = [pool.submit(_fetch_worker, idx, t) for idx, t in enumerate(targets)]
            for fut in as_completed(futures):
                idx, jobs = fut.result()
                fetched_by_idx[idx] = jobs

        target_by_idx = dict(enumerate(targets))
        raw_jobs_ordered = [
            job for idx in range(len(targets)) for job in fetched_by_idx.get(idx, [])
        ]
        state.completed_stage = "metadata_scan"
        state.stage_jobs = raw_jobs_ordered

        # --- STAGE 2: Filter & Deduplicate BEFORE downloading any JDs ---
        all_matched: list[Job] = []
        for idx in range(len(targets)):
            target = target_by_idx[idx]
            jobs = fetched_by_idx.get(idx, [])

            active_filters = {**default_filters, **target.get("filters", {})}
            if args.location:
                active_filters["location_keywords"] = args.location
            if args.hours is not None:
                active_filters["max_age_hours"] = args.hours
            if args.exclude_title:
                active_filters["exclude_title_keywords"] = (
                    active_filters.get("exclude_title_keywords", []) + args.exclude_title
                )
            if args.exclude_location:
                active_filters["exclude_location_keywords"] = (
                    active_filters.get("exclude_location_keywords", []) + args.exclude_location
                )

            matched = [
                j for j in jobs
                if matches_preferences(j, active_filters, now_utc, ignore_excludes=args.ignore_excludes)
            ]
            all_matched.extend(matched)

        unseen_jobs = filter_unseen_jobs(all_matched)
        state.completed_stage = "filter_dedup"
        state.stage_jobs = list(unseen_jobs)

        fetch_elapsed = time.monotonic() - fetch_start
        if args.debug:
            print(
                f"[DEBUG] Metadata scan: {len(raw_jobs_ordered)} total roles -> {len(all_matched)} matched -> "
                f"{len(unseen_jobs)} unseen (fetching JDs for {len(unseen_jobs)}/{len(raw_jobs_ordered)} roles) "
                f"in {fetch_elapsed:.2f}s"
            )

        # --- STAGE 3: Download JDs & Score with Gemini for Unseen Filtered Matches ---
        ai_start = time.monotonic()
        unseen_queue: list[tuple[dict[str, Any], Job]] = [
            (target_by_idx[j.company_order], j) for j in unseen_jobs
        ]

        if use_ai and unseen_queue:
            candidate_models = resolve_gemini_models(
                gemini_key,
                preferred_models=profile.get("gemini_models", DEFAULT_PROFILE["gemini_models"]),
                debug=args.debug,
            )
            ai_errors: list[str] = []

            def _ai_worker(item: tuple[dict[str, Any], Job]) -> Job:
                target, job = item
                try:
                    enrich_job_description(target, job, fetchers[target["ats"]], debug=args.debug)
                except Exception as exc:
                    warn = f"JD fetch failed for {job.company} - {job.title}: {exc}"
                    print(f"[WARN] {warn}")
                    ai_errors.append(warn)

                try:
                    evaluate_job_with_gemini(
                        job, resume_text, gemini_key, candidate_models, profile, debug=args.debug
                    )
                except Exception as exc:
                    warn = f"AI scoring failed for {job.company} - {job.title}: {exc}"
                    print(f"[WARN] {warn}")
                    ai_errors.append(warn)
                return job

            with ThreadPoolExecutor(max_workers=1) as ai_pool:
                evaluated_jobs = list(ai_pool.map(_ai_worker, unseen_queue))

            if ai_errors:
                state.stage_notes.extend(ai_errors)
        else:
            evaluated_jobs = list(unseen_jobs)

        if not args.dry_run:
            completed_for_db = [
                j for j in evaluated_jobs if (not use_ai or j.match_score is not None)
            ]
            mark_jobs_seen(completed_for_db)

        final_matches: list[Job] = []
        for job in evaluated_jobs:
            if job.match_score is None or job.match_score >= min_score or args.ignore_excludes:
                final_matches.append(job)
            elif args.debug:
                print(
                    f"[DEBUG] [{job.company}] Dropped '{job.title}' "
                    f"(score {job.match_score} < min_match_score {min_score})"
                )

        state.completed_stage = "jd_ai_enrichment"
        state.stage_jobs = final_matches

        if args.debug:
            ai_elapsed = time.monotonic() - ai_start
            total_elapsed = time.monotonic() - run_start
            print(f"[DEBUG] AI stage: {ai_elapsed:.2f}s | Total runtime: {total_elapsed:.2f}s")

    except Exception as exc:
        state.failure_reason = f"{type(exc).__name__}: {exc}"
        print(f"[ERROR] Pipeline aborted after {state.completed_stage}: {state.failure_reason}")
        if args.debug:
            traceback.print_exc()

    finally:
        deliverable_jobs = state.stage_jobs

        if args.save_html and deliverable_jobs:
            Path(args.save_html).write_text(
                build_html_digest(deliverable_jobs, loc_priority, profile, state=state),
                encoding="utf-8",
            )
            print(f"Saved HTML preview to {args.save_html}")

        if not deliverable_jobs:
            if args.mode == "print":
                print("No matching jobs available from completed stages.")
        elif args.mode == "print":
            print_digest(deliverable_jobs, loc_priority, state=state)
        elif args.mode == "email":
            send_email_digest(
                deliverable_jobs,
                recipient=os.environ["ALERT_TO_EMAIL"],
                sender=os.environ["GMAIL_SENDER"],
                app_password=os.environ["GMAIL_APP_PASSWORD"],
                loc_priority=loc_priority,
                profile=profile,
                state=state,
            )