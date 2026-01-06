from __future__ import annotations

import os
import re
import json
import time
import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
import csv
import requests


# -----------------------------
# Config
# -----------------------------
LEVELS_CSV_PATH = os.getenv("LEVELS_CSV_PATH", "levels_salary_bands.csv")
GREENHOUSE_BOARDS = [
    "stripe",
    "databricks",
    "robinhood",
    "asana",
    "coinbase",
    "notion",
    "snowflake"
]
LOOKBACK_HOURS = int(os.getenv("LOOKBACK_HOURS", "100"))
TOP_N = int(os.getenv("TOP_N", "5"))

MIN_SALARY = int(os.getenv("MIN_SALARY", "180000"))
MAX_SALARY = int(os.getenv("MAX_SALARY", "220000"))

# Email (SendGrid)
SENDGRID_API_KEY = os.getenv("SENDGRID_API_KEY", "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")
TO_EMAIL = os.getenv("TO_EMAIL", "aditya.ramakrish@gmail.com")
FROM_EMAIL = os.getenv("FROM_EMAIL", "aditya1793@yahoo.co.in")
EMAIL_SUBJECT = os.getenv(
    "EMAIL_SUBJECT",
    "Daily: Top 5 Seattle Senior SWE (Sponsorship + $180k–$220k) – last 24h"
)

# Dedupe store (committed back by action)
SENT_LOG_PATH = os.getenv("SENT_LOG_PATH", "sent_log.json")

# Search constraints
LOCATION_QUERY = os.getenv("LOCATION_QUERY", "Seattle, WA")
KEYWORDS_QUERY = os.getenv("KEYWORDS_QUERY", "Senior Software Engineer")

# Sponsorship signals (tune these)
SPONSORSHIP_HINT_RE = re.compile(
    r"\b(visa|sponsor(?:ship)?|h-1b|h1b|immigration|work authorization support|"
    r"relocation and visa|cpt|opt)\b",
    re.IGNORECASE
)
NO_SPONSORSHIP_RE = re.compile(
    r"\b(no visa sponsorship|unable to sponsor|cannot sponsor|no sponsorship|without sponsorship|"
    r"must be authorized to work in the (u\.?s\.?|us) without sponsorship)\b",
    re.IGNORECASE
)

SENIOR_TITLE_RE = re.compile(
    r"\b(senior|sr\.|staff|principal|lead)\b.*\b(software engineer|swe|backend|full[- ]stack|platform)\b"
    r"|\b(software engineer|swe)\b.*\b(senior|sr\.|staff|principal|lead)\b",
    re.IGNORECASE
)

# Salary parsing (handles "$180,000 - $220,000", "180k–220k", etc.)
SALARY_RANGE_RE = re.compile(
    r"(?P<low>\$?\s?\d{2,3}(?:[,\s]?\d{3})?|\d{2,3}\s?k)\s*"
    r"(?:-|–|to)\s*"
    r"(?P<high>\$?\s?\d{2,3}(?:[,\s]?\d{3})?|\d{2,3}\s?k)",
    re.IGNORECASE
)

CURRENCY_RE = re.compile(r"\$")

def utcnow() -> datetime:
    return datetime.now(timezone.utc)

def stable_hash(*parts: str) -> str:
    h = hashlib.sha256("||".join(parts).encode("utf-8")).hexdigest()
    return h[:24]

def parse_iso_dt(value: Any) -> Optional[datetime]:
    """Parse ISO8601 timestamps from typical APIs."""
    if not value:
        return None
    try:
        # Let the API return UTC ISO; if it's naive, assume UTC
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None

def normalize_salary_token(token: str) -> Optional[int]:
    """
    Convert salary token like "$180,000" or "180k" into int dollars/year.
    """
    if not token:
        return None
    t = token.strip().lower()
    t = t.replace("$", "").replace(",", "").replace(" ", "")

    # 180k
    if t.endswith("k") and t[:-1].isdigit():
        return int(t[:-1]) * 1000

    # 180000
    if t.isdigit():
        return int(t)

    return None

def extract_salary_range(text: str) -> Optional[Tuple[int, int]]:
    """
    Return (low, high) annual salary if we can find a range.
    """
    if not text:
        return None

    m = SALARY_RANGE_RE.search(text)
    if not m:
        return None

    low = normalize_salary_token(m.group("low"))
    high = normalize_salary_token(m.group("high"))
    if low is None or high is None:
        return None

    lo, hi = min(low, high), max(low, high)
    # Guard against hourly rates or nonsense: ignore < 50k or > 1M
    if lo < 50000 or hi > 1_000_000:
        return None
    return lo, hi

def overlaps_target_range(job_range: Tuple[int, int], target_lo: int, target_hi: int) -> bool:
    lo, hi = job_range
    return not (hi < target_lo or lo > target_hi)

@dataclass
class Job:
    title: str
    company: str
    location: str
    url: str
    posted_at: Optional[datetime]
    description: str  # text blob (for sponsorship + salary parsing)
    source: str
    job_id: str

    salary_low: Optional[int] = None
    salary_high: Optional[int] = None


# -----------------------------
# Provider adapter (YOU plug this in)
# -----------------------------


def strip_html(html: str) -> str:
    text = re.sub(r"<[^>]+>", " ", html or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text

def infer_level_from_title(title: str) -> str:
    t = (title or "").lower()
    if "principal" in t:
        return "principal"
    if "staff" in t:
        return "staff"
    if "lead" in t:
        return "lead"
    # treat "sr" and "senior" as senior
    if "senior" in t or re.search(r"\bsr\.?\b", t):
        return "senior"
    # fallback
    return "senior"

def load_levels_bands(path: str) -> List[Dict[str, str]]:
    """
    Loads a small Levels.fyi-derived salary band table you maintain.
    """
    if not os.path.exists(path):
        return []
    rows: List[Dict[str, str]] = []
    with open(path, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for r in reader:
            rows.append(r)
    return rows

def levels_lookup_band(
    levels_rows: List[Dict[str, str]],
    company: str,
    level: str,
    location: str
) -> Optional[Tuple[int, int]]:
    """
    Find best match:
    1) company + level + location contains "Seattle"
    2) company + level + location == "Any"
    """
    comp = (company or "").lower().strip()
    lvl = (level or "").lower().strip()
    loc = (location or "").lower()

    def row_to_band(r) -> Optional[Tuple[int, int]]:
        try:
            return int(r["salary_low"]), int(r["salary_high"])
        except Exception:
            return None

    # exact Seattle-ish match
    for r in levels_rows:
        if r.get("company", "").lower().strip() == comp and r.get("level", "").lower().strip() == lvl:
            rloc = (r.get("location", "") or "").lower()
            if "seattle" in rloc and "seattle" in loc:
                b = row_to_band(r)
                if b:
                    return b

    # Any location match
    for r in levels_rows:
        if r.get("company", "").lower().strip() == comp and r.get("level", "").lower().strip() == lvl:
            rloc = (r.get("location", "") or "").lower()
            if rloc in ("any", "all", "*"):
                b = row_to_band(r)
                if b:
                    return b

    return None

def fetch_greenhouse_board(board: str) -> List[Job]:
    """
    Greenhouse public jobs API.
    """
    url = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true"
    r = requests.get(url, timeout=30, headers={"User-Agent": "jobs-digest/1.0"})
    r.raise_for_status()
    payload = r.json()

    out: List[Job] = []
    for item in payload.get("jobs", []):
        title = (item.get("title") or "").strip()
        company = board

        location_obj = item.get("location") or {}
        location = (location_obj.get("name") or "").strip()

        job_url = (item.get("absolute_url") or "").strip()

        # Greenhouse often provides updated_at in ISO format; sometimes created_at exists
        posted_at = parse_iso_dt(item.get("updated_at") or item.get("created_at"))
        if posted_at and posted_at.tzinfo is None:
            posted_at = posted_at.replace(tzinfo=timezone.utc)

        description = strip_html(item.get("content") or "")

        job_id = str(item.get("id") or stable_hash("greenhouse", board, job_url, title))

        out.append(Job(
            title=title,
            company=company,
            location=location,
            url=job_url,
            posted_at=posted_at,
            description=description,
            source="greenhouse",
            job_id=job_id,
        ))
    return out

def fetch_jobs_from_provider() -> List[Job]:
    """
    Implement ONE of:
    - a job aggregator API you have access to
    - your own curated list of company ATS feeds

    This template expects each job to include:
    title, company, location, url, posted_at, description, source, job_id

    For now, this function raises until you plug in a provider.
    """
    levels_rows = load_levels_bands(LEVELS_CSV_PATH)

    all_jobs: List[Job] = []

    # Use the GREENHOUSE_BOARDS list you already have in your script
    for board in GREENHOUSE_BOARDS:
        try:
            all_jobs.extend(fetch_greenhouse_board(board))
        except Exception as e:
            print(f"[warn] Greenhouse board '{board}' failed: {e}")

    # Enrich salaries
    for j in all_jobs:
        # 1) Parse salary from description (preferred)
        rng = extract_salary_range(j.description or "")
        if rng:
            j.salary_low, j.salary_high = rng
            continue

        # 2) Levels CSV band fallback
        lvl = infer_level_from_title(j.title)
        band = levels_lookup_band(levels_rows, j.company, lvl, j.location)
        if band:
            j.salary_low, j.salary_high = band

    return all_jobs



# -----------------------------
# Filters
# -----------------------------
def is_recent(job: Job, lookback: timedelta) -> bool:
    return bool(job.posted_at and job.posted_at >= (utcnow() - lookback))

def matches_senior(job: Job) -> bool:
    return bool(SENIOR_TITLE_RE.search(job.title or ""))

def sponsorship_ok(job: Job) -> bool:
    text = f"{job.title}\n{job.description}"
    if NO_SPONSORSHIP_RE.search(text):
        return False
    return bool(SPONSORSHIP_HINT_RE.search(text))

def salary_ok(job: Job) -> bool:
    if job.salary_low is None or job.salary_high is None:
        return False
    return overlaps_target_range((job.salary_low, job.salary_high), MIN_SALARY, MAX_SALARY)


# -----------------------------
# Dedupe
# -----------------------------
def load_sent_ids(path: str) -> set[str]:
    if not os.path.exists(path):
        return set()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return set(data.get("sent_ids", []))
    except Exception:
        return set()

def save_sent_ids(path: str, sent_ids: set[str]) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(
            {"sent_ids": sorted(sent_ids), "updated_at_utc": utcnow().isoformat()},
            f,
            indent=2
        )


# -----------------------------
# Email (SendGrid)
# -----------------------------
def send_email_sendgrid(html: str, subject: str) -> None:
    if not SENDGRID_API_KEY or not TO_EMAIL or not FROM_EMAIL:
        raise RuntimeError("Missing SENDGRID_API_KEY / TO_EMAIL / FROM_EMAIL (set GitHub Secrets).")

    url = "https://api.sendgrid.com/v3/mail/send"
    payload = {
        "personalizations": [{"to": [{"email": TO_EMAIL}]}],
        "from": {"email": FROM_EMAIL},
        "subject": subject,
        "content": [{"type": "text/html", "value": html}],
    }
    headers = {
        "Authorization": f"Bearer {SENDGRID_API_KEY}",
        "Content-Type": "application/json",
    }
    r = requests.post(url, headers=headers, json=payload, timeout=30)
    if r.status_code >= 400:
        raise RuntimeError(f"SendGrid error {r.status_code}: {r.text}")

def escape_html(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def fmt_money(x: Optional[int]) -> str:
    return "?" if x is None else f"${x:,.0f}"

def to_html_email(jobs: List[Job]) -> str:
    rows = []
    for i, j in enumerate(jobs, 1):
        posted = j.posted_at.strftime("%Y-%m-%d %H:%M UTC") if j.posted_at else "Unknown"
        sal = f"{fmt_money(j.salary_low)}–{fmt_money(j.salary_high)}"
        rows.append(f"""
        <tr>
          <td style="padding:12px;border-bottom:1px solid #eee;">
            <div style="font-weight:700;font-size:14px;">#{i} {escape_html(j.title)}</div>
            <div style="color:#444;font-size:13px;margin-top:2px;">
              <b>{escape_html(j.company)}</b> · {escape_html(j.location)} · <span>{escape_html(posted)}</span> · <b>{escape_html(sal)}</b>
            </div>
            <div style="margin-top:6px;font-size:13px;color:#333;">
              {escape_html((j.description or "")[:280])}...
            </div>
            <div style="margin-top:6px;font-size:13px;">
              <a href="{j.url}" target="_blank">Open job</a>
              <span style="color:#888;">({escape_html(j.source)})</span>
            </div>
          </td>
        </tr>
        """)

    return f"""
    <div style="font-family:Arial, sans-serif; max-width:900px; margin:0 auto;">
      <h2 style="margin:0 0 8px 0;">Top {len(jobs)} Seattle Senior SWE roles (Sponsorship + ${MIN_SALARY//1000}k–${MAX_SALARY//1000}k)</h2>
      <div style="color:#666;font-size:13px;margin-bottom:14px;">
        Window: last {LOOKBACK_HOURS} hours. If fewer than 5 strict matches exist, fallback rules apply.
      </div>
      <table style="width:100%;border-collapse:collapse;">{''.join(rows)}</table>
    </div>
    """


# -----------------------------
# Ranking + fallback strategy
# -----------------------------
def score(job: Job) -> float:
    s = 0.0
    title = (job.title or "").lower()
    desc = (job.description or "").lower()

    if "principal" in title: s += 0.5
    if "staff" in title: s += 0.5
    if "senior" in title or "sr" in title: s += 2.0
    if "platform" in title or "distributed" in desc: s += 0.5

    # prefer explicit sponsorship mentions
    if SPONSORSHIP_HINT_RE.search(desc): s += 1.0

    # prefer tight salary within range (closer to middle)
    if job.salary_low and job.salary_high:
        mid = (job.salary_low + job.salary_high) / 2
        target_mid = (MIN_SALARY + MAX_SALARY) / 2
        s += max(0.0, 1.0 - abs(mid - target_mid) / 100000)  # gentle bump

    # prefer newer
    if job.posted_at:
        age_hours = (utcnow() - job.posted_at).total_seconds() / 3600
        s += max(0.0, 1.0 - (age_hours / LOOKBACK_HOURS))

    return s

def main() -> None:
    lookback = timedelta(hours=LOOKBACK_HOURS)
    sent_ids = load_sent_ids(SENT_LOG_PATH)

    jobs = fetch_jobs_from_provider()
    print(f"Fetched {len(jobs)} jobs from provider.")

    # parse salary from description if provider didn’t supply it
    for j in jobs:
        if j.salary_low is None or j.salary_high is None:
            rng = extract_salary_range(j.description or "")
            if rng:
                j.salary_low, j.salary_high = rng

    # basic window + title filters
    jobs = [j for j in jobs if is_recent(j, lookback) and matches_senior(j)]
    print(f"After recency+seniority filters: {len(jobs)}")

    # dedupe
    jobs = [j for j in jobs if j.job_id not in sent_ids]
    print(f"After dedupe: {len(jobs)}")

    # STRICT: sponsorship + salary range
    strict = [j for j in jobs if sponsorship_ok(j) and salary_ok(j)]
    strict = sorted(strict, key=score, reverse=True)
    picked: List[Job] = strict[:TOP_N]

    # FALLBACK (to always send 5): relax in a controlled order
    if len(picked) < TOP_N:
        remaining = [j for j in jobs if j not in picked]

        # 1) Keep sponsorship, allow missing salary but include if salary hints exist
        step1 = [j for j in remaining if sponsorship_ok(j)]
        step1 = sorted(step1, key=score, reverse=True)
        for j in step1:
            if len(picked) >= TOP_N: break
            picked.append(j)

    if len(picked) < TOP_N:
        remaining = [j for j in jobs if j not in picked]

        # 2) Keep salary range, allow sponsorship hints OR unknown (still exclude explicit "no sponsorship")
        step2 = [j for j in remaining if salary_ok(j) and not NO_SPONSORSHIP_RE.search((j.description or ""))]
        step2 = sorted(step2, key=score, reverse=True)
        for j in step2:
            if len(picked) >= TOP_N: break
            picked.append(j)

    if len(picked) < TOP_N:
        remaining = [j for j in jobs if j not in picked]
        # 3) Last resort: best recent senior SWE roles (still exclude explicit "no sponsorship")
        step3 = [j for j in remaining if not NO_SPONSORSHIP_RE.search((j.description or ""))]
        step3 = sorted(step3, key=score, reverse=True)
        for j in step3:
            if len(picked) >= TOP_N: break
            picked.append(j)

    # If still <5, send what we have
    picked = picked[:TOP_N]

    html = to_html_email(picked)
    send_email_sendgrid(html, EMAIL_SUBJECT)
    print(f"Sent email with {len(picked)} jobs to {TO_EMAIL}")

    # update dedupe with sent jobs
    for j in picked:
        sent_ids.add(j.job_id)
    save_sent_ids(SENT_LOG_PATH, sent_ids)
    print(f"Updated {SENT_LOG_PATH} (total sent ids: {len(sent_ids)})")


if __name__ == "__main__":
    main()
