# import html
# import os
# import smtplib
# import sqlite3
# from collections import defaultdict
# from dataclasses import dataclass
# from email.mime.multipart import MIMEMultipart
# from email.mime.text import MIMEText
# import requests

# TIMEOUT = 15

# @dataclass
# class Job:
#     uid: str
#     company: str
#     title: str
#     team: str
#     location: str
#     workplace_type: str
#     url: str


# # --- 1. ATS ADAPTERS ---

# def fetch_ashby(company: str, slug: str) -> list[Job]:
#     url = "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobBoardWithTeams"
#     payload = {
#         "operationName": "ApiJobBoardWithTeams",
#         "variables": {"organizationHostedJobsPageName": slug},
#         "query": """
#         query ApiJobBoardWithTeams($organizationHostedJobsPageName: String!) {
#           jobBoard: jobBoardWithTeams(
#             organizationHostedJobsPageName: $organizationHostedJobsPageName
#           ) {
#             teams { id name externalName }
#             jobPostings {
#               id title teamId locationName workplaceType
#               secondaryLocations { locationName }
#             }
#           }
#         }
#         """,
#     }
#     board = requests.post(url, json=payload, timeout=TIMEOUT).json()["data"]["jobBoard"]
#     teams = {t["id"]: (t["externalName"] or t["name"]) for t in board["teams"]}

#     jobs = []
#     for p in board["jobPostings"]:
#         locs = [p["locationName"]] + [
#             s["locationName"] for s in p.get("secondaryLocations", [])
#         ]
#         jobs.append(
#             Job(
#                 uid=f"ashby:{slug}:{p['id']}",
#                 company=company,
#                 title=p["title"],
#                 team=teams.get(p["teamId"], ""),
#                 location=", ".join(filter(None, locs)),
#                 workplace_type=p.get("workplaceType") or "Unspecified",
#                 url=f"https://jobs.ashbyhq.com/{slug}/{p['id']}",
#             )
#         )
#     return jobs


# def fetch_greenhouse(company: str, slug: str) -> list[Job]:
#     url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"
#     data = requests.get(url, timeout=TIMEOUT).json()
#     return [
#         Job(
#             uid=f"greenhouse:{slug}:{p['id']}",
#             company=company,
#             title=p["title"],
#             team="",
#             location=p.get("location", {}).get("name", ""),
#             workplace_type="Unspecified",
#             url=p["absolute_url"],
#         )
#         for p in data.get("jobs", [])
#     ]


# def fetch_lever(company: str, slug: str) -> list[Job]:
#     url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
#     data = requests.get(url, timeout=TIMEOUT).json()
#     return [
#         Job(
#             uid=f"lever:{slug}:{p['id']}",
#             company=company,
#             title=p["text"],
#             team=p.get("categories", {}).get("team", ""),
#             location=p.get("categories", {}).get("location", ""),
#             workplace_type=p.get("workplaceType", "Unspecified"),
#             url=p["hostedUrl"],
#         )
#         for p in data
#     ]


# # --- 2. FILTERING & DEDUPLICATION ---

# def matches_preferences(job: Job, title_keywords: list[str], location_keywords: list[str]) -> bool:
#     title_l = job.title.lower()
#     loc_l = f"{job.location} {job.workplace_type}".lower()

#     title_ok = not title_keywords or any(kw.lower() in title_l for kw in title_keywords)
#     loc_ok = not location_keywords or any(kw.lower() in loc_l for kw in location_keywords)
#     return title_ok and loc_ok


# def get_unseen_jobs(jobs: list[Job], db_path: str = "seen_jobs.db") -> list[Job]:
#     with sqlite3.connect(db_path) as conn:
#         conn.execute(
#             "CREATE TABLE IF NOT EXISTS seen (uid TEXT PRIMARY KEY, first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
#         )
#         new_jobs = []
#         for job in jobs:
#             cur = conn.execute("INSERT OR IGNORE INTO seen (uid) VALUES (?)", (job.uid,))
#             if cur.rowcount == 1:
#                 new_jobs.append(job)
#         return new_jobs


# # --- 3. HTML EMAIL DIGEST ---

# def send_email_digest(jobs: list[Job], recipient: str, sender: str, app_password: str) -> None:
#     grouped = defaultdict(list)
#     for job in jobs:
#         grouped[job.company].append(job)

#     sections = []
#     for company, company_jobs in sorted(grouped.items()):
#         items = "".join(
#             f"<li><a href='{html.escape(j.url)}'><b>{html.escape(j.title)}</b></a> "
#             f"— {html.escape(j.location)} ({html.escape(j.workplace_type)})</li>"
#             for j in company_jobs
#         )
#         sections.append(f"<h3>{html.escape(company)} ({len(company_jobs)})</h3><ul>{items}</ul>")

#     html_body = f"<h2>{len(jobs)} New Job Postings Today</h2>{''.join(sections)}"

#     msg = MIMEMultipart("alternative")
#     msg["Subject"] = f"Daily Job Digest: {len(jobs)} new roles"
#     msg["From"] = sender
#     msg["To"] = recipient
#     msg.attach(MIMEText(html_body, "html"))

#     with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
#         smtp.login(sender, app_password)
#         smtp.send_message(msg)


# # --- 4. ORCHESTRATOR ---

# TARGETS = [
#     ("ashby", "Replit", "replit"),
#     ("ashby", "Linear", "linear"),
#     ("greenhouse", "Stripe", "stripe"),
#     ("lever", "Mistral", "mistral"),
# ]

# FETCHERS = {
#     "ashby": fetch_ashby,
#     "greenhouse": fetch_greenhouse,
#     "lever": fetch_lever,
# }

# if __name__ == "__main__":
#     all_jobs = []
#     for ats, company, slug in TARGETS:
#         try:
#             all_jobs.extend(FETCHERS[ats](company, slug))
#         except Exception as exc:
#             print(f"[WARN] Failed {company} ({ats}): {exc}")

#     filtered = [
#         j for j in all_jobs
#         if matches_preferences(
#             j,
#             title_keywords=["software", "backend", "full stack", "ai", "engineer"],
#             location_keywords=["remote", "india", "bengaluru", "chennai"],
#         )
#     ]

#     new_jobs = get_unseen_jobs(filtered)
#     if new_jobs:
#         send_email_digest(
#             new_jobs,
#             recipient=os.environ["ALERT_TO_EMAIL"],
#             sender=os.environ["GMAIL_SENDER"],
#             app_password=os.environ["GMAIL_APP_PASSWORD"],
#         )

import argparse
import html
import json
import os
import re
import smtplib
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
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
    """Builds foreign-key lookup maps (e.g., Ashby teamId -> team name)."""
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


def matches_preferences(job: Job, filters: dict[str, list[str]]) -> bool:
    title_kws = filters.get("title_keywords", [])
    exclude_title_kws = filters.get("exclude_title_keywords", [])
    loc_kws = filters.get("location_keywords", [])
    exclude_loc_kws = filters.get("exclude_location_keywords", [])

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
            print(f"  - {j.title}{team_tag} | {j.location} ({j.workplace_type})")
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
            f"— {html.escape(j.location)} ({html.escape(j.workplace_type)})</li>"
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
        "-a", "--all", "--no-exclude",
        dest="ignore_excludes",
        action="store_true",
        help="Bypass exclude_title_keywords and exclude_location_keywords (show all levels/roles)",
    )
    parser.add_argument(
        "--exclude-title",
        nargs="+",
        default=[],
        help="Extra title keywords to exclude for this run (e.g. --exclude-title frontend ml)",
    )
    parser.add_argument(
        "--exclude-location",
        nargs="+",
        default=[],
        help="Extra location keywords to exclude for this run (e.g. --exclude-location remote)",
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

        if args.ignore_excludes:
            active_filters["exclude_title_keywords"] = []
            active_filters["exclude_location_keywords"] = []
        else:
            if args.exclude_title:
                active_filters["exclude_title_keywords"] = (
                    active_filters.get("exclude_title_keywords", []) + args.exclude_title
                )
            if args.exclude_location:
                active_filters["exclude_location_keywords"] = (
                    active_filters.get("exclude_location_keywords", []) + args.exclude_location
                )

        matched = [j for j in jobs if matches_preferences(j, active_filters)]
        unseen = get_unseen_jobs(matched, dry_run=args.dry_run)

        if args.debug:
            excl_info = (
                "OFF (--all)"
                if args.ignore_excludes
                else f"title={len(active_filters.get('exclude_title_keywords', []))}, "
                     f"loc={len(active_filters.get('exclude_location_keywords', []))}"
            )
            print(
                f"[DEBUG] [{company}] Location filter: {active_filters.get('location_keywords', [])} "
                f"| Excludes: {excl_info} | Counts -> fetched: {len(jobs)}, matched: {len(matched)}, unseen: {len(unseen)}"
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