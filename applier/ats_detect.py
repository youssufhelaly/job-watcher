"""ATS URL detection, validation, and normalization for Auto-Fill.

Strictly allowlists Greenhouse, Ashby, and Lever single-job URLs so the
browser automation never navigates to or fills arbitrary untrusted pages.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

GREENHOUSE_HOSTS = frozenset({
    "boards.greenhouse.io",
    "job-boards.greenhouse.io",
    "boards.eu.greenhouse.io",
    "job-boards.eu.greenhouse.io",
})
LEVER_HOSTS = frozenset({"jobs.lever.co", "jobs.eu.lever.co"})
ASHBY_HOSTS = frozenset({"jobs.ashbyhq.com"})

_GREENHOUSE_JOB_PATH_RE = re.compile(r"^/(?:[^/]+/)+jobs/\d+(?:/.*)?$", re.IGNORECASE)
_UUID_LIKE_RE = re.compile(r"^[0-9a-f]{8,}(?:-[0-9a-f]{4,}){0,4}$", re.IGNORECASE)

_TRACKING_PARAMS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "ref", "source", "s", "src", "gh_src",
})


def detect_ats(url: str) -> str | None:
    """Return 'greenhouse', 'ashby', or 'lever' if URL is a supported single-job
    posting, else None. Mirrors check_jobs.detect_autofill_ats().
    """
    if not url or not isinstance(url, str):
        return None
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None

    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    query = parse_qs(parsed.query)

    gh_jid = (query.get("gh_jid") or [""])[0].strip()
    if host in GREENHOUSE_HOSTS:
        if _GREENHOUSE_JOB_PATH_RE.match(path):
            return "greenhouse"
        if path.rstrip("/").lower().endswith("/embed/job_app") and (query.get("token") or [""])[0].strip().isdigit():
            return "greenhouse"
        if gh_jid.isdigit():
            return "greenhouse"
        return None
    if gh_jid.isdigit():
        return "greenhouse"

    if host in ASHBY_HOSTS:
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 2 and parts[0].lower() != "embed" and _UUID_LIKE_RE.match(parts[1]):
            return "ashby"
        return None

    if host in LEVER_HOSTS:
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 2 and _UUID_LIKE_RE.match(parts[1]):
            return "lever"
        return None

    return None


def is_direct_greenhouse_host(url: str) -> bool:
    """True when URL points directly to a greenhouse.io host (not a custom domain)."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host in GREENHOUSE_HOSTS or host.endswith(".greenhouse.io")


def normalize_apply_url(url: str) -> tuple[str, str]:
    """Validate URL against the ATS allowlist and normalize it to open directly
    on the application form where possible.

    Returns (normalized_url, ats). Raises ValueError for unsupported/unsafe URLs.
    """
    if not url or not isinstance(url, str):
        raise ValueError("Empty or invalid URL.")
    clean = url.strip()
    ats = detect_ats(clean)
    if not ats:
        raise ValueError(
            "URL is not a supported Greenhouse, Ashby, or Lever single-job posting."
        )

    parsed = urlparse(clean)
    if parsed.scheme != "https":
        # Upgrade plain http ATS links to https for transport security
        parsed = parsed._replace(scheme="https")

    qs = parse_qs(parsed.query, keep_blank_values=False)

    if ats == "ashby":
        parts = [p for p in parsed.path.split("/") if p]
        # https://jobs.ashbyhq.com/<slug>/<uuid>/application (strip embed=true & tracking)
        norm_path = f"/{parts[0]}/{parts[1]}/application"
        kept_qs = {
            k: v for k, v in qs.items()
            if k.lower() not in _TRACKING_PARAMS and k.lower() != "embed"
        }
        norm_url = urlunparse(parsed._replace(
            path=norm_path,
            query=urlencode(kept_qs, doseq=True),
            fragment="",
        ))
        return norm_url, "ashby"

    if ats == "lever":
        parts = [p for p in parsed.path.split("/") if p]
        # https://jobs.lever.co/<slug>/<uuid>/apply
        norm_path = f"/{parts[0]}/{parts[1]}/apply"
        kept_qs = {k: v for k, v in qs.items() if k.lower() not in _TRACKING_PARAMS}
        norm_url = urlunparse(parsed._replace(
            path=norm_path,
            query=urlencode(kept_qs, doseq=True),
            fragment="",
        ))
        return norm_url, "lever"

    # Greenhouse: preserve functional query params (gh_jid, token, for)
    kept_qs = {k: v for k, v in qs.items() if k.lower() not in _TRACKING_PARAMS}
    norm_url = urlunparse(parsed._replace(
        query=urlencode(kept_qs, doseq=True),
        fragment="",
    ))
    return norm_url, "greenhouse"
