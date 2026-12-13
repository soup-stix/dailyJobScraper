import argparse
import html
import json
import os
import re
import smtplib
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any
import requests

TIMEOUT = 15
DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json",
}


@dataclass
class Job:
    uid: str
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


# --- JSON PATH & TEMPLATE HELPERS ---

def render_template(node: Any, context: dict[str, Any]) -> Any:
    """Safely substitutes {key} placeholders without breaking GraphQL or JSON braces."""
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
    """Resolves dot paths (e.g. 'location.name') and array projections ('items[].name')."""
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
    """Builds foreign-key lookup maps when an ATS normalizes entities separately."""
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
        return ", ".join(values)
    if isinstance(spec, str) and spec.startswith("@"):
        lookup_name, key_path = spec[1:].split(":", 1)
        key = get_by_path(item, key_path)
        return lookups.get(lookup_name, {}).get(str(key), "") if key is not None else ""

    val = get_by_path(item, spec)
    if isinstance(val, list):
        return ", ".join(str(v) for v in val if v)
    return str(val) if val is not None else ""


# --- DATE PARSING & AGE CALCULATION ---

def parse_age_hours(raw_date: str, now_utc: datetime) -> tuple[float | None, str]:
    """
    Converts ISO-8601 timestamps, epoch timestamps, or Workday relative strings
    into (age_in_hours, human_readable_label). Returns (None, '') if unavailable.
    """
    if not raw_date:
        return (None, "")

    text = raw_date.strip()
    lower = text.lower()

    # 1. Workday relative strings ("Posted Today", "Posted Yesterday", "Posted 3 Days Ago")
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

    # 2. Unix epoch timestamps (seconds or milliseconds, e.g., Lever createdAt)
    if re.fullmatch(r"\d+(\.\d+)?", text):
        ts = float(text)
        if ts > 1e11:
            ts /= 1000.0
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        age_hrs = max(0.0, (now_utc - dt).total_seconds() / 3600.0)
        return (age_hrs, format_age_label(age_hrs))

    # 3. ISO-8601 timestamps (Ashby, Greenhouse, SmartRecruiters)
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


# --- GENERIC FETCHER ---

def fetch_target(
    target: dict[str, Any],
    fetcher: dict[str, Any],
    company_order: int,
    debug: bool = False,
) -> list[Job]:
    slug = target["slug"]
    company = target["company"]
    ats = target["ats"]
    tier = int(target.get("tier", 999))
    ctx = {k: str(v) for k, v in target.items() if isinstance(v, (str, int, float))}

    url = render_template(fetcher["url_template"], ctx)
    headers = {**DEFAULT_HEADERS, **render_template(fetcher.get("headers", {}), ctx)}
    method = fetcher.get("method", "GET").upper()

    if debug:
        print(f"\n[DEBUG] [{company}] (Tier {tier}) {method} {url}")

    if method == "POST":
        body = render_template(fetcher.get("body_template", {}), ctx)
        if debug:
            print(f"[DEBUG] [{company}] Payload: {json.dumps(body)}")
        resp = requests.post(url, json=body, headers=headers, timeout=TIMEOUT)
    else:
        resp = requests.get(url, headers=headers, timeout=TIMEOUT)

    if debug:
        elapsed = resp.elapsed.total_seconds()
        print(f"[DEBUG] [{company}] Status: {resp.status_code} ({elapsed:.2f}s)")
        if not resp.ok or len(resp.text) <= 500:
            preview = resp.text
        else:
            preview = f"{resp.text[:500]}... [truncated, {len(resp.text)} chars total]"
        print(f"[DEBUG] [{company}] Result: {preview}")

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
                company=company,
                tier=tier,
                company_order=company_order,
                title=extract_field(item, fields.get("title"), lookups),
                team=extract_field(item, fields.get("team"), lookups),
                location=extract_field(item, fields.get("location"), lookups),
                workplace_type=extract_field(item, fields.get("workplace_type"), lookups) or "Unspecified",
                url=job_url,
                posted_at=extract_field(item, fields.get("posted_at"), lookups),
            )
        )
    return jobs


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
    """Lower index = higher location preference; unmatched locations sort last."""
    loc_l = f"{job.location} {job.workplace_type}".lower()
    for idx, kw in enumerate(loc_priority):
        if _has_keyword(loc_l, [kw]):
            return idx
    return len(loc_priority)


def company_group_sort_key(
    company_jobs: list[Job], loc_priority: list[str]
) -> tuple[int, int, int]:
    """Orders company sections by (company tier, best matching location rank, config order)."""
    first = company_jobs[0]
    best_loc = min(location_rank(j, loc_priority) for j in company_jobs)
    return (first.tier, best_loc, first.company_order)


def get_unseen_jobs(
    jobs: list[Job], db_path: str = "seen_jobs.db", dry_run: bool = False
) -> list[Job]:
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

            if dry_run:
                exists = conn.execute("SELECT 1 FROM seen WHERE uid = ?", (job.uid,)).fetchone()
                if not exists:
                    new_jobs.append(job)
            else:
                cur = conn.execute("INSERT OR IGNORE INTO seen (uid) VALUES (?)", (job.uid,))
                if cur.rowcount == 1:
                    new_jobs.append(job)
        return new_jobs


# --- OUTPUT HANDLERS ---

def print_digest(jobs: list[Job], loc_priority: list[str]) -> None:
    grouped = defaultdict(list)
    for job in jobs:
        grouped[job.company].append(job)

    ordered_groups = sorted(
        grouped.items(),
        key=lambda item: company_group_sort_key(item[1], loc_priority),
    )

    print(f"\n=== {len(jobs)} New Job Postings ===\n")
    for company, company_jobs in ordered_groups:
        sorted_jobs = sorted(
            company_jobs,
            key=lambda j: (location_rank(j, loc_priority), j.title.lower()),
        )
        tier = sorted_jobs[0].tier
        tier_label = f"[Tier {tier}] " if tier != 999 else ""
        print(f"{tier_label}{company} ({len(sorted_jobs)})")
        for j in sorted_jobs:
            team_tag = f" [{j.team}]" if j.team else ""
            age_tag = f" • {j.age_label}" if j.age_label else ""
            print(f"  - {j.title}{team_tag} | {j.location} ({j.workplace_type}){age_tag}")
            print(f"    {j.url}")
        print()


def send_email_digest(
    jobs: list[Job],
    recipient: str,
    sender: str,
    app_password: str,
    loc_priority: list[str],
) -> None:
    grouped = defaultdict(list)
    for job in jobs:
        grouped[job.company].append(job)

    ordered_groups = sorted(
        grouped.items(),
        key=lambda item: company_group_sort_key(item[1], loc_priority),
    )

    sections = []
    for company, company_jobs in ordered_groups:
        sorted_jobs = sorted(
            company_jobs,
            key=lambda j: (location_rank(j, loc_priority), j.title.lower()),
        )
        tier = sorted_jobs[0].tier
        tier_label = f"[Tier {tier}] " if tier != 999 else ""
        items = "".join(
            f"<li><a href='{html.escape(j.url)}'><b>{html.escape(j.title)}</b></a> "
            f"— {html.escape(j.location)} ({html.escape(j.workplace_type)})"
            f"{f' • <i>{html.escape(j.age_label)}</i>' if j.age_label else ''}</li>"
            for j in sorted_jobs
        )
        sections.append(
            f"<h3>{html.escape(tier_label + company)} ({len(sorted_jobs)})</h3><ul>{items}</ul>"
        )

    html_body = f"<h2>{len(jobs)} New Job Postings Today</h2>{''.join(sections)}"

    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"Daily Job Digest: {len(jobs)} new roles"
    msg["From"] = sender
    msg["To"] = recipient
    msg.attach(MIMEText(html_body, "html"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
        smtp.login(sender, app_password)
        smtp.send_message(msg)


# --- CLI & ENTRYPOINT ---

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Daily multi-ATS job scraper")
    parser.add_argument(
        "-m", "--mode",
        choices=["print", "email"],
        default="print",
        help="Delivery mode: 'print' to stdout or 'email' via Gmail SMTP (default: print)",
    )
    parser.add_argument(
        "-c", "--config",
        default="config.json",
        help="Path to JSON configuration file (default: config.json)",
    )
    parser.add_argument(
        "-l", "--location",
        nargs="+",
        help="Override location_keywords from CLI (e.g. -l chennai bengaluru remote)",
    )
    parser.add_argument(
        "--hours",
        type=float,
        help="Override max_age_hours from CLI (e.g. --hours 24 or --hours 72)",
    )
    parser.add_argument(
        "-a", "--all", "--no-exclude",
        dest="ignore_excludes",
        action="store_true",
        help="Bypass exclude lists and max_age_hours age limit (show all open roles)",
    )
    parser.add_argument(
        "--exclude-title",
        nargs="+",
        default=[],
        help="Extra title keywords to exclude for this run",
    )
    parser.add_argument(
        "--exclude-location",
        nargs="+",
        default=[],
        help="Extra location keywords to exclude for this run",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check for unseen jobs without writing them to seen_jobs.db",
    )
    parser.add_argument(
        "-d", "--debug",
        action="store_true",
        help="Print each URL hit, HTTP status, response snippet, and match counts",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    now_utc = datetime.now(timezone.utc)
    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    fetchers = config["fetchers"]
    default_filters = config.get("filters", {})
    loc_priority = default_filters.get("location_priority", [])

    new_matches: list[Job] = []
    for idx, target in enumerate(config["targets"]):
        ats = target["ats"]
        company = target["company"]
        if ats not in fetchers:
            print(f"[WARN] Unknown ATS '{ats}' for {company}")
            continue

        try:
            jobs = fetch_target(target, fetchers[ats], company_order=idx, debug=args.debug)
        except Exception as exc:
            print(f"[WARN] Failed {company} ({ats}): {exc}")
            continue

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
        unseen = get_unseen_jobs(matched, dry_run=args.dry_run)

        if args.debug:
            age_window = "OFF (--all)" if args.ignore_excludes else f"{active_filters.get('max_age_hours', 'none')}h"
            print(
                f"[DEBUG] [{company}] Max age: {age_window} | Counts -> "
                f"fetched: {len(jobs)}, matched: {len(matched)}, unseen: {len(unseen)}"
            )

        new_matches.extend(unseen)

    if not new_matches:
        if args.mode == "print":
            print("No new matching jobs found.")
    elif args.mode == "print":
        print_digest(new_matches, loc_priority)
    elif args.mode == "email":
        send_email_digest(
            new_matches,
            recipient=os.environ["ALERT_TO_EMAIL"],
            sender=os.environ["GMAIL_SENDER"],
            app_password=os.environ["GMAIL_APP_PASSWORD"],
            loc_priority=loc_priority,
        )