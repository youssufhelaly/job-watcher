#!/usr/bin/env python3
"""
ats_sources.py

Direct public-JSON / server-rendered ATS poller for a curated company
watchlist (ats_watchlist.json). Supports eleven unauthenticated sources:
  - greenhouse      (boards-api.greenhouse.io)
  - ashby           (api.ashbyhq.com)
  - lever           (api.lever.co)
  - workday         (*.myworkdayjobs.com/wday/cxs/...)
  - amazon          (www.amazon.jobs/en/search.json)
  - google          (www.google.com/about/careers/applications/jobs/results/)
  - eightfold_pcsx  (Microsoft, Qualcomm, Morgan Stanley, Ericsson, etc.)
  - eightfold_v2    (Netflix)
  - smartrecruiters (api.smartrecruiters.com/v1/companies/{slug}/postings)
  - oracle          (*.oraclecloud.com/hcmRestApi/.../recruitingCEJobRequisitions)
  - deshaw          (www.deshaw.com/careers/internships __NEXT_DATA__)

Each adapter returns normalized row dicts matching check_jobs.py's shape
(cells=[company, role, location, age], link, key, sig), so every posting
passes through the exact same undergrad/region/age filtering, canonical
cross-source deduplication, tagging, and Discord delivery pipeline.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlparse

import requests

ATS_REPO_ID = "direct-ats"
WATCHLIST_FILE = Path(__file__).resolve().parent / "ats_watchlist.json"
ATS_WORKERS = max(1, min(20, int(os.environ.get("ATS_WORKERS", "12"))))
ATS_TIMEOUT = max(5, min(60, int(os.environ.get("ATS_TIMEOUT", "30"))))
RATE_LIMIT_PREFIX = "rate-limited: "


class RateLimitError(RuntimeError):
    """Raised when an ATS edge WAF throttles this runner IP (HTTP 429)."""


def is_rate_limit_error(err: str | None) -> bool:
    return bool(err and err.startswith(RATE_LIMIT_PREFIX))


# Workday clusters (wd1, wd3, wd5, wd12) have independent edge limits; wd3
# is the strictest. Serialize requests per cluster so wd1/wd3/wd5/wd12 run
# concurrently without bursting any single cluster, and trip a per-run
# circuit breaker if the runner IP is already being 429'd by Workday's WAF.
_WORKDAY_CLUSTER_LOCKS: dict[str, threading.Lock] = {}
_WORKDAY_CLUSTER_LAST: dict[str, float] = {}
_WORKDAY_META_LOCK = threading.Lock()
_WORKDAY_CLUSTER_INTERVALS = {
    "wd3": 1.5,
}
_WORKDAY_DEFAULT_INTERVAL = 0.5
_WORKDAY_CLUSTER_429_LIMIT = 2
_WORKDAY_GLOBAL_429_LIMIT = 4


class _WorkdayCircuitBreaker:
    """Per-run tracker that short-circuits Workday bursts on throttled IPs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cluster_429s: dict[str, int] = {}
        self._global_429s = 0
        self._global_ok = 0

    def is_tripped(self, cluster: str) -> bool:
        with self._lock:
            if self._cluster_429s.get(cluster, 0) >= _WORKDAY_CLUSTER_429_LIMIT:
                return True
            if self._global_ok == 0 and self._global_429s >= _WORKDAY_GLOBAL_429_LIMIT:
                return True
            return False

    def has_seen_429(self, cluster: str) -> bool:
        with self._lock:
            return self._cluster_429s.get(cluster, 0) > 0 or self._global_429s > 0

    def record_429(self, cluster: str) -> None:
        with self._lock:
            self._cluster_429s[cluster] = self._cluster_429s.get(cluster, 0) + 1
            self._global_429s += 1

    def record_ok(self, cluster: str) -> None:
        with self._lock:
            self._cluster_429s[cluster] = 0
            self._global_ok += 1


_ACTIVE_WD_BREAKER: _WorkdayCircuitBreaker | None = None

_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_VALID_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_VALID_HOST_RE = re.compile(r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_VALID_WD_RE = re.compile(r"^wd\d+$")

# Matches intern / co-op on non-alphanumeric boundaries so "International",
# "Internal", and "Cooperative" never false-match.
_INTERN_COOP_RE = re.compile(
    r"(?<![a-z0-9])(intern(ship|s)?|co[-\s_]?ops?)(?![a-z0-9])", re.I
)

# Google's INTERN_AND_APPRENTICE listings also use "Student Researcher" and
# "STEP" without the literal word "Intern".
_GOOGLE_STUDENT_RE = re.compile(
    r"(?<![a-z0-9])(intern(ship|s)?|co[-\s_]?ops?|student\s+researcher|step|apprentice)(?![a-z0-9])",
    re.I,
)

# Strong tech role nouns in a job title that survive even when the team
# name mentions a business area ("Software Engineer Intern - Sales Platform",
# "Data Scientist Intern - Marketing Analytics").
_STRONG_TECH_TITLE_RE = re.compile(
    r"(?<![a-z0-9])("
    r"software|swe|sde|engineer|engineering|developer|programmer|"
    r"machine\s+learning|deep\s+learning|artificial\s+intelligence|"
    r"ml|ai|nlp|llm|computer\s+vision|genai|generative\s+ai|"
    r"data\s+scien\w*|data\s+engin\w*|applied\s+scien\w*|research\s+scien\w*|"
    r"quant(?:itative)?|trader|trading|researcher|"
    r"hardware|embedded|firmware|silicon|asic|fpga|vlsi|rtl|dsp|pcb|rf\s+eng\w*|"
    r"mixed\s+signal|signal\s+integrity|power\s+integrity|"
    r"robotics|autonomy|autonomous|perception|mechatronics|avionics|"
    r"security|cybersecurity|cyber|infosec|appsec|secops|cryptography|"
    r"cloud|infrastructure|devops|sre|site\s+reliability|"
    r"backend|back-end|frontend|front-end|full[\s-]?stack|mobile|ios|android|"
    r"systems|distributed|compiler|kernel|gpu|cpu|cuda|graphics|database|"
    r"network(?:ing)?|protocol|blockchain|sdet|qa\s+eng\w*|test\s+eng\w*|"
    r"solutions\s+architect|forward\s+deployed|deployment\s+strategist|"
    r"computational|bioinformatics|algorithm\w*|controls\s+eng\w*|"
    r"technical\s+program|tpm|product\s+manag\w*|product\s+design\w*|"
    r"ux\s+eng\w*|ux\s+design\w*|ui\s+design\w*|ux\s+research\w*|"
    r"developer\s+technology|verification|validation|"
    r"information\s+technology|technology\s+intern|tech\s+intern|"
    r"analytics|data\s+analy\w*|business\s+intelligence|"
    r"student\s+researcher|step\s+intern"
    r")(?![a-z0-9])",
    re.I,
)

# Broader tech keywords allowed when the title doesn't trigger a non-tech
# exclusion (e.g. "Research Intern", "Electrical Intern", "Tech Co-op").
_BROAD_TECH_TITLE_RE = re.compile(
    r"(?<![a-z0-9])("
    r"research|tech|technology|computing|computer|platform|infra|web|"
    r"automation|electrical|mechanical|aerospace|propulsion|simulation|"
    r"modeling|modelling|math(?:ematics)?|statistics|statistical|econometrics|"
    r"speech|audio|vision|science|scientist|analyst|design|product|"
    r"it\s+intern|it\s+co-?op|it\s+summer|digital\s+technology"
    r")(?![a-z0-9])",
    re.I,
)

# Explicitly non-technical intern tracks common on broad company ATS boards.
_NON_TECH_TITLE_RE = re.compile(
    r"(?<![a-z0-9])("
    r"legal|counsel|attorney|paralegal|compliance|regulatory|"
    r"accounting|accountant|tax|audit|payroll|treasury|bookkeeping|"
    r"recruiting|recruiter|talent\s+acquisition|university\s+recruiting|"
    r"human\s+resources|hr|people\s+ops|people\s+operations|people\s+partner|"
    r"communications|public\s+relations|corporate\s+affairs|government\s+affairs|"
    r"public\s+affairs|public\s+policy|policy|social\s+media|copywriter|editorial|"
    r"brand\s+marketing|field\s+marketing|growth\s+marketing|product\s+marketing|"
    r"marketing|event\s+manag\w*|events|sponsorships|"
    r"facilities|real\s+estate|workplace|supply\s+chain|logistics|warehouse|"
    r"area\s+manager|fulfillment|procurement|sourcing|buyer|merchandising|"
    r"clinical|nursing|pharmacy|medical|dental|veterinary|"
    r"sales|sales\s+operations|account\s+executive|business\s+development|"
    r"bdr|sdr|customer\s+support|customer\s+success|customer\s+service|"
    r"hospitality|culinary|housekeeping|retail|store\s+manager|branch|teller|"
    r"underwriting|actuarial|claims|investor\s+relations|corporate\s+development|"
    r"investment\s+banking|wealth\s+management|private\s+banking|commercial\s+banking|"
    r"credit\s+analyst|equity\s+research|fixed\s+income\s+sales|"
    r"graphic\s+design|video\s+editor|content\s+creator|community\s+manager|"
    r"executive\s+assistant|administrative|office\s+manager|"
    r"environmental\s+health|ehs|health\s+and\s+safety|"
    r"finance|fp&a|financial\s+analyst|financial\s+planning|"
    r"operations\s+intern|business\s+operations|bizops|revenue\s+operations|revops|"
    r"deal\s+desk|go-to-market|gtm|partnerships|alliances|channel\s+partner|"
    r"studio\s+operations|production\s+assistant|art\s+intern|animation\s+intern|"
    r"brand\s+design|visual\s+design|creative\s+intern|copy\s+intern|"
    r"trust\s+and\s+safety\s+policy|content\s+moderation|venture\s+studio"
    r")(?![a-z0-9])",
    re.I,
)

# Narrow strong-engineering rescue: if a title matches _NON_TECH_TITLE_RE
# (e.g. "Software Engineer Intern - Sales Tools" or "Data Engineer Intern,
# Finance"), only a core engineering/science/quant role rescues it -- NOT
# "Product Marketing Intern" or "Sales Operations Analyst Intern".
_RESCUE_TECH_TITLE_RE = re.compile(
    r"(?<![a-z0-9])("
    r"software|swe|sde|engineer|engineering|developer|programmer|"
    r"machine\s+learning|deep\s+learning|ml|ai|nlp|llm|computer\s+vision|"
    r"data\s+scien\w*|data\s+engin\w*|applied\s+scien\w*|research\s+scien\w*|"
    r"quant(?:itative)?|trader|trading|hardware|embedded|firmware|silicon|"
    r"asic|fpga|vlsi|rtl|robotics|autonomy|security|cybersecurity|infosec|"
    r"appsec|cryptography|devops|sre|site\s+reliability|backend|back-end|"
    r"frontend|front-end|full[\s-]?stack|mobile|ios|android|compiler|kernel|"
    r"gpu|cpu|cuda|sdet|infrastructure|distributed\s+systems|"
    r"solutions\s+architect|forward\s+deployed|systems\s+architect"
    r")(?![a-z0-9])",
    re.I,
)

_TECH_DEPT_RE = re.compile(
    r"(?<![a-z0-9])("
    r"engineering|software|technology|tech|research|ai|ml|machine\s+learning|"
    r"data|analytics|quant|trading|hardware|silicon|security|infrastructure|"
    r"platform|product|systems|robotics|autonomy|compute|science|cloud|it|"
    r"information\s+technology|developer|devops|university|campus"
    r")(?![a-z0-9])",
    re.I,
)

_NON_TECH_DEPT_RE = re.compile(
    r"(?<![a-z0-9])("
    r"sales|marketing|legal|human\s+resources|people|finance|accounting|"
    r"recruiting|communications|public\s+relations|facilities|real\s+estate|"
    r"fulfillment|administrative|customer\s+support|workplace|supply\s+chain|"
    r"policy|go-to-market|gtm|partnerships|revenue|bizops|operations"
    r")(?![a-z0-9])",
    re.I,
)

_WORKDAY_DAYS_RE = re.compile(r"posted\s+(\d+)\+?\s+days?\s+ago", re.I)
_WORKDAY_LOC_PLACEHOLDER_RE = re.compile(r"^\s*\d+\s+locations?\s*$", re.I)
_WORKDAY_PATH_LOC_RE = re.compile(r"/job/([^/]+)/[^/]+")

_GOOGLE_DATA_RE = re.compile(
    r"AF_initDataCallback\(\{key:\s*'([^']+)'[^;]*?data:(\[[\s\S]*?\]),\s*sideChannel:"
)
_NEXT_DATA_RE = re.compile(
    r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S
)
_PAREN_LOC_RE = re.compile(r"\(([^()]{2,40})\)")

_ATS_DISPLAY_NAMES = {
    "greenhouse": "Greenhouse",
    "ashby": "Ashby",
    "lever": "Lever",
    "workday": "Workday",
    "amazon": "Amazon",
    "google": "Google",
    "eightfold_pcsx": "Eightfold",
    "eightfold_v2": "Eightfold",
    "smartrecruiters": "SmartRecruiters",
    "oracle": "Oracle",
    "deshaw": "D. E. Shaw",
}


def load_watchlist(path: Path = WATCHLIST_FILE) -> list[dict[str, Any]]:
    """Load and validate companies from ats_watchlist.json."""
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    entries = raw.get("companies") if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        raise ValueError("ats_watchlist.json must contain a 'companies' list")
    valid: list[dict[str, Any]] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        ats = str(item.get("ats") or "").strip().lower()
        company = str(item.get("company") or "").strip()
        if ats not in _ATS_DISPLAY_NAMES or not company:
            continue
        if ats in ("greenhouse", "ashby", "lever", "smartrecruiters"):
            slug = str(item.get("slug") or "").strip()
            if not slug or not _VALID_SLUG_RE.match(slug):
                continue
        elif ats == "workday":
            tenant = str(item.get("tenant") or "").strip()
            wd = str(item.get("wd") or "").strip().lower()
            site = str(item.get("site") or "").strip()
            if (not tenant or not _VALID_SLUG_RE.match(tenant)
                    or not _VALID_WD_RE.match(wd)
                    or not site or not _VALID_SLUG_RE.match(site)):
                continue
        elif ats in ("eightfold_pcsx", "eightfold_v2"):
            host = str(item.get("host") or "").strip().lower()
            domain = str(item.get("domain") or "").strip().lower()
            if (not host or not _VALID_HOST_RE.match(host)
                    or not domain or not _VALID_HOST_RE.match(domain)):
                continue
        elif ats == "oracle":
            host = str(item.get("host") or "").strip().lower()
            site = str(item.get("site") or "").strip()
            if (not host or not _VALID_HOST_RE.match(host)
                    or not host.endswith(".oraclecloud.com")
                    or not site or not _VALID_SLUG_RE.match(site)):
                continue
        valid.append(item)
    return valid


def filter_watchlist_lane(watchlist: list[dict[str, Any]],
                          lane: str = "full") -> list[dict[str, Any]]:
    """Select either the full watchlist or only priority='fast' dream boards."""
    if (lane or "full").strip().lower() == "fast":
        return [e for e in watchlist if str(e.get("priority") or "").strip().lower() == "fast"]
    return list(watchlist)


def ats_source_id(entry: dict[str, Any]) -> str:
    """Stable unique key per watchlist board for snapshots and failure tracking."""
    ats = entry["ats"].lower()
    if ats == "workday":
        return f"ats:workday/{entry['tenant'].lower()}/{entry['site']}"
    if ats == "amazon":
        return "ats:amazon/studentprograms"
    if ats == "google":
        return "ats:google/careers"
    if ats == "deshaw":
        return "ats:deshaw/internships"
    if ats in ("eightfold_pcsx", "eightfold_v2"):
        return f"ats:eightfold/{entry['domain'].lower()}"
    if ats == "oracle":
        return f"ats:oracle/{entry['host'].lower()}/{entry['site']}"
    return f"ats:{ats}/{entry['slug'].lower()}"


def ats_display_label(entry: dict[str, Any]) -> str:
    """Short human-readable source label shown in the Discord card footer."""
    return f"Direct ATS · {_ATS_DISPLAY_NAMES.get(entry['ats'].lower(), entry['ats'])}"


def is_tech_intern_role(title: str, department: str = "") -> bool:
    """True when an ATS intern/co-op posting looks like a tech/quant/AI/eng/PM role.

    Direct ATS boards contain every department in a company (Legal, HR,
    Accounting, Sales, Marketing, Warehouse Area Manager, etc.). Keep
    engineering, AI/ML, data, quant/trading, hardware, security, robotics,
    and technical product/design internships while dropping non-tech tracks.
    """
    t = (title or "").strip()
    d = (department or "").strip()
    if not t:
        return False

    if _NON_TECH_TITLE_RE.search(t):
        return bool(_RESCUE_TECH_TITLE_RE.search(t))

    if _STRONG_TECH_TITLE_RE.search(t):
        return True

    if _BROAD_TECH_TITLE_RE.search(t):
        # Broad nouns like "Research" or "Analyst" or "Design" are dropped
        # only when the department explicitly says a non-tech org.
        if d and _NON_TECH_DEPT_RE.search(d) and not _TECH_DEPT_RE.search(d):
            return False
        return True

    # Generic title like "Summer 2027 Intern" with no role keyword: accept
    # only if the department is clearly technical (and not non-tech).
    if d and _TECH_DEPT_RE.search(d) and not _NON_TECH_DEPT_RE.search(d):
        return True
    return False


def _age_str_from_dt(dt: datetime | None, now: datetime) -> str:
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta_s = (now - dt.astimezone(timezone.utc)).total_seconds()
    if delta_s < 0:
        return "0h"
    hours = int(delta_s // 3600)
    if hours < 48:
        return f"{hours}h"
    return f"{hours // 24}d"


def _parse_iso_age(ts: Any, now: datetime) -> str:
    if not isinstance(ts, str) or not ts.strip():
        return ""
    try:
        dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
    except ValueError:
        return ""
    return _age_str_from_dt(dt, now)


def _parse_epoch_s_age(sec: Any, now: datetime) -> str:
    if not isinstance(sec, (int, float)) or sec <= 0:
        return ""
    try:
        dt = datetime.fromtimestamp(float(sec), tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return ""
    return _age_str_from_dt(dt, now)


def _parse_epoch_ms_age(ms: Any, now: datetime) -> str:
    if not isinstance(ms, (int, float)) or ms <= 0:
        return ""
    return _parse_epoch_s_age(float(ms) / 1000.0, now)


def _parse_workday_age(posted_on: Any) -> str:
    text = str(posted_on or "").strip().lower()
    if not text:
        return ""
    if "today" in text:
        return "0d"
    if "yesterday" in text:
        return "1d"
    m = _WORKDAY_DAYS_RE.search(text)
    if m:
        return f"{int(m.group(1))}d"
    return ""


def _parse_date_age(posted_date: Any, now: datetime) -> str:
    text = " ".join(str(posted_date or "").split())
    if not text:
        return ""
    for fmt in ("%Y-%m-%d", "%B %d, %Y", "%b %d, %Y"):
        try:
            d = datetime.strptime(text, fmt).date()
            days = max(0, (now.date() - d).days)
            return f"{days}d"
        except ValueError:
            continue
    return ""


# Kept as an alias for callers/tests expecting the original name.
_parse_amazon_age = _parse_date_age


def _valid_https_url(url: str) -> str | None:
    u = (url or "").strip()
    if not u:
        return None
    p = urlparse(u)
    if p.scheme != "https" or not p.netloc:
        return None
    return u


def _workday_lock(cluster: str) -> threading.Lock:
    with _WORKDAY_META_LOCK:
        lock = _WORKDAY_CLUSTER_LOCKS.get(cluster)
        if lock is None:
            lock = threading.Lock()
            _WORKDAY_CLUSTER_LOCKS[cluster] = lock
        return lock


def _request_with_retry(session: requests.Session, url: str, *,
                        post_body: dict[str, Any] | None = None,
                        params: Any = None,
                        wd_cluster: str | None = None) -> requests.Response:
    """Execute GET/POST with one polite retry on transient network/5xx/429."""
    breaker = _ACTIVE_WD_BREAKER if wd_cluster else None
    if wd_cluster and breaker and breaker.is_tripped(wd_cluster):
        raise RateLimitError(f"Workday {wd_cluster} throttled on this runner IP")

    last_err: Exception | None = None
    interval = (
        _WORKDAY_CLUSTER_INTERVALS.get(wd_cluster, _WORKDAY_DEFAULT_INTERVAL)
        if wd_cluster else 0.0
    )
    for attempt in range(2):
        try:
            if wd_cluster:
                if breaker and breaker.is_tripped(wd_cluster):
                    raise RateLimitError(f"Workday {wd_cluster} throttled on this runner IP")
                lock = _workday_lock(wd_cluster)
                with lock:
                    now_m = time.monotonic()
                    wait = interval - (now_m - _WORKDAY_CLUSTER_LAST.get(wd_cluster, 0.0))
                    if wait > 0:
                        time.sleep(wait)
                    _WORKDAY_CLUSTER_LAST[wd_cluster] = time.monotonic()
                    resp = (
                        session.post(url, json=post_body, timeout=ATS_TIMEOUT)
                        if post_body is not None
                        else session.get(url, params=params, timeout=ATS_TIMEOUT)
                    )
            else:
                resp = (
                    session.post(url, json=post_body, timeout=ATS_TIMEOUT)
                    if post_body is not None
                    else session.get(url, params=params, timeout=ATS_TIMEOUT)
                )
            if resp.status_code == 429:
                if wd_cluster and breaker:
                    already_hot = breaker.has_seen_429(wd_cluster)
                    breaker.record_429(wd_cluster)
                    if already_hot or breaker.is_tripped(wd_cluster):
                        raise RateLimitError(f"429 Too Many Requests for {url}")
                if attempt == 0:
                    retry_after = resp.headers.get("Retry-After")
                    try:
                        delay = min(5.0, float(retry_after)) if retry_after else 1.5
                    except ValueError:
                        delay = 1.5
                    time.sleep(delay)
                    continue
                raise RateLimitError(f"429 Too Many Requests for {url}")
            if resp.status_code >= 500:
                if attempt == 0:
                    time.sleep(1.5)
                    continue
            resp.raise_for_status()
            if wd_cluster and breaker:
                breaker.record_ok(wd_cluster)
            return resp
        except RateLimitError:
            raise
        except requests.RequestException as e:
            last_err = e
            if attempt == 0:
                time.sleep(1.5)
                continue
    assert last_err is not None
    raise last_err


def _get_json(session: requests.Session, url: str, *,
              post_body: dict[str, Any] | None = None,
              params: Any = None,
              wd_cluster: str | None = None) -> Any:
    resp = _request_with_retry(
        session, url, post_body=post_body, params=params, wd_cluster=wd_cluster
    )
    return resp.json()


def _make_raw_row(company: str, title: str, location: str, age: str,
                  url: str) -> dict[str, Any]:
    return {
        "cells": [company.strip(), title.strip(), location.strip(), age.strip()],
        "link": url,
    }


# ---------------------------------------------------------------------------
# ATS Adapters
# ---------------------------------------------------------------------------

def _fetch_greenhouse(session: requests.Session, entry: dict[str, Any],
                      now: datetime) -> list[dict[str, Any]]:
    slug = entry["slug"]
    company = entry["company"]
    url = f"https://boards-api.greenhouse.io/v1/boards/{quote(slug, safe='')}/jobs"
    data = _get_json(session, url)
    jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(jobs, list):
        raise ValueError(f"unexpected Greenhouse payload for {slug}")

    rows: list[dict[str, Any]] = []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        title = str(job.get("title") or "").strip()
        if not title or not _INTERN_COOP_RE.search(title):
            continue
        if not is_tech_intern_role(title):
            continue

        job_id = job.get("id")
        raw_url = str(job.get("absolute_url") or "").strip()
        link = _valid_https_url(raw_url)
        if not link and job_id is not None:
            link = f"https://boards.greenhouse.io/{slug}/jobs/{job_id}"
        if not link:
            continue

        # Ensure custom careers domains carry gh_jid=<id> so check_jobs.py's
        # canonicalizer folds them onto greenhouse.io/jobs/<id> just like
        # boards.greenhouse.io links from GitHub lists.
        if job_id is not None and str(job_id).isdigit():
            parsed = urlparse(link)
            host = parsed.netloc.lower()
            qs = parse_qs(parsed.query)
            if not host.endswith("greenhouse.io") and "gh_jid" not in qs:
                sep = "&" if parsed.query else "?"
                link = f"{link}{sep}{urlencode({'gh_jid': str(job_id)})}"

        loc_obj = job.get("location")
        location = str(loc_obj.get("name") or "").strip() if isinstance(loc_obj, dict) else ""
        # Prefer first_published (original creation time) over updated_at
        # (which bumps on recruiter typo edits).
        age = _parse_iso_age(job.get("first_published") or job.get("updated_at"), now)
        rows.append(_make_raw_row(company, title, location, age, link))
    return rows


def _fetch_ashby(session: requests.Session, entry: dict[str, Any],
                 now: datetime) -> list[dict[str, Any]]:
    slug = entry["slug"]
    company = entry["company"]
    url = f"https://api.ashbyhq.com/posting-api/job-board/{quote(slug, safe='')}"
    data = _get_json(session, url)
    jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(jobs, list):
        raise ValueError(f"unexpected Ashby payload for {slug}")

    rows: list[dict[str, Any]] = []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        if job.get("isListed") is False:
            continue
        title = str(job.get("title") or "").strip()
        if not title:
            continue

        emp_type = str(job.get("employmentType") or "").strip().lower()
        has_intern_title = bool(_INTERN_COOP_RE.search(title))
        if not has_intern_title and emp_type != "intern":
            continue
        display_title = title if has_intern_title else f"{title} (Intern)"

        dept = " ".join(
            str(x).strip() for x in (job.get("department"), job.get("team")) if x
        )
        if not is_tech_intern_role(display_title, dept):
            continue

        link = _valid_https_url(str(job.get("jobUrl") or job.get("applyUrl") or ""))
        if not link:
            continue

        locs: list[str] = []
        primary = str(job.get("location") or "").strip()
        if primary:
            locs.append(primary)
        secondary = job.get("secondaryLocations")
        if isinstance(secondary, list):
            for s in secondary[:3]:
                s_loc = str(s.get("location") if isinstance(s, dict) else s or "").strip()
                if s_loc and s_loc not in locs:
                    locs.append(s_loc)
        workplace = str(job.get("workplaceType") or "").strip().lower()
        location = " | ".join(locs)
        if workplace == "remote" and "remote" not in location.lower():
            location = f"{location} (Remote)" if location else "Remote"

        age = _parse_iso_age(job.get("publishedAt"), now)
        rows.append(_make_raw_row(company, display_title, location, age, link))
    return rows


def _fetch_lever(session: requests.Session, entry: dict[str, Any],
                 now: datetime) -> list[dict[str, Any]]:
    slug = entry["slug"]
    company = entry["company"]
    url = f"https://api.lever.co/v0/postings/{quote(slug, safe='')}"
    data = _get_json(session, url, params={"mode": "json"})
    if not isinstance(data, list):
        raise ValueError(f"unexpected Lever payload for {slug}")

    rows: list[dict[str, Any]] = []
    for job in data:
        if not isinstance(job, dict):
            continue
        title = str(job.get("text") or "").strip()
        if not title:
            continue

        cats = job.get("categories") if isinstance(job.get("categories"), dict) else {}
        commitment = str(cats.get("commitment") or "").strip()
        has_intern_title = bool(_INTERN_COOP_RE.search(title))
        if not has_intern_title and not _INTERN_COOP_RE.search(commitment):
            continue
        display_title = title if has_intern_title else f"{title} (Intern)"

        dept = " ".join(
            str(x).strip() for x in (cats.get("department"), cats.get("team")) if x
        )
        if not is_tech_intern_role(display_title, dept):
            continue

        link = _valid_https_url(str(job.get("hostedUrl") or job.get("applyUrl") or ""))
        if not link:
            continue

        all_locs = cats.get("allLocations")
        locs: list[str] = []
        if isinstance(all_locs, list):
            for loc_item in all_locs[:4]:
                s = str(loc_item or "").strip()
                if s and s not in locs:
                    locs.append(s)
        if not locs:
            loc_single = str(cats.get("location") or "").strip()
            if loc_single:
                locs.append(loc_single)
        location = " | ".join(locs)
        workplace = str(job.get("workplaceType") or "").strip().lower()
        if workplace == "remote" and "remote" not in location.lower():
            location = f"{location} (Remote)" if location else "Remote"

        age = _parse_epoch_ms_age(job.get("createdAt"), now)
        rows.append(_make_raw_row(company, display_title, location, age, link))
    return rows


def _find_workday_intern_facets(facets: Any) -> tuple[str, list[str]] | None:
    """Locate a Workday facet (usually workerSubType or jobFamilyGroup) that
    narrows results to interns/co-ops/students while keeping newest-first sort."""
    if not isinstance(facets, list):
        return None

    preferred_order = ("workerSubType", "jobFamilyGroup", "timeType", "employmentType")
    by_param: dict[str, list[dict[str, Any]]] = {}

    def _collect(node: Any) -> None:
        if not isinstance(node, list):
            return
        for f in node:
            if not isinstance(f, dict):
                continue
            param = f.get("facetParameter")
            vals = f.get("values")
            if isinstance(param, str) and isinstance(vals, list):
                if vals and isinstance(vals[0], dict) and "values" in vals[0]:
                    _collect(vals)
                else:
                    by_param[param] = [v for v in vals if isinstance(v, dict)]

    _collect(facets)

    ordered_params = [p for p in preferred_order if p in by_param] + [
        p for p in by_param if p not in preferred_order
    ]
    for param in ordered_params:
        matches = []
        for v in by_param[param]:
            desc = str(v.get("descriptor") or "")
            vid = v.get("id")
            if vid and _INTERN_COOP_RE.search(desc):
                matches.append(str(vid))
        if matches:
            return param, matches
    return None


def _workday_location(locations_text: Any, external_path: str) -> str:
    loc = str(locations_text or "").strip()
    if loc and not _WORKDAY_LOC_PLACEHOLDER_RE.match(loc):
        return loc
    m = _WORKDAY_PATH_LOC_RE.search(external_path)
    if m:
        hint = (
            m.group(1)
            .replace("_", " ")
            .replace("---", " - ")
            .replace("--", " - ")
            .replace("-", " ")
            .strip()
        )
        return f"{hint} ({loc})" if loc else hint
    return loc


def _fetch_workday(session: requests.Session, entry: dict[str, Any],
                   now: datetime) -> list[dict[str, Any]]:
    del now  # Workday returns relative "Posted Today" / "Posted N Days Ago"
    tenant = entry["tenant"]
    wd = entry["wd"]
    site = entry["site"]
    company = entry["company"]

    api_url = f"https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"
    base_url = f"https://{tenant}.{wd}.myworkdayjobs.com/{site}"

    first = _get_json(
        session, api_url,
        post_body={"limit": 20, "offset": 0, "searchText": ""},
        wd_cluster=wd,
    )
    if not isinstance(first, dict) or not isinstance(first.get("jobPostings"), list):
        raise ValueError(f"unexpected Workday payload for {tenant}/{site}")

    raw_postings: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    def _absorb(postings: list[Any]) -> None:
        for p in postings:
            if not isinstance(p, dict):
                continue
            ep = str(p.get("externalPath") or "").strip()
            if not ep or ep in seen_paths:
                continue
            seen_paths.add(ep)
            raw_postings.append(p)

    _absorb(first["jobPostings"])
    total = int(first.get("total") or 0)
    intern_facet = _find_workday_intern_facets(first.get("facets"))

    if intern_facet is not None:
        facet_param, facet_ids = intern_facet
        for offset in (0, 20):
            try:
                page = _get_json(
                    session, api_url,
                    post_body={
                        "limit": 20,
                        "offset": offset,
                        "searchText": "",
                        "appliedFacets": {facet_param: facet_ids},
                    },
                    wd_cluster=wd,
                )
            except RateLimitError:
                # Never save a truncated partial snapshot when the intern
                # facet query was throttled -- retry cleanly next run.
                if offset == 0:
                    raise
                break
            except Exception:
                break
            items = page.get("jobPostings") if isinstance(page, dict) else None
            if not isinstance(items, list) or not items:
                break
            _absorb(items)
            last_age = _parse_workday_age(items[-1].get("postedOn"))
            if len(items) < 20 or (last_age.endswith("d") and int(last_age[:-1]) >= 2):
                break
    elif total > 20:
        try:
            searched = _get_json(
                session, api_url,
                post_body={"limit": 20, "offset": 0, "searchText": "intern"},
                wd_cluster=wd,
            )
            if isinstance(searched, dict) and isinstance(searched.get("jobPostings"), list):
                _absorb(searched["jobPostings"])
        except RateLimitError:
            raise
        except Exception:
            pass

    rows: list[dict[str, Any]] = []
    for job in raw_postings:
        title = str(job.get("title") or "").strip()
        if not title or not _INTERN_COOP_RE.search(title):
            continue
        if not is_tech_intern_role(title):
            continue

        ext_path = str(job.get("externalPath") or "").strip()
        if not ext_path.startswith("/"):
            ext_path = "/" + ext_path
        link = _valid_https_url(f"{base_url}{ext_path}")
        if not link:
            continue

        location = _workday_location(job.get("locationsText"), ext_path)
        age = _parse_workday_age(job.get("postedOn"))
        rows.append(_make_raw_row(company, title, location, age, link))
    return rows


def _fetch_amazon(session: requests.Session, entry: dict[str, Any],
                  now: datetime) -> list[dict[str, Any]]:
    company = entry["company"]
    url = "https://www.amazon.jobs/en/search.json"
    raw_jobs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for query in ("intern", "co-op"):
        params = [
            ("normalized_country_code[]", "USA"),
            ("normalized_country_code[]", "CAN"),
            ("base_query", query),
            ("sort", "recent"),
            ("result_limit", "50"),
            ("offset", "0"),
        ]
        try:
            data = _get_json(session, url, params=params)
        except Exception:
            if query == "intern":
                raise
            continue
        jobs = data.get("jobs") if isinstance(data, dict) else None
        if not isinstance(jobs, list):
            continue
        for j in jobs:
            if not isinstance(j, dict):
                continue
            jid = str(j.get("id_icims") or j.get("id") or "")
            if jid and jid in seen_ids:
                continue
            if jid:
                seen_ids.add(jid)
            raw_jobs.append(j)

    rows: list[dict[str, Any]] = []
    for job in raw_jobs:
        country = str(job.get("country_code") or "").strip().upper()
        if country and country not in ("USA", "CAN"):
            continue
        title = str(job.get("title") or "").strip()
        if not title or not _INTERN_COOP_RE.search(title):
            continue

        dept = " ".join(
            str(x).strip() for x in (job.get("job_category"), job.get("job_family")) if x
        )
        if not is_tech_intern_role(title, dept):
            continue

        job_path = str(job.get("job_path") or "").strip()
        if not job_path:
            continue
        if not job_path.startswith("/"):
            job_path = "/" + job_path
        link = _valid_https_url(f"https://www.amazon.jobs{job_path}")
        if not link:
            continue

        location = str(job.get("normalized_location") or job.get("location") or "").strip()
        age = _parse_date_age(job.get("posted_date"), now)
        rows.append(_make_raw_row(company, title, location, age, link))
    return rows


def _parse_google_careers_html(html_text: str) -> list[list[Any]]:
    """Extract the embedded ds:1 job list from Google Careers search HTML."""
    for _key, blob in _GOOGLE_DATA_RE.findall(html_text):
        if len(blob) < 200:
            continue
        try:
            arr = json.loads(blob)
        except ValueError:
            continue
        if isinstance(arr, list) and arr and isinstance(arr[0], list):
            if arr[0] and isinstance(arr[0][0], list) and len(arr[0][0]) >= 13:
                return arr[0]
    return []


def _fetch_google(session: requests.Session, entry: dict[str, Any],
                  now: datetime) -> list[dict[str, Any]]:
    default_company = entry["company"]
    base_url = "https://www.google.com/about/careers/applications/jobs/results/"
    seen_ids: set[str] = set()
    rows: list[dict[str, Any]] = []

    for loc_filter in ("United States", "Canada"):
        resp = _request_with_retry(
            session,
            base_url,
            params={
                "q": "intern",
                "target_level": "INTERN_AND_APPRENTICE",
                "location": loc_filter,
                "sort_by": "date",
            },
        )
        for job in _parse_google_careers_html(resp.text):
            if not isinstance(job, list) or len(job) < 13:
                continue
            jid = str(job[0] or "").strip()
            if not jid or not jid.isdigit() or jid in seen_ids:
                continue
            seen_ids.add(jid)

            title = str(job[1] or "").strip()
            if not title or not _GOOGLE_STUDENT_RE.search(title):
                continue
            if not is_tech_intern_role(title):
                continue

            company = str(job[7] or default_company).strip() or default_company
            raw_locs = job[9] if isinstance(job[9], list) else []
            locs: list[str] = []
            for loc_entry in raw_locs[:4]:
                if isinstance(loc_entry, list) and loc_entry and isinstance(loc_entry[0], str):
                    s = loc_entry[0].strip()
                    if s and s not in locs:
                        locs.append(s)
            location = " | ".join(locs)

            ts_pair = job[12] if isinstance(job[12], list) and job[12] else None
            age = _parse_epoch_s_age(ts_pair[0] if ts_pair else None, now)
            link = f"https://www.google.com/about/careers/applications/jobs/results/{jid}"
            rows.append(_make_raw_row(company, title, location, age, link))
    return rows


def _fetch_eightfold_pcsx(session: requests.Session, entry: dict[str, Any],
                          now: datetime) -> list[dict[str, Any]]:
    host = entry["host"]
    domain = entry["domain"]
    company = entry["company"]
    api_url = f"https://{host}/api/pcsx/search"
    seen_ids: set[str] = set()
    raw_positions: list[dict[str, Any]] = []

    for loc_filter in ("United States", "Canada"):
        for start in (0, 10):
            try:
                data = _get_json(
                    session,
                    api_url,
                    params={
                        "domain": domain,
                        "query": "intern",
                        "location": loc_filter,
                        "start": start,
                        "sort_by": "timestamp",
                    },
                )
            except Exception:
                if loc_filter == "United States" and start == 0:
                    raise
                break
            payload = data.get("data") if isinstance(data, dict) else None
            positions = payload.get("positions") if isinstance(payload, dict) else None
            if not isinstance(positions, list) or not positions:
                break
            for pos in positions:
                if not isinstance(pos, dict):
                    continue
                pid = str(pos.get("id") or "")
                if pid and pid in seen_ids:
                    continue
                if pid:
                    seen_ids.add(pid)
                raw_positions.append(pos)
            # Stop paginating once we've moved past the 2-day freshness window.
            last_ts = positions[-1].get("postedTs") or positions[-1].get("creationTs")
            last_age = _parse_epoch_s_age(last_ts, now)
            if len(positions) < 10 or (last_age.endswith("d") and int(last_age[:-1]) >= 2):
                break

    rows: list[dict[str, Any]] = []
    for pos in raw_positions:
        title = str(pos.get("name") or "").strip()
        if not title or not _INTERN_COOP_RE.search(title):
            continue
        dept = str(pos.get("department") or "").strip()
        if not is_tech_intern_role(title, dept):
            continue

        pos_url = str(pos.get("positionUrl") or "").strip()
        pid = str(pos.get("id") or "").strip()
        if pos_url.startswith("https://"):
            link = _valid_https_url(pos_url)
        elif pos_url:
            if not pos_url.startswith("/"):
                pos_url = "/" + pos_url
            link = _valid_https_url(f"https://{host}{pos_url}")
        elif pid:
            link = f"https://{host}/careers/job/{pid}"
        else:
            continue
        if not link:
            continue

        raw_locs = pos.get("locations")
        locs = [str(x).strip() for x in raw_locs[:4] if x] if isinstance(raw_locs, list) else []
        location = " | ".join(locs)
        age = _parse_epoch_s_age(pos.get("postedTs") or pos.get("creationTs"), now)
        rows.append(_make_raw_row(company, title, location, age, link))
    return rows


def _fetch_eightfold_v2(session: requests.Session, entry: dict[str, Any],
                        now: datetime) -> list[dict[str, Any]]:
    host = entry["host"]
    domain = entry["domain"]
    company = entry["company"]
    api_url = f"https://{host}/api/apply/v2/jobs"

    data = _get_json(
        session,
        api_url,
        params={
            "domain": domain,
            "query": "intern",
            "start": 0,
            "num": 30,
            "sort_by": "new",
        },
    )
    positions = data.get("positions") if isinstance(data, dict) else None
    if not isinstance(positions, list):
        raise ValueError(f"unexpected Eightfold v2 payload for {host}")

    rows: list[dict[str, Any]] = []
    for pos in positions:
        if not isinstance(pos, dict):
            continue
        title = str(pos.get("name") or "").strip()
        if not title or not _INTERN_COOP_RE.search(title):
            continue
        dept = str(pos.get("department") or "").strip()
        if not is_tech_intern_role(title, dept):
            continue

        raw_url = str(pos.get("canonicalPositionUrl") or "").strip()
        pid = str(pos.get("id") or "").strip()
        link = _valid_https_url(raw_url) or (f"https://{host}/careers/job/{pid}" if pid else None)
        if not link:
            continue

        raw_locs = pos.get("locations")
        if isinstance(raw_locs, list) and raw_locs:
            location = " | ".join(str(x).strip() for x in raw_locs[:4] if x)
        else:
            location = str(pos.get("location") or "").strip()
        age = _parse_epoch_s_age(pos.get("t_create") or pos.get("t_update"), now)
        rows.append(_make_raw_row(company, title, location, age, link))
    return rows


def _fetch_smartrecruiters(session: requests.Session, entry: dict[str, Any],
                           now: datetime) -> list[dict[str, Any]]:
    slug = entry["slug"]
    company = entry["company"]
    api_url = f"https://api.smartrecruiters.com/v1/companies/{quote(slug, safe='')}/postings"

    data = _get_json(session, api_url, params={"q": "intern", "limit": 100})
    content = data.get("content") if isinstance(data, dict) else None
    if not isinstance(content, list):
        raise ValueError(f"unexpected SmartRecruiters payload for {slug}")

    rows: list[dict[str, Any]] = []
    for job in content:
        if not isinstance(job, dict):
            continue
        title = str(job.get("name") or "").replace("\xa0", " ").strip()
        if not title or not _INTERN_COOP_RE.search(title):
            continue
        dept_obj = job.get("department")
        dept = str(dept_obj.get("label") or "").strip() if isinstance(dept_obj, dict) else ""
        if not is_tech_intern_role(title, dept):
            continue

        jid = str(job.get("id") or "").strip()
        if not jid:
            continue
        link = f"https://jobs.smartrecruiters.com/{slug}/{jid}"

        loc_obj = job.get("location") if isinstance(job.get("location"), dict) else {}
        location = str(loc_obj.get("fullLocation") or "").strip()
        if not location:
            parts = [str(loc_obj.get(k) or "").strip() for k in ("city", "region", "country")]
            location = ", ".join(p for p in parts if p)
        if loc_obj.get("remote") is True and "remote" not in location.lower():
            location = f"{location} (Remote)" if location else "Remote"

        age = _parse_iso_age(job.get("releasedDate"), now)
        rows.append(_make_raw_row(company, title, location, age, link))
    return rows


def _fetch_oracle(session: requests.Session, entry: dict[str, Any],
                  now: datetime) -> list[dict[str, Any]]:
    host = entry["host"]
    site = entry["site"]
    company = entry["company"]
    api_url = (
        f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
        f"?onlyData=true&expand=requisitionList.secondaryLocations"
        f"&finder=findReqs;siteNumber={quote(site, safe='')},"
        f"limit=40,keyword=intern,sortBy=POSTING_DATES_DESC"
    )
    data = _get_json(session, api_url)
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        raise ValueError(f"unexpected Oracle Cloud payload for {host}/{site}")
    reqs = items[0].get("requisitionList")
    if not isinstance(reqs, list):
        return []

    rows: list[dict[str, Any]] = []
    for req in reqs:
        if not isinstance(req, dict):
            continue
        title = str(req.get("Title") or "").strip()
        if not title or not _INTERN_COOP_RE.search(title):
            continue
        dept = str(req.get("Organization") or "").strip()
        if not is_tech_intern_role(title, dept):
            continue

        jid = str(req.get("Id") or "").strip()
        if not jid:
            continue
        link = f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{jid}"

        location = str(req.get("PrimaryLocation") or "").strip()
        workplace = str(req.get("WorkplaceType") or "").strip().lower()
        if workplace == "remote" and "remote" not in location.lower():
            location = f"{location} (Remote)" if location else "Remote"

        age = _parse_date_age(req.get("PostedDate"), now)
        rows.append(_make_raw_row(company, title, location, age, link))
    return rows


def _fetch_deshaw(session: requests.Session, entry: dict[str, Any],
                  now: datetime) -> list[dict[str, Any]]:
    del now  # D. E. Shaw's listing carries no posting timestamp; snapshot diff detects new IDs.
    company = entry["company"]
    resp = _request_with_retry(session, "https://www.deshaw.com/careers/internships")
    m = _NEXT_DATA_RE.search(resp.text)
    if not m:
        raise ValueError("could not find __NEXT_DATA__ on D. E. Shaw internships page")
    nd = json.loads(m.group(1))
    internships = (
        nd.get("props", {}).get("pageProps", {}).get("internships")
        if isinstance(nd, dict) else None
    )
    if not isinstance(internships, list):
        raise ValueError("unexpected D. E. Shaw __NEXT_DATA__ structure")

    rows: list[dict[str, Any]] = []
    for item in internships:
        if not isinstance(item, dict):
            continue
        d = item.get("data") if isinstance(item.get("data"), dict) else item
        if d.get("activeOnJobsListing") is False:
            continue
        title = str(d.get("displayName") or "").strip()
        if not title or not _INTERN_COOP_RE.search(title):
            continue
        dept_obj = d.get("department")
        dept = str(dept_obj.get("name") or "").strip() if isinstance(dept_obj, dict) else ""
        if not is_tech_intern_role(title, dept):
            continue

        job_url = str(d.get("jobUrl") or "").strip().lstrip("/")
        if not job_url:
            continue
        link = _valid_https_url(f"https://www.deshaw.com/careers/{job_url}")
        if not link:
            continue

        # D. E. Shaw puts the office city in parentheses inside displayName,
        # e.g. "Software Developer Intern (New York) – Summer 2027".
        loc_m = _PAREN_LOC_RE.search(title)
        location = loc_m.group(1).strip() if loc_m else ""
        rows.append(_make_raw_row(company, title, location, "", link))
    return rows


_FETCHERS = {
    "greenhouse": _fetch_greenhouse,
    "ashby": _fetch_ashby,
    "lever": _fetch_lever,
    "workday": _fetch_workday,
    "amazon": _fetch_amazon,
    "google": _fetch_google,
    "eightfold_pcsx": _fetch_eightfold_pcsx,
    "eightfold_v2": _fetch_eightfold_v2,
    "smartrecruiters": _fetch_smartrecruiters,
    "oracle": _fetch_oracle,
    "deshaw": _fetch_deshaw,
}


def poll_ats_watchlist(
    watchlist: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    max_workers: int = ATS_WORKERS,
) -> list[tuple[dict[str, Any], list[dict[str, Any]] | None, str | None]]:
    """Concurrently poll every entry in the watchlist.

    Returns a list of (entry, rows, error_str) in the original watchlist
    order. A failure on one board never affects any other board.
    """
    now = now or datetime.now(timezone.utc)
    if not watchlist:
        return []

    global _ACTIVE_WD_BREAKER
    _ACTIVE_WD_BREAKER = _WorkdayCircuitBreaker()

    def _run_one(entry: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]] | None, str | None]:
        fetcher = _FETCHERS.get(entry["ats"].lower())
        if fetcher is None:
            return entry, None, f"unsupported ATS: {entry['ats']}"
        session = requests.Session()
        session.headers.update({"User-Agent": _USER_AGENT})
        try:
            return entry, fetcher(session, entry, now), None
        except RateLimitError as e:
            return entry, None, f"{RATE_LIMIT_PREFIX}{e}"
        except Exception as e:
            return entry, None, str(e)
        finally:
            session.close()

    indexed_fast = [(i, e) for i, e in enumerate(watchlist) if e["ats"].lower() != "workday"]
    by_cluster: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for i, e in enumerate(watchlist):
        if e["ats"].lower() == "workday":
            by_cluster.setdefault(e["wd"].lower(), []).append((i, e))
    indexed_wd: list[tuple[int, dict[str, Any]]] = []
    cluster_order = sorted(by_cluster.keys(), key=lambda c: (0 if c == "wd3" else 1, c))
    while any(by_cluster[c] for c in cluster_order):
        for c in cluster_order:
            if by_cluster[c]:
                indexed_wd.append(by_cluster[c].pop(0))

    results: list[tuple[dict[str, Any], list[dict[str, Any]] | None, str | None] | None] = [None] * len(watchlist)

    try:
        with (
            concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as fast_pool,
            concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(4, len(cluster_order)))) as wd_pool,
        ):
            futures = {fast_pool.submit(_run_one, e): i for i, e in indexed_fast}
            futures.update({wd_pool.submit(_run_one, e): i for i, e in indexed_wd})
            for fut in concurrent.futures.as_completed(futures):
                results[futures[fut]] = fut.result()
    finally:
        _ACTIVE_WD_BREAKER = None

    return [r for r in results if r is not None]


if __name__ == "__main__":
    lane = sys.argv[1] if len(sys.argv) > 1 else "full"
    t0 = time.monotonic()
    wl = filter_watchlist_lane(load_watchlist(), lane)
    results = poll_ats_watchlist(wl)
    elapsed = time.monotonic() - t0
    ok = sum(1 for _, rows, err in results if err is None)
    rate_limited = [(ats_source_id(e), err) for e, _, err in results if is_rate_limit_error(err)]
    failed = [(ats_source_id(e), err) for e, _, err in results if err is not None and not is_rate_limit_error(err)]
    total_rows = sum(len(rows or []) for _, rows, err in results if err is None)
    fresh_rows = []
    for e, rows, err in results:
        if err or not rows:
            continue
        for r in rows:
            age = r["cells"][-1]
            if age.endswith("h") or age in ("0d", "1d", ""):
                fresh_rows.append((ats_display_label(e), r))
    print(f"[{lane}] Polled {len(wl)} ATS boards in {elapsed:.1f}s: {ok} ok, {len(rate_limited)} rate-limited, {len(failed)} failed, "
          f"{total_rows} tech intern/co-op rows ({len(fresh_rows)} fresh <2d).")
    if failed:
        print("Failed boards:")
        for sid, err in failed:
            print(f"  FAIL {sid}: {err}")
    print("\nSample fresh (<2d) direct ATS rows:")
    for lbl, r in fresh_rows[:30]:
        print(f"  [{lbl}] {r['cells'][0]} — {r['cells'][1]} | {r['cells'][2]} | {r['cells'][3]} | {r['link']}")
