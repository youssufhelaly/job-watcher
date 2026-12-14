#!/usr/bin/env python3
"""
check_jobs.py

Watches a list of GitHub repos for newly-added job/internship rows and
sends a push notification for each one. Handles the two table formats
these tracker repos commonly use:
  - HTML <table><tr><td> rows (e.g. SimplifyJobs/Summer-Internships style)
  - Markdown "| cell | cell |" pipe-table rows

New rows are detected with a SET difference on a stable identity key
(the job's real application link, when one exists) rather than a
line-by-line diff. This matters because these repos frequently re-sort
their table (e.g. "actively hiring" first) -- a positional diff would
misfire on every reorder, a set diff will not.

State (last-seen README per repo) lives in state/<owner>_<repo>.txt so
this script only has to compare "what's there now" to "what was there
last time it ran."

Notifications go to a Discord channel via webhook, set through the
DISCORD_WEBHOOK_URL environment variable. If it isn't set, the script
prints what it would have sent instead (dry run), which is handy for
testing without spamming the channel.

DISCORD_BOT_TOKEN is optional and does one thing: pre-place the triage
emoji on each card, which a webhook is not allowed to do. Postings
deliver normally without it.
"""

import os
import re
import sys
import html
import json
import base64
import hashlib
import tempfile
import time
from datetime import datetime, timezone, date
from urllib.parse import urlparse, parse_qs, urlencode, quote
from pathlib import Path

import requests
from bs4 import BeautifulSoup

from ats_sources import (
    ATS_REPO_ID,
    WATCHLIST_FILE,
    ats_display_label,
    ats_source_id,
    filter_watchlist_lane,
    is_rate_limit_error,
    is_software_intern_role,
    load_watchlist,
    poll_ats_watchlist,
)
from company_tiers import (
    CompanyTierResult,
    company_meets_bar,
    get_classifier,
    get_min_company_tier,
)

# ---------------------------------------------------------------------------
# 1. CONFIG -- replace with your four repos, "owner/repo" format
# ---------------------------------------------------------------------------
# Each entry is (owner/repo, file). Several of these repos keep more than
# one list -- speedyapply splits USA/International and Internship/New-Grad
# across four separate files, and only the README is linked as the "main"
# one. Watching just the README there would miss roughly 85% of the repo.
# Each entry is (owner/repo, file, filter).
#
#   "all"        -- take every row in the file
#   "intern_coop"-- take only rows whose role reads as an internship or
#                   co-op. Used on the new-grad lists, which are mostly
#                   full-time graduate roles you don't want, but which
#                   do contain the occasional stray co-op.
#
# Several of these repos keep more than one list: speedyapply splits
# USA/International and Internship/New-Grad across four files, and only
# the README is linked as the "main" one. Watching just the README there
# would miss roughly 85% of the repo.
SOURCES = [
    # Renamed from Summer2026-Internships when the season rolled over on
    # 2026-07-29. GitHub 301s the old name, so the fetch kept working and
    # the swap was invisible until 76 rows looked new at once -- pin the
    # current name so the source label matches what the rows actually are.
    ("SimplifyJobs/Summer2027-Internships", "README.md",       "all"),
    ("vanshb03/Summer2027-Internships",     "README.md",       "all"),

    ("speedyapply/2027-SWE-College-Jobs",   "README.md",       "all"),
    ("speedyapply/2027-SWE-College-Jobs",   "INTERN_INTL.md",  "all"),
    ("speedyapply/2027-AI-College-Jobs",    "README.md",       "all"),
    ("speedyapply/2027-AI-College-Jobs",    "INTERN_INTL.md",  "all"),

    # New-grad lists: scanned, but only intern/co-op rows are kept. A
    # handful of co-ops get filed here by mistake and would otherwise be
    # missed entirely.
    ("speedyapply/2027-SWE-College-Jobs",   "NEW_GRAD_USA.md",  "intern_coop"),
    ("speedyapply/2027-SWE-College-Jobs",   "NEW_GRAD_INTL.md", "intern_coop"),
    ("speedyapply/2027-AI-College-Jobs",    "NEW_GRAD_USA.md",  "intern_coop"),
    ("speedyapply/2027-AI-College-Jobs",    "NEW_GRAD_INTL.md", "intern_coop"),
]

# Matches "Intern", "Internship", "Co-op", "Coop", "Co op", "Co-op_Spring"
# -- but NOT "internal". Plain \b fails here because an underscore counts
# as a word character, so "Co-op_Spring 2027" wouldn't match; the explicit
# lookarounds treat anything non-alphanumeric as a boundary.
INTERN_COOP_RE = re.compile(
    r"(?<![a-z0-9])(intern(?:ships?|s)?|co[-\s_]?ops?)(?![a-z0-9])", re.I
)


# Roles to drop everywhere, on every list, regardless of the filter mode.
#
# Two separate things get dropped, and they fail the intern/co-op filter
# in opposite ways:
#
#   grad-level -- a real internship, but for PhD / master's / MBA
#                 students. "Quantitative Researcher PhD Intern" is an
#                 internship you cannot apply to.
#   new-grad   -- not an internship at all, just filed as if it were.
#
# Set either flag to 0 to get those back as tagged-but-delivered.
EXCLUDE_GRAD_LEVEL = os.environ.get("EXCLUDE_GRAD_LEVEL", "1") != "0"
EXCLUDE_NEW_GRAD = os.environ.get("EXCLUDE_NEW_GRAD", "1") != "0"

# Markers that an internship is pitched at postgraduates. These override
# the intern/co-op check -- the role IS an internship, which is exactly
# why the word "intern" can't rescue it.
GRAD_LEVEL_TERMS = [
    "phd", "ph.d", "ph.d.", "doctoral", "doctorate",
    "postdoc", "post-doc", "postdoctoral",
    "graduate student", "grad student", "graduate students",
    "masters student", "master's student", "ms/phd", "msc/phd",
    "master's", "masters", "master of",
    "m.s.", "m.s", "ms", "msc", "m.sc.", "m.sc", "meng", "m.eng", "m.eng.",
    "graduate intern", "graduate research", "graduate level",
    "grad intern", "grad internship", "grad co-op", "grad coop",
    "postgraduate", "post-graduate", "mba",
]

# Phrases, never the bare word "graduate" -- these lists carry real
# internships called "Graduation Internship" (Accenture runs several),
# and matching "graduate" alone would throw them away. Every term here
# names a full-time entry-level role.
NEW_GRAD_TERMS = [
    "new grad", "new grads", "new graduate", "new graduates", "newgrad",
    "graduate program", "graduate programme", "graduate scheme",
    "graduate rotational", "grad program", "graduate trainee",
    "graduate analyst", "graduate engineer", "graduate developer",
    "graduate consultant", "graduate scientist", "campus hire",
    "entry level", "entry-level",
]

# "New grad" explicitly names a full-time role -- even when the title
# mentions "for current/previous interns" as an eligibility note.
_EXPLICIT_NEW_GRAD_RE = re.compile(
    r"(?<![a-z0-9])(new\s+grads?|new\s+graduates?|newgrad)(?![a-z0-9])", re.I
)


# The word "graduate" on its own, anywhere in the title or the apply
# link's slug. Letter lookarounds, so "Undergraduate", "Graduation" and
# "2028 Graduates" (an undergrad role aimed at a class year) all survive,
# while "Data Analytics Graduate Internship", "Software Engineer Graduate
# Co-op" and "Graduate Leadership Internship Program" do not. The slug
# matters because Simplify rewrites titles: Freddie Mac's
# "Risk-Management-Graduate-Intern" is listed as "Quantitative Risk
# Management Intern". Only the last path segment, though -- LSEG's
# undergrad internships all sit under a "Graduate_Careers" site.
_GRADUATE_WORD_RE = re.compile(r"(?<![a-z])graduate(?![a-z])", re.I)

# Simplify's legend: "🎓 Advanced degree required (Master's, PhD, MBA)".
ADVANCED_DEGREE_MARKER = "\U0001F393"   # 🎓


# A role open to undergrads is not a graduate role, even when it's also
# open to grads: "BS/MS/PhD Intern", "Intern - Undergraduate & Master's".
_UNDERGRAD_OK_RE = re.compile(
    r"(?<![a-z])(undergrad(uate)?s?|bachelor'?s?|bachelor[\s-]s|bs|b\.s\.|bsc|b\.sc\.)(?![a-z])", re.I)


# Unambiguous degree markers safe to match inside URL slugs (where bare
# "ms" could be Mississippi, e.g. "...-Jackson-MS_R123").
SLUG_GRAD_TERMS = [
    "phd", "ph d", "doctoral", "doctorate",
    "postdoc", "post doc", "postdoctoral",
    "master s", "masters", "master of",
    "msc", "m sc", "meng", "m eng", "ms phd", "msc phd",
    "graduate student", "grad student", "graduate intern", "grad intern",
    "graduate research", "postgraduate", "post graduate", "mba",
]


def excluded_role(role: str, link: str | None = None) -> str | None:
    """Why this role is being dropped, or None to keep it."""
    slug_raw = urlparse(link or "").path.rstrip("/").rsplit("/", 1)[-1]
    slug = re.sub(r"[-_]+", " ", slug_raw)
    undergrad_ok = bool(_UNDERGRAD_OK_RE.search(role) or _UNDERGRAD_OK_RE.search(slug))

    # Grad-level overrides everything, including the intern check -- except
    # a title or slug that says undergrads can apply (e.g. "BS/MS/PhD" or
    # "Bachelor-s-Master-s").
    if EXCLUDE_GRAD_LEVEL and not undergrad_ok and (
        _GRAD_LEVEL_RE.search(role)
        or _SLUG_GRAD_LEVEL_RE.search(slug)
        or ADVANCED_DEGREE_MARKER in role
        or _GRADUATE_WORD_RE.search(role)
        or _GRADUATE_WORD_RE.search(slug)
    ):
        return "grad-level"

    # Explicit "new grad" roles are full-time even when eligibility text
    # mentions interns ("Returning New Grad SWE - For Previous Interns ONLY").
    if EXCLUDE_NEW_GRAD and _EXPLICIT_NEW_GRAD_RE.search(role):
        return "new-grad"

    # A title LEADING with "Graduate" means a graduate-student or UK
    # new-grad role ("Graduate Software Engineer") unless explicitly
    # marked undergrad-eligible. "Graduation Internship" is not matched.
    if EXCLUDE_NEW_GRAD and not undergrad_ok and re.match(r"\s*graduate(?![a-z])", role, re.I):
        return "new-grad"

    # Other new-grad phrases do NOT override an explicit intern/co-op role.
    # Real examples that must survive: Boeing's "Intern to Entry Level
    # Conversion Intern Program" and "Entry-Level Software Engineer -
    # Internship".
    if EXCLUDE_NEW_GRAD and _NEW_GRAD_RE.search(role) and not INTERN_COOP_RE.search(role):
        return "new-grad"

    return None


# "Internship application is closed" in both Simplify's and vanshb03's
# legends. Worth dropping for two reasons, and the second one is not
# obvious: the marker does not sit ALONGSIDE the apply link, it REPLACES
# it. So a row changes identity the moment it closes -- ledger_key falls
# off its URL branch onto the repo-scoped text branch, the ledger has no
# record of that second key, and the posting is announced again at
# exactly the moment it stops being applicable.
#
# find_new_rows filters both snapshots, so a row closing now registers as
# neither an addition nor a removal -- it just goes quiet. And if it
# reopens, the link comes back, the key reverts to the URL already sitting
# in the ledger, and it stays suppressed.
CLOSED_MARKER = "\U0001F512"          # 🔒


# Regions worth an alert. Anything else is dropped before it reaches the
# diff, same as a closed or grad-level row. Set ALLOWED_REGIONS=all to
# get international postings back.
_allowed = os.environ.get("ALLOWED_REGIONS", "USA,Canada")
ALLOWED_REGIONS = None if _allowed.strip().lower() == "all" else {
    r.strip() for r in _allowed.split(",") if r.strip()
}

# Minimum company quality tier worth alerting on, benchmarked against
# Autodesk ("B"). "B" keeps S (Elite), A (Great), B (Autodesk level), and
# E (unlisted high-pay >= $35/hr or prestige-marked arguables). Set to
# "A" or "S" to tighten further, or "all" to disable company filtering.
MIN_COMPANY_TIER = get_min_company_tier()

# Keep all alerts focused on software-related roles (SWE, AI/ML, Data Eng/
# Science, Security, Cloud/Infra, Firmware/Embedded, Quant Dev, SDET) across
# both GitHub lists and direct ATS boards. Set SOFTWARE_ONLY=0 to restore
# electrical/hardware/UX/PM roles.
SOFTWARE_ONLY = os.environ.get("SOFTWARE_ONLY", "1") != "0"


def company_tier_for_row(row: dict) -> CompanyTierResult:
    """Resolve the company's prestige tier (S / A / B / E / None)."""
    cells = row.get("cells") or []
    company = cells[0] if cells else ""
    pay_text = cells[3] if len(cells) > 3 else ""
    return get_classifier().classify_company(company, pay_text=pay_text)


def keep_row(row: dict, mode: str, label: str = "") -> bool:
    cells = row.get("cells") or []
    company = cells[0] if cells else ""
    role = cells[1] if len(cells) > 1 else ""
    location = cells[2] if len(cells) > 2 else ""
    pay_text = cells[3] if len(cells) > 3 else ""

    # Checked across every cell, not just the role: these repos put the
    # marker in whichever column held the apply link.
    if any(CLOSED_MARKER in c for c in cells):
        return False

    if excluded_role(role, row.get("link")):
        return False

    # None means nothing -- cell, link or file name -- says where the job
    # is. Kept: a stray foreign posting is cheaper than a missed US one.
    region = region_of(label, location, row.get("link"), role)
    if ALLOWED_REGIONS is not None and region is not None and region not in ALLOWED_REGIONS:
        return False

    # Company quality floor (default "B" = Autodesk level and above).
    if MIN_COMPANY_TIER != "ALL" and not company_meets_bar(
        company, pay_text=pay_text, min_tier=MIN_COMPANY_TIER
    ):
        return False

    if SOFTWARE_ONLY and not is_software_intern_role(role):
        return False

    if mode == "all":
        return True
    return bool(INTERN_COOP_RE.search(role))


# ---------------------------------------------------------------------------
# 1b. CATEGORIES -- the tags stamped on each card
# ---------------------------------------------------------------------------
# Ten source files with overlapping contents means "where did this come
# from" is not obvious from the posting itself, and the interesting
# questions (is it a big name? is it AI? can I even apply?) aren't
# answered by the source at all. So every posting gets classified on four
# axes and the tags ride along on the card.
#
# All of it is derived from the row text, so it costs nothing per run and
# can't fail a delivery. Everything below is meant to be edited -- add
# companies you care about, drop tiers you don't.

# Company tiers, most specific first: a name matched by an earlier tier
# is not tested against later ones (Google is FAANG, not Big Tech).
COMPANY_TIERS = [
    ("⭐ FAANG", [
        "meta", "facebook", "apple", "amazon", "aws", "netflix",
        "google", "alphabet", "youtube",
    ]),
    ("\U0001F9EA AI lab", [
        "openai", "anthropic", "deepmind", "google deepmind", "mistral",
        "cohere", "scale ai", "perplexity", "xai", "hugging face",
        "figure", "waymo", "cruise", "midjourney", "runway",
        "character.ai", "inflection", "adept", "sakana",
        "thinking machines", "poolside", "physical intelligence",
        "elevenlabs", "modal", "harvey", "cognition", "together ai",
        "fireworks ai", "baseten", "applied intuition",
    ]),
    ("\U0001F4C8 Quant", [
        "jane street", "citadel", "citadel securities", "two sigma",
        "hudson river trading", "hrt", "optiver", "imc", "imc trading",
        "jump trading", "de shaw", "d. e. shaw", "akuna capital",
        "susquehanna", "sig", "point72", "millennium", "drw",
        "old mission", "belvedere", "five rings", "virtu",
        "tower research", "xtx", "squarepoint", "balyasny", "cubist",
        "peak6", "group one", "radix", "qube", "marshall wace",
    ]),
    ("\U0001F3E2 Big Tech", [
        "microsoft", "nvidia", "tesla", "uber", "lyft", "airbnb",
        "stripe", "databricks", "snowflake", "salesforce", "adobe",
        "intel", "amd", "qualcomm", "ibm", "oracle", "linkedin",
        "tiktok", "bytedance", "snap", "spotify", "pinterest",
        "dropbox", "cloudflare", "palantir", "roblox", "coinbase",
        "samsung", "sony", "bloomberg", "atlassian", "shopify",
        "servicenow", "vmware", "cisco", "dell", "hp", "sap",
        "paypal", "block", "square", "doordash", "instacart",
        "reddit", "discord", "figma", "notion", "canva", "twilio",
        "datadog", "mongodb", "hubspot", "zoom", "slack",
        # Names that actually show up in these lists in volume, mostly
        # semiconductor and industrial. Worth a tier because they hire
        # heavily for the hardware roles tagged below.
        "tencent", "alibaba", "baidu", "huawei", "xiaomi", "asml",
        "nxp", "bosch", "siemens", "philips", "hitachi", "panasonic",
        "ericsson", "nokia", "tsmc", "micron", "texas instruments",
        "analog devices", "broadcom", "arm", "marvell", "infineon",
        "stmicroelectronics", "renesas", "rivian", "motorola",
        "ge", "honeywell", "abb", "schneider electric", "lockheed",
    ]),
]

# Companies whose name merely starts with a tier name.
NOT_TIERED = {"cohere health", "snap finance", "snap one", "block island"}

# Role-text domains. A posting can carry more than one of these.
ROLE_DOMAINS = [
    ("\U0001F9E0 AI/ML", [
        "machine learning", "ml", "ai", "artificial intelligence",
        "deep learning", "nlp", "llm", "computer vision", "cv",
        "data scien", "research scientist", "perception", "robotics",
        "reinforcement learning", "generative", "genai", "mlops",
    ]),
    ("\U0001F527 Hardware", [
        "hardware", "embedded", "firmware", "fpga", "asic", "rtl",
        "silicon", "verification", "signal processing", "dsp", "rf",
        "analog", "pcb", "vlsi", "soc", "system on chip", "system-on-chip",
    ]),
    ("\U0001F510 Security", [
        "security", "cybersecurity", "cyber security", "secops", "soc analyst",
        "cryptography", "appsec", "infosec", "malware",
        "penetration", "vulnerability",
    ]),
]

_HARDWARE_NON_SOC_RE = re.compile(
    r"(?<![a-z0-9])(hardware|embedded|firmware|fpga|asic|rtl|silicon|"
    r"verification|signal processing|dsp|rf|analog|pcb|vlsi|"
    r"system on chip|system-on-chip)(?![a-z0-9])", re.I
)
_CYBER_RE = re.compile(r"(?<![a-z0-9])(cybersecurity|cyber|security|secops|infosec|appsec)(?![a-z0-9])", re.I)

# Roles you cannot apply to are worth flagging loudly -- several of these
# lists are thick with PhD-only research internships.
PHD_ONLY = ["phd", "ph.d", "doctoral", "doctorate"]

US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI",
    "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI",
    "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC",
    "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT",
    "VT", "VA", "WA", "WV", "WI", "WY", "DC", "PR",
}
CA_PROVINCES = {"ON", "QC", "BC", "AB", "MB", "SK", "NS", "NB", "NL", "PE"}
US_NAMES = {"USA", "US", "U.S.", "U.S.A.", "UNITED STATES"}

# Simplify's own shorthand, which carries no state code at all.
US_ABBREVIATIONS = {"USA", "US", "NYC", "SF", "LA"}

# Capitalized names, matched case-sensitively and only required to END on
# a word boundary. Simplify's multi-location cells lose their <br>s to
# get_text(), so "Washington" and "Oregon" arrive as "WashingtonOregon".
US_PLACE_NAMES = [
    "United States", "Puerto Rico", "Alabama", "Alaska", "Arizona",
    "Arkansas", "California", "Colorado", "Connecticut", "Delaware",
    "Florida", "Georgia", "Hawaii", "Idaho", "Illinois", "Indiana", "Iowa", "Kansas",
    "Kentucky", "Louisiana", "Maine", "Maryland", "Massachusetts",
    "Michigan", "Minnesota", "Mississippi", "Missouri", "Montana",
    "Nebraska", "Nevada", "New Hampshire", "New Jersey", "New Mexico",
    "New York", "North Carolina", "North Dakota", "Ohio", "Oklahoma",
    "Oregon", "Pennsylvania", "Rhode Island", "South Carolina",
    "South Dakota", "Tennessee", "Texas", "Utah", "Vermont", "Virginia",
    "Washington", "Wisconsin", "Wyoming", "San Francisco", "Bay Area",
    "Silicon Valley", "Seattle", "Boston", "Chicago", "Los Angeles",
]
CA_PLACE_NAMES = [
    "Canada", "Ontario", "Quebec", "Québec", "British Columbia", "Alberta",
    "Manitoba", "Saskatchewan", "Nova Scotia", "New Brunswick",
    "Newfoundland", "Toronto", "Montreal", "Montréal", "Vancouver",
    "Ottawa", "Calgary", "Edmonton", "Mississauga", "Halifax", "Winnipeg",
    "Kitchener",
]


def _names_re(names: list[str]) -> re.Pattern:
    alts = "|".join(sorted((re.escape(n) for n in names), key=len, reverse=True))
    return re.compile(rf"(?:{alts})(?![a-z])")


_US_NAMES_RE = _names_re(US_PLACE_NAMES)
_CA_NAMES_RE = _names_re(CA_PLACE_NAMES)
# A run of capitals, minus a final one that starts the next word:
# "NYCSan Jose" gives "NYC", "Cambridge, MANYC" gives "MANYC".
_CAPS_RUN_RE = re.compile(r"[A-Z]{2,}(?=[A-Z][a-z])|[A-Z]{2,}(?![a-z])")


def _split_caps(run: str, vocab: set[str]) -> list[str] | None:
    """Split "SFNYC" into ["SF", "NYC"], or None if it isn't all codes."""
    if not run:
        return []
    for n in (3, 2):
        head = run[:n]
        if head in vocab:
            rest = _split_caps(run[n:], vocab)
            if rest is not None:
                return [head] + rest
    return None


def _term_re(terms: list[str]) -> re.Pattern:
    """Match any term as a whole word, tolerating punctuation in names.

    Same lookaround trick as INTERN_COOP_RE: plain \\b breaks on the
    short uppercase terms that matter most here. "ML" must not match
    inside "HTML", and "AI" must not match inside "Chair" -- with these
    lookarounds neither does, because the neighbouring character is
    alphanumeric in both cases.
    """
    alts = "|".join(sorted((re.escape(t) for t in terms), key=len, reverse=True))
    return re.compile(rf"(?<![a-z0-9])({alts})(?![a-z0-9])", re.I)


_TIER_RES = [(tag, _term_re(names)) for tag, names in COMPANY_TIERS]
_DOMAIN_RES = [(tag, _term_re(terms)) for tag, terms in ROLE_DOMAINS]
_PHD_RE = _term_re(PHD_ONLY)
# Used by excluded_role() above, which runs long after import.
_GRAD_LEVEL_RE = _term_re(GRAD_LEVEL_TERMS)
_SLUG_GRAD_LEVEL_RE = _term_re(SLUG_GRAD_TERMS)
_NEW_GRAD_RE = _term_re(NEW_GRAD_TERMS)


_REMOTE_RE = re.compile(r"(?<![a-z0-9])remote(?![a-z0-9])", re.I)
# European-only job-title conventions (German/French/Swedish/etc.) that
# never appear on US/Canada internships.
_FOREIGN_ROLE_RE = re.compile(
    r"(?<![a-z0-9])("
    r"werkstudent(?::?in)?|praktikum|praktikant(?::?in)?|examensarbete|"
    r"m/w/d(?:/x)?|w/m/d(?:/x)?|d/m/w(?:/x)?|m/f/d(?:/x)?|f/m/d(?:/x)?|"
    r"d/m/f(?:/x)?|m/f/x|m-w-d|m-f-d|d-m-w|h/f|f/h"
    r")(?![a-z0-9])", re.I
)
# Location cells that say only "Remote" or "Worldwide" (no city/country).
_GENERIC_REMOTE_LOC_RE = re.compile(r"^\s*(?:remote|worldwide)(?:\s*\+\s*\d+)?\s*$", re.I)


# Positive evidence that a job is outside the US and Canada. Checked
# AFTER the US/Canada names, so "Paris, TX", "London, ON", "Dublin, OH"
# and "New Mexico" are safe.
# Left out on purpose because a US place shares the name: Georgia,
# Lebanon (PA, NH), Jordan (MN), Malta (NY).
FOREIGN_COUNTRIES = [
    "UK", "U.K.", "UAE", "United Kingdom", "England", "Scotland", "Wales",
    "Northern Ireland", "Ireland", "France", "Germany", "Italy", "Spain",
    "Portugal", "Netherlands", "The Netherlands", "Belgium", "Luxembourg",
    "Switzerland", "Austria", "Denmark", "Sweden", "Norway", "Finland",
    "Iceland", "Poland", "Czechia", "Czech Republic", "Slovakia", "Hungary",
    "Romania", "Bulgaria", "Greece", "Croatia", "Serbia", "Slovenia",
    "Lithuania", "Latvia", "Estonia", "Ukraine", "Belarus", "Russia",
    "Armenia", "Azerbaijan", "Kazakhstan", "Uzbekistan", "Albania", "Moldova",
    "Turkey", "Türkiye", "Cyprus", "Israel", "United Arab Emirates",
    "Saudi Arabia", "Qatar", "Kuwait", "Bahrain", "Oman", "Egypt", "Morocco",
    "Tunisia", "Nigeria", "Ghana", "Kenya", "South Africa", "Botswana",
    "Mauritius", "Ethiopia", "Rwanda", "India", "Pakistan", "Bangladesh",
    "Sri Lanka", "Nepal", "China", "Hong Kong", "Macau", "Taiwan", "Japan",
    "South Korea", "Korea", "Singapore", "Malaysia", "Indonesia", "Thailand",
    "Vietnam", "Philippines", "Cambodia", "Australia", "New Zealand",
    "Mexico", "Brazil", "Argentina", "Chile", "Colombia", "Peru", "Uruguay",
    "Ecuador", "Costa Rica", "El Salvador", "Guatemala", "Panama",
    "Dominican Republic",
]
# Foreign cities that show up on their own. Checked AFTER _us_or_canada(),
# so US/CA namesakes with a state or province ("London, ON", "Paris, TX",
# "Dublin, OH", "Milan, TN") match USA/Canada first; a bare "London" or
# "Paris" with no state/province is International.
FOREIGN_CITIES = [
    "London", "Paris", "Munich", "Berlin", "Frankfurt", "Hamburg", "Stuttgart",
    "Cologne", "Düsseldorf", "Dusseldorf", "Ulm", "Warsaw", "Krakow", "Łódź",
    "Lodz", "Wroclaw", "Wrocław", "Gdansk", "Gdańsk", "Dublin", "Cork",
    "Glasgow", "Edinburgh", "Manchester", "Bristol", "Belfast", "Cardiff",
    "Milan", "Milano", "Torino", "Turin", "Florence", "Firenze", "Bologna",
    "Rome", "Roma", "Napoli", "Madrid", "Barcelona", "Getafe", "Valencia",
    "Seville", "Lisbon", "Porto", "Brussels", "Antwerp", "Ghent", "Amsterdam",
    "Rotterdam", "Utrecht", "Eindhoven", "Zurich", "Zürich", "Basel", "Geneva",
    "Zug", "Vienna", "Prague", "Budapest", "Bucharest", "Sofia", "Athens",
    "Stockholm", "Gothenburg", "Oslo", "Copenhagen", "Helsinki", "Tallinn",
    "Riga", "Vilnius", "Lyon", "Toulouse", "Marseille", "Nice",
    "Shanghai", "Beijing", "Shenzhen", "Suzhou", "Hangzhou", "Guangzhou",
    "Chengdu", "Nanjing", "Bengaluru", "Bangalore", "Hyderabad", "Pune",
    "Chennai", "Mumbai", "New Delhi", "Delhi", "Noida", "Gurgaon", "Gurugram",
    "Kolkata", "Ahmedabad", "Tokyo", "Osaka", "Seoul", "Taipei", "Hsinchu",
    "Bangkok", "Manila", "Jakarta", "Hanoi", "Ho Chi Minh", "Kuala Lumpur",
    "Petaling Jaya", "Sydney", "Melbourne", "Brisbane", "Auckland",
    "Dubai", "Abu Dhabi", "Riyadh", "Doha", "Tel Aviv", "Cairo", "Lagos",
    "Nairobi", "Johannesburg", "Cape Town", "Ebene", "Yerevan", "Gyumri",
    "São Paulo", "Sao Paulo", "Rio de Janeiro", "Brasília", "Brasilia",
    "Buenos Aires", "Santiago", "Bogotá", "Bogota", "Lima", "Monterrey",
    "Guadalajara", "Mexico City",
]
_FOREIGN_NAMES = sorted(FOREIGN_COUNTRIES + FOREIGN_CITIES, key=len, reverse=True)
_FOREIGN_ALTS = "|".join(re.escape(n) for n in _FOREIGN_NAMES)
# Case-sensitive in cells so glued names still split: "London, UKCambridge".
_FOREIGN_RE = re.compile(rf"(?<![a-z])(?:{_FOREIGN_ALTS})(?![a-z])")
# Links shout ("IT-FI-FLORENCE-VIA..."), so there case doesn't count.
_FOREIGN_LINK_RE = re.compile(rf"(?<![a-z])(?:{_FOREIGN_ALTS})(?![a-z])", re.I)
# Two-letter ISO country prefixes Workday uses at the start of /job/<loc>
# that never collide with US states or CA provinces.
_WORKDAY_FOREIGN_PREFIXES = {
    "GB", "UK", "FR", "IT", "ES", "JP", "KR", "SG", "MY", "TH", "VN",
    "PH", "AU", "NZ", "BR", "MX", "PL", "CH", "SE", "NO", "DK", "FI",
    "BE", "AT", "IE", "PT", "CZ", "HU", "RO", "BG", "GR", "TR", "ZA",
    "AE", "SA", "EG", "NG", "KE", "HK", "TW", "CN", "PRC", "IND", "DEU",
    "FRA", "GBR", "ITA", "ESP", "NLD", "CHE", "POL", "AUS", "SGP", "MYS",
    "JPN", "KOR", "BRA", "MEX", "HUN", "IRL", "BEL", "SWE", "NOR", "DNK",
}
# Workday puts the location right after /job/: ".../job/WI-Milwaukee/...".
_WORKDAY_PLACE_RE = re.compile(r"/job/([^/]+)/[^/]+")

# Foreign cities that appear right before a 2-letter ISO country/province
# code colliding with a US state or CA province ("Bangalore, IN",
# "Munich, DE", "Amsterdam, NL", "Lima, PE", "Milan, MI", "Cork, CO").
_AMBIGUOUS_FOREIGN_CITY_RE = re.compile(
    rf"(?:{_FOREIGN_ALTS})\s*$", re.I
)


def _us_or_canada(loc: str, province_codes: bool = True) -> str | None:
    codes_us, codes_ca = set(), set()
    # "Arlington, VA +2", "Boston, MA", "Plano, TXLondon, UK": a code right
    # after a comma, ending at string end / non-letter / start of a glued
    # Capitalized word -- never matching inside an all-caps token like
    # "MSG", "NSW", "IDF", or "FLORENCE".
    for m in re.finditer(r",\s*([A-Z]{2})(?:$|[^A-Za-z]|(?=[A-Z][a-z]))", loc):
        code = m.group(1)
        # Skip foreign city + colliding ISO/province code ("Bangalore, IN",
        # "Munich, DE", "Amsterdam, NL", "Lima, PE", "Milan, MI").
        prefix = loc[:m.start()]
        if _AMBIGUOUS_FOREIGN_CITY_RE.search(prefix):
            # Keep genuine US/CA cities whose name is also foreign only
            # when the code is NOT a foreign country/local collision:
            # "London, ON" / "Paris, TX" / "Dublin, OH" are safe;
            # "Bangalore, IN" / "Munich, DE" / "Amsterdam, NL" are not.
            city = _AMBIGUOUS_FOREIGN_CITY_RE.search(prefix).group(0).lower()
            if code in {"IN", "DE", "NL", "PE", "MI", "PA", "CT", "MO", "CO", "CA", "ME"} and city not in {"ontario", "paris", "dublin", "london", "melbourne"}:
                continue
            if code == "CO" and city == "cork":
                continue
        if code in CA_PROVINCES:
            if province_codes:
                codes_ca.add(code)
        elif code in US_STATES:
            codes_us.add(code)
    # Bare runs of capitals ("NYC", "SFLA", "USA +3") only count when they
    # split cleanly into known codes, so "UK" or "UAE" can't sneak in.
    # A lone two-letter state code with no comma ("OR", "IN") is too
    # ambiguous to trust; one glued to a neighbour ("MANYC") is not.
    # A foreign code glued on the front ("London, UKNYC") is skipped past.
    for run in _CAPS_RUN_RE.findall(loc):
        for i in range(len(run) - 1):
            parts = _split_caps(run[i:], US_ABBREVIATIONS | US_STATES) or []
            if (len(parts) > 1 and i == 0) or US_ABBREVIATIONS & set(parts):
                codes_us.update(parts)
                break
    if re.search(r"(?<![a-z])u\.s\.(a\.)?", loc, re.I):
        codes_us.add("US")

    if codes_ca or _CA_NAMES_RE.search(loc):
        return "Canada"
    if codes_us or _US_NAMES_RE.search(loc):
        return "USA"
    return None


def _region_from_link(link: str | None) -> str | None:
    """USA, Canada, or International from a Workday link's location segment."""
    m = _WORKDAY_PLACE_RE.search(urlparse(link or "").path)
    if not m:
        return None
    seg = m.group(1)
    tokens = [t for t in re.split(r"[-_]+", seg) if t]
    spaced = " ".join(tokens)
    upper_tokens = {t.upper() for t in tokens}
    # Full US/Canada names or explicit US/USA tokens win outright, so
    # US towns with foreign namesakes ("New-Berlin-Wisconsin-United-States",
    # "US---MD-Aberdeen", "USA---New-York---Malta", "Remote-Any-State")
    # are never mistaken for foreign postings.
    if _CA_NAMES_RE.search(spaced):
        return "Canada"
    if (_US_NAMES_RE.search(spaced)
            or {"US", "USA"} & upper_tokens
            or re.search(r"\bany\s+state\b", spaced, re.I)):
        return "USA"
    # Explicit foreign country/city or 3-letter/non-colliding country prefix
    # in the Workday location segment ("Singapore-CapitaSky",
    # "Malaysia-Petaling-Jaya", "IND-Bangalore", "GB-HA-FARNBOROUGH",
    # "HUN02-01-Budapest", "IT-FI-FLORENCE").
    first_alpha = re.sub(r"\d+$", "", tokens[0]).upper() if tokens else ""
    if first_alpha in _WORKDAY_FOREIGN_PREFIXES:
        return "International"
    # Check US state codes (e.g. "OH-Dublin-Cardinal-Place", "WI-Milwaukee")
    # before foreign city names, except when a foreign country/city is named
    # alongside a colliding code ("IN_Bangalore", "DE_Munich").
    if not _FOREIGN_LINK_RE.search(spaced):
        text = ", " + ", ".join(tokens)
        region = _us_or_canada(text, province_codes=False)
        if region:
            return region
        return None
    # Foreign name matched: still allow an explicit non-colliding US state
    # prefix like "OH-Dublin-Cardinal-Place" or "MD-Aberdeen".
    if tokens and tokens[0] in (US_STATES - {"IN", "DE"}) and len(tokens) >= 2:
        return "USA"
    return "International"


def region_of(label: str, location: str, link: str | None = None,
              role: str = "") -> str | None:
    """"USA", "Canada", "International", or None when nothing says.

    Location text is more trustworthy than the file name: speedyapply's
    USA lists do carry the odd Canadian posting, its INTL lists carry the
    odd US/Canadian one, and Simplify has no USA/INTL split at all. A
    multi-location cell naming any US (or Canadian) place counts as that
    country -- "Dubai ... NYC" is still somewhere you can work in the US.
    """
    loc = location or ""
    region = _us_or_canada(loc)
    if region:
        return region

    # Check the Workday apply link BEFORE dropping on a foreign cell:
    # speedyapply hides extra locations behind "+N" ("Yinchuan, China +1"
    # with a Raleigh, NC link), and blank-location rows in INTERN_INTL
    # often name their real country in the Workday path.
    link_region = _region_from_link(link)
    if link_region in ("USA", "Canada"):
        return link_region

    if _FOREIGN_RE.search(loc) or (loc.isupper() and _FOREIGN_LINK_RE.search(loc)):
        return "International"

    if link_region == "International":
        return "International"

    if _FOREIGN_ROLE_RE.search(role or ""):
        return "International"

    upper_label = (label or "").upper()
    if "USA" in upper_label:
        return "USA"
    # On explicit INTL lists, keep only generic "Remote"/"Worldwide" rows
    # when neither the cell nor the link named US/Canada -- blank-location
    # rows on INTERN_INTL are overwhelmingly outside North America.
    if "INTL" in upper_label:
        if _GENERIC_REMOTE_LOC_RE.match(loc):
            return None
        return "International"
    return None


REGION_TAGS = {
    "USA": "\U0001F1FA\U0001F1F8 USA",
    "Canada": "\U0001F1E8\U0001F1E6 Canada",
    "International": "\U0001F30D International",
}


def _region_tags(label: str, location: str, link: str | None = None,
                 role: str = "") -> list[str]:
    tags = []
    if _REMOTE_RE.search(location or ""):
        tags.append("\U0001F3E0 Remote")
    region = region_of(label, location, link, role)
    if region:
        tags.append(REGION_TAGS[region])
    return tags


def classify(repo: str, label: str, row: dict) -> list[str]:
    """Tags for one posting, in reading order: tier / domain / eligibility / source / region."""
    cells = row.get("cells") or []
    role = cells[1] if len(cells) > 1 else ""
    location = cells[2] if len(cells) > 2 else ""

    tags = []

    tier_info = company_tier_for_row(row)
    if tier_info.tier is not None:
        tags.append(f"{tier_info.emoji} {tier_info.label}")

    hw_tag = ROLE_DOMAINS[1][0]
    domains = []
    for tag, pattern in _DOMAIN_RES:
        if not pattern.search(role):
            continue
        # "SOC Cybersecurity Intern" is a Security Operations Center role,
        # not System-on-Chip hardware.
        if tag == hw_tag and _CYBER_RE.search(role) and not _HARDWARE_NON_SOC_RE.search(role):
            continue
        domains.append(tag)
    # The AI repo is an AI list by construction, so trust it when the role
    # title alone doesn't say so ("Research Intern - Redmond").
    ai_tag = ROLE_DOMAINS[0][0]
    if "AI-College-Jobs" in repo and ai_tag not in domains:
        domains.insert(0, ai_tag)
    tags.extend(domains)

    if _PHD_RE.search(role):
        tags.append("\U0001F393 PhD")

    age = row_age_days(row)
    if age is not None and age > FRESH_DAYS:
        tags.append(f"\U0001F570\ufe0f Posted {age}d ago")

    if "NEW_GRAD" in (label or "").upper():
        # Kept only because it read as a co-op; flagged because it was
        # filed on a new-grad list and may really be full-time.
        tags.append("⚠️ Filed new-grad")

    if repo == ATS_REPO_ID:
        tags.append("\u26a1 Direct")

    tags.extend(_region_tags(label, location, row.get("link"), role))
    return tags


# Used for ledger-migration detection and nothing else.
REPOS = sorted({repo for repo, _, _ in SOURCES})


STATE_DIR = Path("state")
LOG_FILE = STATE_DIR / "new_jobs_log.jsonl"
LEDGER_FILE = STATE_DIR / "notified.json"
ATS_SNAPSHOTS_FILE = STATE_DIR / "ats_snapshots.json"
ENABLE_DIRECT_ATS = os.environ.get("ENABLE_DIRECT_ATS", "1") != "0"
# "full" polls all ATS boards + all GitHub repos; "fast" polls only the
# priority='fast' dream-company ATS boards so weekday 5-min ticks stay snappy.
WATCH_LANE = os.environ.get("WATCH_LANE", "full").strip().lower()
if WATCH_LANE not in ("full", "fast"):
    WATCH_LANE = "full"
# Postings a run found but couldn't deliver, keyed like the ledger. They
# are retried whatever their age -- without this, a two-day Discord
# outage would age them past MAX_AGE_DAYS and drop them for good.
UNDELIVERED_FILE = STATE_DIR / "undelivered.json"
# Consecutive failed fetches per source. A renamed or archived repo would
# otherwise fail quietly on every run while the job stays green.
FETCH_FAILURES_FILE = STATE_DIR / "fetch_failures.json"
FETCH_ALERT_AFTER = int(os.environ.get("FETCH_ALERT_AFTER", "6"))   # ~3h at 30 min
GITHUB_API = "https://api.github.com"
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")  # auto-provided inside GitHub Actions

# If a single run turns up more than this many "new" postings, that's
# almost certainly a repo-side format/link change rather than a genuine
# hiring surge -- send a heads-up embed before the individual cards.
FLOOD_THRESHOLD = int(os.environ.get("FLOOD_THRESHOLD", "50"))

AGE_CELL_RE = re.compile(r"^\d+\s*(d|day|days|h|hr|hrs|hour|hours|mo|month|months|w|wk|week|weeks)$", re.I)

# Being new to a LIST is not the same as being newly posted: these repos
# backfill heavily. Only postings strictly less than MAX_AGE_DAYS old
# (default: < 2 days, i.e. 0d / 1d / today / yesterday) are sent to
# Discord. Skipped rows are never recorded in the ledger and the snapshot
# moves past them.
FRESH_DAYS = int(os.environ.get("FRESH_DAYS", "2"))
MAX_AGE_DAYS = int(os.environ.get("MAX_AGE_DAYS", "2"))

# "3d", "10h", "2mo" (Simplify, speedyapply) ...
_AGE_RELATIVE = re.compile(r"^(\d+)\s*([a-z]+)$", re.I)
_AGE_HOUR_UNITS = {"h", "hr", "hrs", "hour", "hours"}
_AGE_UNIT_DAYS = {
    "d": 1, "day": 1, "days": 1,
    "w": 7, "wk": 7, "week": 7, "weeks": 7,
    "mo": 30, "month": 30, "months": 30,
}
# ... and "Jul 24" (vanshb03, whose column is literally "Date Posted").
_AGE_DATE = re.compile(r"^([a-z]{3,9})\.?\s+(\d{1,2})$", re.I)
_AGE_MONTHS = {m: i for i, m in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}


def row_age_days(row: dict, today: date | None = None) -> int | None:
    """How long ago the posting went up, per the list's own last column.

    Returns None when that cell says neither of the two shapes above.
    Callers must read None as "can't tell" and keep the row -- a source
    that drops or reformats the column has to keep alerting rather than
    fall silent, since silence here is indistinguishable from "no jobs".

    Deliberately does NOT widen AGE_CELL_RE, which decides what trailing
    cell to strip from a link-less row's identity: extending that would
    change ledger keys and re-announce postings already sent.
    """
    cells = row.get("cells") or []
    value = cells[-1].strip() if cells else ""

    m = _AGE_RELATIVE.match(value)
    if m:
        unit = m.group(2).lower()
        if unit in _AGE_HOUR_UNITS:
            return int(m.group(1)) // 24
        per_unit = _AGE_UNIT_DAYS.get(unit)
        return int(m.group(1)) * per_unit if per_unit is not None else None

    m = _AGE_DATE.match(value)
    if m:
        month = _AGE_MONTHS.get(m.group(1)[:3].lower())
        if not month:
            return None
        today = today or datetime.now(timezone.utc).date()
        # The cell carries no year. A date ahead of today belongs to last
        # year -- "Dec 15" read in January is three weeks ago, not eleven
        # months out. One day of slack absorbs timezone skew between the
        # list's clock and ours.
        # Next year first, for the same skew across New Year: "Jan 1" read
        # late on Dec 31 is tomorrow, not 364 days ago.
        for year in (today.year + 1, today.year, today.year - 1):
            try:
                posted = date(year, month, int(m.group(2)))
            except ValueError:
                continue                     # Feb 29 outside a leap year
            if (posted - today).days <= 1:
                return max(0, (today - posted).days)   # tomorrow == today
    return None


def is_fresh(row: dict) -> bool:
    """True when the posting is strictly less than MAX_AGE_DAYS old (or age unknown)."""
    age = row_age_days(row)
    return age is None or age < MAX_AGE_DAYS


HEADER_WORDS = {
    "company", "role", "position", "title", "location", "date", "link",
    "application", "apply", "notes", "age", "posted", "sponsorship",
}


# ---------------------------------------------------------------------------
# 2. Fetch README content for a repo (works regardless of default branch)
# ---------------------------------------------------------------------------
def source_id(repo: str, path: str) -> str:
    """Unique label for a (repo, file) pair.

    Includes the repo owner so identically named repos (e.g.
    SimplifyJobs/Summer2027-Internships and vanshb03/Summer2027-Internships)
    never collide in fetch_failures tracking, flood summaries, or footers.
    """
    stem = path.rsplit(".", 1)[0]
    return repo if stem.upper() == "README" else f"{repo}/{stem}"


_RENAME_WARNED = set()


def _warn_if_renamed(resp, owner_repo: str, headers: dict) -> None:
    """Flag a source whose repo has been renamed out from under it.

    GitHub answers 301 for a renamed repo and requests follows it, so the
    call returns 200 carrying a DIFFERENT list's contents. Nothing
    downstream can notice: the rows simply look new, and the flood valve
    can only report that something changed, not what. This is how
    SimplifyJobs/Summer2026-Internships -> Summer2027-Internships went
    unseen until 76 postings arrived at once on 2026-07-29.

    Diagnostic only -- the fetch still returns the redirected content,
    because dropping it would be worse than labelling it imprecisely.
    Fixing it properly means editing SOURCES and renaming the state file,
    which can't be guessed safely: rename the wrong one and you either
    re-announce a whole list or silently stop watching it.
    """
    if not resp.history or owner_repo in _RENAME_WARNED:
        return
    _RENAME_WARNED.add(owner_repo)
    # The redirect lands on an ID-based URL (/repositories/12345), which
    # doesn't name the new repo -- so ask that URL what it's called now.
    # Only ever one extra request, and only on the rename path.
    actual = ""
    try:
        base = resp.url.split("/contents/", 1)[0]
        actual = requests.get(base, headers=headers, timeout=30).json().get("full_name", "")
    except Exception:
        pass
    print(f"::warning::{owner_repo} redirected to {actual or 'another repo'}. If it was "
          f"renamed, update SOURCES and rename its state file -- until then this source's "
          f"rows come from a different list than its label says.")


def fetch_file(owner_repo: str, path: str) -> str:
    """Fetch one file from a repo, trying the API first then the raw CDN."""
    headers = {"Accept": "application/vnd.github.raw+json"}
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    try:
        resp = requests.get(
            f"{GITHUB_API}/repos/{owner_repo}/contents/{path}", headers=headers, timeout=30
        )
        resp.raise_for_status()
        _warn_if_renamed(resp, owner_repo, headers)
        text = resp.text
        if text.lstrip().startswith(("#", "<", "!", "[", "|")):
            return text
        data = resp.json()
        return base64.b64decode(data["content"]).decode("utf-8", errors="replace")
    except Exception:
        # Unauthenticated API calls get rate limited fast; the CDN doesn't.
        # No rename check needed on this route: raw.githubusercontent does
        # NOT redirect a renamed repo, it 404s -- so a rename surfaces here
        # as an ordinary fetch failure, which the caller already reports.
        for branch in ("main", "master"):
            r = requests.get(
                f"https://raw.githubusercontent.com/{owner_repo}/{branch}/{path}", timeout=30
            )
            if r.status_code == 200:
                return r.text
        raise


# ---------------------------------------------------------------------------
# 3. Extract job rows from either HTML tables or markdown pipe tables
# ---------------------------------------------------------------------------
# Query params that are pure tracking noise and must NOT affect a job's
# identity. Everything else is preserved, because on these job boards the
# query string frequently *is* the identity -- e.g. greenhouse's
# ?gh_jid=123 and ?token=456 point at completely different postings that
# share one path. Stripping the whole query string merges unrelated jobs
# together and they silently never get announced.
TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "ref", "source", "src", "gh_src", "referrer", "ats",
}

# Redirect shorteners used by tracker repos (e.g. vanshb03 wraps every
# apply link in go.vansh.nyc/<base62>?s=y). Their paths are case-sensitive
# base62 tokens, and resolving them to the real ATS URL on new candidates
# lets cross-repo dedup match SimplifyJobs/speedyapply cleanly.
SHORTLINK_HOSTS = {"go.vansh.nyc"}
RESOLVE_SHORTLINKS = os.environ.get("RESOLVE_SHORTLINKS", "1") != "0"


# Two lists routinely carry the SAME posting under different URL shapes.
# Left alone each shape is its own identity, so the job is announced once
# per shape. Observed between speedyapply and SimplifyJobs (the log had
# 243 postings delivered under more than one key before these rules):
#
#   Workday   /en-US/<site>/job/<place>/<slug>_R123-1  vs
#             /<other-site>/job/<other-place>/<slug>_R123, and the same
#             posting again on wd1.myworkdaysite.com/recruiting/<tenant>/
#   iCIMS     /jobs/<id>/<title-slug>/job  vs  /jobs/<id>/job?mobile=true
#   Apple     /details/<id>/<title-slug>  vs  /details/<id>-<team>
#   Greenhouse /<co>/jobs/<id>, ?gh_jid=<id>, embed/job_app?token=<id>,
#             and company pages carrying ?gh_jid=<id>
#   Ashby     /<co>/<uuid>  vs  /<co>/<uuid>/application?embed=true
#   Lever     /<co>/<uuid>  vs  /<co>/<uuid>/apply
#   SmartRecruiters /<co>/<id>  vs  /<co>/<id>-<title-slug>?oga=true
#   ByteDance jobs.bytedance.com/en/position/<id>/detail  vs
#             joinbytedance.com/search/<id>
#   Microsoft /careers/job/<id>  vs  /careers?pid=<id>&query=...
#
# Each rule discards only a display detail -- the locale, site name,
# location or title slug a page renders with -- and never the
# requisition id. Deliberately per-host rather than a general "same host
# plus same number is the same job": on most boards the trailing path
# segment IS the posting, so a generic rule would merge distinct jobs
# and silently stop announcing them.
_LOCALE_SEG = re.compile(r"^/[a-z]{2}-[a-z]{2}(?=/)")
_ICIMS_JOB = re.compile(r"^/jobs/(\d+)(?:/|$)")
_APPLE_JOB = re.compile(r"^(?:/[a-z]{2}-[a-z]{2})?/details/(\d+)")
# The requisition id ends a Workday slug: "..._R244387-1", "..._JR100404",
# "..._202607-119043-1". A trailing "-1"/"-2" numbers re-posts of one
# requisition (one per site or location), so it goes; the "-119043" in
# Roche's ids is part of the id and is long enough to stay.
_WORKDAY_REQ = re.compile(r"[a-z]*-?\d[a-z\d-]*")


def _workday_req(slug: str) -> str | None:
    head, sep, req = slug.rpartition("_")
    if not sep or not _WORKDAY_REQ.fullmatch(req):
        return None
    base = re.sub(r"-\d{1,2}$", "", req)
    return base if re.search(r"\d{3,}", base) else req
_WORKDAY_SITE = re.compile(r"^/recruiting/([^/]+)/")
_GREENHOUSE_PATH = re.compile(r"^/[^/]+/jobs/(\d+)$")
_UUID_JOB = re.compile(r"^(/[^/]+/[0-9a-f-]{36})(?:/(?:application|apply))?$")
_SMARTRECRUITERS_JOB = re.compile(r"^(/[^/]+/\d+)(?:-[^/]*)?$")
_BYTEDANCE_JOB = re.compile(r"^(?:/[a-z]{2})?/(?:position|search)/(\d+)(?:/detail)?$")
_MICROSOFT_JOB = re.compile(r"^/careers/job/(\d+)$")
_AMAZON_JOB = re.compile(r"^(?:/[a-z]{2}(?:-[a-z]{2})?)?/jobs/(\d+)(?:/|$)")
_GOOGLE_JOB = re.compile(r"^/about/careers/applications/jobs/results/(\d+)(?:-[^/]*)?(?:/|$)")
_ORACLE_JOB = re.compile(r"^/hcmui/candidateexperience/[^/]+/sites/[^/]+/job/(\d+)(?:/|$)")
_EIGHTFOLD_JOB = re.compile(r"^/careers/job/(\d+)(?:/|$)")
_EIGHTFOLD_CUSTOM_HOSTS = {
    "explore.jobs.netflix.net",
    "careers.qualcomm.com",
    "jobs.ericsson.com",
}
_AVATURE_JOB = re.compile(r"^/careers/jobdetail/(?:[^/]+/)?(\d+)(?:/|$)")
_RADANCY_JOB = re.compile(r"^(?:/[a-z]{2})?/job/[^/]+/[^/]+/\d+/(\d+)(?:/|$)")
_RADANCY_HOSTS = {"jobs.intuit.com", "careers.arm.com"}
_ATTRAX_JOB = re.compile(r"^(?:/[a-z]{2})?/jobs/(\d+)(?:/|$)")
_ATTRAX_HOSTS = {"jobs.sap.com", "jobs.adp.com"}
_SFRMK_JOB = re.compile(r"^/job/[^/]+/(\d+)(?:/|$)")
_SFRMK_HOSTS = {"seagatecareers.com", "careers.te.com"}
_META_JOB = re.compile(r"^/(?:jobs|profile/job_details)/(\d+)(?:/|$)")
_SHOPIFY_JOB = re.compile(r"^/careers/[^/]+_([0-9a-f-]{36})(?:/|$)")
_TESLA_JOB = re.compile(r"^/careers/search/job/(?:[^/]+-)?(\d+)(?:/|$)")


_ICIMS_PREFIX_RE = re.compile(
    r"^(?:(?:us|global|americas|campus-us|campus|student|intern|early|external|en|uk|ca)[-_]?)?"
    r"(?:careers?(?:us|coopinternen)?|jobs)[-_]"
)
_CUSTOM_CAREERS_HOST_RE = re.compile(
    r"^(?:careers|career|jobs|apply)\.(?:[a-z0-9-]+\.)*([a-z0-9-]+)\.(?:com|org|net|edu|io|co|ca|energy)$"
)
# Custom company domains known to serve an iCIMS/JibeApply career site at
# /jobs/<id> even when a job list omits ?icims=1 (e.g. vanshb03 linking
# careers.viasat.com/jobs/10907?lang=en-us while speedyapply links
# careers-viasat.icims.com/jobs/10907/job).
_ICIMS_CUSTOM_HOSTS = {
    "careers.amd.com",
    "careers.garmin.com",
    "careers.ice.com",
    "careers.jhuapl.edu",
    "careers.keysight.com",
    "careers.kpmg.ca",
    "careers.na.panasonic.com",
    "careers.se.com",
    "careers.sig.com",
    "careers.viasat.com",
    "jobs.ajg.com",
    "jobs.aon.com",
    "jobs.constellationenergy.com",
    "jobs.keysight.com",
}


def _icims_tenant(host: str) -> str | None:
    """Fold careers-garmin.icims.com, careers.garmin.com (?icims=1), and
    peraton.jibeapply.com (?icims=1) onto one tenant name."""
    if host.endswith(".icims.com"):
        sub = host[: -len(".icims.com")]
        return _ICIMS_PREFIX_RE.sub("", sub) or sub
    if host.endswith(".jibeapply.com"):
        return host[: -len(".jibeapply.com")]
    m = _CUSTOM_CAREERS_HOST_RE.match(host)
    return m.group(1) if m else None


def _canonical_job_path(host: str, path: str, query: dict,
                        raw_path: str | None = None) -> tuple[str, str, dict]:
    """Collapse a provider's interchangeable URL forms onto one identity.

    Takes an already-lowercased host and path plus the parsed query, and
    returns (host, path, query). The query is dropped only where the id
    left in the path is the entire identity, so no rule here can merge
    two postings that a query param would have told apart.
    """
    one = {k: (v[0] if isinstance(v, list) else v) for k, v in query.items()}

    # Shortlinks like go.vansh.nyc/1Ro?s=y use case-sensitive base62 codes
    # and pure tracking query params (?s=y).
    if host in SHORTLINK_HOSTS:
        kept_path = (raw_path if raw_path is not None else path).rstrip("/")
        return host, kept_path, {}

    # Greenhouse ids are global, so every Greenhouse form -- including a
    # company's own careers page -- folds onto one key.
    gh = one.get("gh_jid")
    if not gh and host.endswith("greenhouse.io"):
        m = _GREENHOUSE_PATH.match(path)
        gh = m.group(1) if m else (one.get("token") if path == "/embed/job_app" else None)
    if gh and gh.isdigit():
        return "greenhouse.io", f"/jobs/{gh}", {}

    if host.endswith(".myworkdayjobs.com") or host.endswith(".myworkdaysite.com"):
        path = _LOCALE_SEG.sub("", path)
        tenant = host.split(".", 1)[0]
        site = _WORKDAY_SITE.match(path)
        if site:                        # wd1.myworkdaysite.com/recruiting/<tenant>/...
            tenant = site.group(1)
        req = _workday_req(path.rsplit("/", 1)[-1])
        if req and tenant and not tenant.startswith("wd"):
            return f"{tenant}.myworkdayjobs.com", f"/req/{req}", {}
        return host, path, query
    is_custom_icims = (
        host in _ICIMS_CUSTOM_HOSTS
        or (
            bool(_CUSTOM_CAREERS_HOST_RE.match(host))
            and any(k in one for k in ("iis", "iisn", "jr_id"))
        )
    )
    if (
        host.endswith(".icims.com")
        or one.get("icims") == "1"
        or host.endswith(".jibeapply.com")
        or is_custom_icims
    ):
        m = _ICIMS_JOB.match(path)
        if m:
            tenant = _icims_tenant(host)
            canon_host = f"{tenant}.icims.com" if tenant else host
            return canon_host, f"/jobs/{m.group(1)}", {}
        return host, path, query
    if host == "jobs.apple.com":
        m = _APPLE_JOB.match(path)
        return (host, f"/details/{m.group(1)}", {}) if m else (host, path, query)
    if host == "jobs.ashbyhq.com" or host.endswith("lever.co"):
        m = _UUID_JOB.match(path)
        return (host, m.group(1), {}) if m else (host, path, query)
    if host == "jobs.smartrecruiters.com":
        m = _SMARTRECRUITERS_JOB.match(path)
        return (host, m.group(1), {}) if m else (host, path, query)
    if host in ("jobs.bytedance.com", "joinbytedance.com"):
        m = _BYTEDANCE_JOB.match(path)
        return ("bytedance.com", f"/position/{m.group(1)}", {}) if m else (host, path, query)
    if host == "apply.careers.microsoft.com":
        m = _MICROSOFT_JOB.match(path)
        pid = m.group(1) if m else (one.get("pid") if path == "/careers" else None)
        if pid:
            return host, f"/careers/job/{pid}", {}
    if host == "amazon.jobs":
        m = _AMAZON_JOB.match(path)
        if m:
            return host, f"/jobs/{m.group(1)}", {}
    if host == "google.com":
        m = _GOOGLE_JOB.match(path)
        if m:
            return host, f"/about/careers/applications/jobs/results/{m.group(1)}", {}
    if host.endswith(".oraclecloud.com"):
        m = _ORACLE_JOB.match(path)
        if m:
            return host, f"/job/{m.group(1)}", {}
    if host.endswith(".eightfold.ai") or host in _EIGHTFOLD_CUSTOM_HOSTS:
        m = _EIGHTFOLD_JOB.match(path)
        pid = m.group(1) if m else (one.get("pid") if path == "/careers" else None)
        if pid and pid.isdigit():
            return host, f"/careers/job/{pid}", {}
    if host.endswith(".avature.net") or host.startswith("avature."):
        m = _AVATURE_JOB.match(path)
        if m:
            return host, f"/careers/jobdetail/{m.group(1)}", {}
    if host in _RADANCY_HOSTS:
        m = _RADANCY_JOB.match(path)
        if m:
            return host, f"/job/{m.group(1)}", {}
    if host in _ATTRAX_HOSTS:
        m = _ATTRAX_JOB.match(path)
        if m:
            return host, f"/jobs/{m.group(1)}", {}
    if host in _SFRMK_HOSTS:
        m = _SFRMK_JOB.match(path)
        if m:
            return host, f"/job/{m.group(1)}", {}
    if host == "metacareers.com":
        m = _META_JOB.match(path)
        if m:
            return host, f"/jobs/{m.group(1)}", {}
    if host == "shopify.com":
        m = _SHOPIFY_JOB.match(path)
        if m:
            return host, f"/careers/{m.group(1)}", {}
    if host == "tesla.com":
        m = _TESLA_JOB.match(path)
        if m:
            return host, f"/careers/search/job/{m.group(1)}", {}
    return host, path, query


def normalize_url(url: str) -> str:
    """Reduce a URL to a stable identity.

    Drops the fragment and tracking parameters (these repos append tags
    like ?utm_source=github-vansh-ouckah, and a maintainer rewriting
    those repo-wide would otherwise make every job look brand new), while
    keeping any parameter that actually identifies the posting, then
    folds the known interchangeable provider forms together.
    """
    parsed = urlparse(url.strip())
    kept = {
        k: v[0] for k, v in parse_qs(parsed.query, keep_blank_values=False).items()
        if k.lower() not in TRACKING_PARAMS
    }
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    raw_path = parsed.path.rstrip("/")
    host, path, kept = _canonical_job_path(host, raw_path.lower(), kept, raw_path=raw_path)
    query = urlencode(sorted(kept.items())) if kept else ""
    return f"{host}{path}" + (f"?{query}" if query else "")


def resolve_shortlink(url: str) -> str:
    """Resolve a known redirect shortlink (e.g. go.vansh.nyc) to its target URL.

    Returns the original URL unchanged on any non-shortlink host, network
    error, or unexpected response so a shortener hiccup never drops a posting.
    """
    if not RESOLVE_SHORTLINKS or not url:
        return url
    current = url.strip()
    for _ in range(3):
        parsed = urlparse(current)
        host = parsed.netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        if host not in SHORTLINK_HOSTS:
            return current
        loc = None
        try:
            resp = requests.head(current, allow_redirects=False, timeout=8)
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location")
            elif resp.status_code in (403, 405):
                resp = requests.get(current, allow_redirects=False, stream=True, timeout=8)
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("Location")
                resp.close()
        except Exception:
            return current
        if not loc:
            return current
        target = loc.strip()
        tp = urlparse(target)
        if tp.scheme not in ("http", "https") or not tp.netloc:
            return current
        current = target
    return current


def _row_identity(cells: list[str], link: str | None) -> str:
    if link:
        return normalize_url(link)
    trimmed = cells[:-1] if cells and AGE_CELL_RE.match(cells[-1].strip()) else cells
    return "|".join(c.strip().lower() for c in trimmed)


def _link_specificity(url: str) -> int:
    """Length of the identifying part of a URL -- its path plus any query
    parameter that actually names the posting.

    Bare homepage links (e.g. "https://www.google.com") score 0; real
    application links score high. Measured off normalize_url so tracking
    params don't count -- otherwise a homepage padded with ?utm_campaign=...
    would out-score a genuine job link.
    """
    ident = normalize_url(url)
    host = ident.split("/", 1)[0].split("?", 1)[0]
    return len(ident) - len(host)


def _best_link(links: list[str]) -> str | None:
    # Prefer the real application/ATS link over a referral/profile link.
    candidates = [l for l in links if "simplify.jobs" not in l and "airtable.com" not in l] or links
    if not candidates:
        return None
    specific = [l for l in candidates if _link_specificity(l) > 0]
    pool = specific if specific else candidates
    # Most specific wins. Ties go to the shortest URL, so the pick (and
    # therefore the row's identity in the ledger) stays stable run to run.
    return max(pool, key=lambda u: (_link_specificity(u), -len(u)))


def _td_text(td) -> str:
    """Extract cell text without gluing <br>-separated locations together.

    Leaves inline tags (<strong>, <a>, <span>) untouched so company and
    role names never pick up stray commas, while turning <br> into ", "
    and <summary>4 locations</summary>... into "4 locations: ...".
    """
    for br in td.find_all("br"):
        br.replace_with(", ")
    for summary in td.find_all("summary"):
        summary.insert_after(": ")
    text = td.get_text()
    text = re.sub(r"\s*,\s*(?:,\s*)+", ", ", text)
    text = re.sub(r":\s*,\s*", ": ", text)
    return re.sub(r"\s+", " ", text).strip(" ,")


def extract_rows_html(soup: BeautifulSoup) -> list[dict]:
    rows = []
    for tr in soup.find_all("tr"):
        tds = tr.find_all("td")
        if not tds:
            continue  # header row (th only)
        # Prefer links outside the company cell (td[0]), matching markdown:
        # company links point to company homepages/profiles, not the posting.
        other_links = [
            a.get("href") for td in tds[1:]
            for a in td.find_all("a", href=True) if a.get("href")
        ]
        comp_links = [
            a.get("href") for a in tds[0].find_all("a", href=True) if a.get("href")
        ]
        cells = [_td_text(td) for td in tds]
        link = _best_link(other_links or comp_links)
        rows.append({"cells": cells, "link": link, "key": _row_identity(cells, link)})
    return rows


def extract_rows_markdown(text: str) -> list[dict]:
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("|") or line.count("|") < 3:
            continue
        if re.fullmatch(r"[|\-\s:]+", line):
            continue  # separator row, e.g. |---|---|
        raw_cells = [c.strip() for c in line.strip("|").split("|")]
        cells = []
        for c in raw_cells:
            cleaned = re.sub(r"</?br\s*/?>", ", ", c, flags=re.I)
            cleaned = re.sub(r"</summary>", ": ", cleaned, flags=re.I)
            cleaned = re.sub(r"<[^>]+>", "", cleaned)
            cleaned = html.unescape(cleaned)
            # Strip markdown bold/italic wrappers ("**4 locations**Tampa" -> "4 locations: Tampa")
            cleaned = re.sub(r"\*\*([^*]+)\*\*(?=[A-Za-z])", r"\1: ", cleaned)
            cleaned = re.sub(r"\*\*([^*]+)\*\*", r"\1", cleaned)
            cleaned = re.sub(r"\s*,\s*(?:,\s*)+", ", ", cleaned)
            cleaned = re.sub(r":\s*,\s*", ": ", cleaned).strip(" ,")
            cells.append(re.sub(r"\s+", " ", cleaned).strip())
        lowered = [c.lower() for c in cells]
        if sum(1 for c in lowered if c in HEADER_WORDS) >= 2:
            continue  # header row
        def links_in(cells_: list[str]) -> list[str]:
            found = []
            for c in cells_:
                found.extend(re.findall(r'href=[\'"](https?://[^\'" ]+)[\'"]', c))
                found.extend(re.findall(r"\((https?://[^\s)]+)\)", c))
            return found
        # The company cell links to the company's homepage. Left in the
        # pool it can out-score the apply link (ALTEN Mexico's rows keyed on
        # a sites.google.com page), and a homepage with 4+ digits in it
        # would give every role at that company ONE key.
        link = _best_link(links_in(raw_cells[1:]) or links_in(raw_cells[:1]))
        rows.append({"cells": cells, "link": link, "key": _row_identity(cells, link)})
    return rows


def _disambiguate_keys(rows: list[dict]) -> list[dict]:
    # If two rows land on the exact same key within one snapshot (this
    # happens for the rare row with no link and identical placeholder
    # text, e.g. a repo's "same company as above" convention), give the
    # 2nd+ occurrence a distinct suffix so they aren't treated as one.
    seen: dict[str, int] = {}
    for row in rows:
        seen[row["key"]] = seen.get(row["key"], 0) + 1
        if seen[row["key"]] > 1:
            row["key"] = f'{row["key"]}#{seen[row["key"]]}'
    return rows


# Simplify and vanshb03 write the company cell as "↳" when a row belongs
# to the same company as the row above it. Left alone, that posting shows
# up as a card titled "↳ — Software Engineer Intern" and can't be matched
# against the company tiers.
CONTINUATION_MARKERS = {"↳", "⤷", "→"}   # ↳ ⤷ →


def _fill_continuation_companies(rows: list[dict]) -> list[dict]:
    """Replace "↳" company cells with the company they point back to.

    Runs AFTER the identity key is computed, deliberately: the key is
    derived from the original cells, so filling these in cannot shift a
    ledger key and cannot cause a re-notification.

    Only the explicit markers are treated as continuations. A blank
    company cell is left blank -- a wrong company name is worse than a
    missing one.
    """
    last_company = None
    for row in rows:
        cells = row.get("cells")
        if not cells:
            continue
        company = cells[0].strip()
        if company in CONTINUATION_MARKERS:
            if last_company:
                cells[0] = last_company
        elif company:
            last_company = company
    return rows


def extract_rows(text: str) -> list[dict]:
    soup = BeautifulSoup(text, "html.parser")
    html_rows = extract_rows_html(soup)
    # Whichever format carries the listing. Not "HTML if any": one stray
    # <tr> (a legend or contributors table) in a markdown README would
    # otherwise silently empty that whole source.
    md_rows = extract_rows_markdown(text) if "|" in text else []
    rows = html_rows if len(html_rows) >= len(md_rows) else md_rows
    rows = _disambiguate_keys(rows)

    # The signature as the row was PARSED, with "↳" still in the company
    # cell. No longer the identity -- kept only so ledger entries written
    # before the fill-then-key switch can be recognised and carried
    # forward instead of re-announced. See legacy_ledger_key.
    for row in rows:
        row["sig_legacy"] = role_signature(row)

    # Resolve "↳" FIRST, then pin the signature, so a row keeps one
    # identity whether upstream spells the company out or abbreviates it
    # as a continuation. Upstream flips that cell freely: Simplify writes
    # "↳" only while a row sits directly under its company, so any
    # re-sort rewrites it -- and keying off the raw cell turned every
    # re-sort into a false "new posting" alert.
    rows = _fill_continuation_companies(rows)
    for row in rows:
        row["sig"] = role_signature(row)

    return rows


def find_new_rows(repo: str, old_text: str, new_text: str, mode: str = "all",
                  label: str = "") -> list[dict]:
    """Rows present now that weren't in the previous snapshot.

    Compares using ledger_key -- the SAME identity the ledger uses. If
    this compared on the raw URL instead, a new role appearing behind an
    evergreen careers page would never become a candidate and would be
    silently missed, regardless of what the ledger thinks.

    The filter is applied to BOTH sides, so a row that the filter
    excludes can never register as an addition or a removal.
    """
    old_keys = {ledger_key(repo, r) for r in extract_rows(old_text) if keep_row(r, mode, label)}
    return [
        r for r in extract_rows(new_text)
        if keep_row(r, mode, label) and ledger_key(repo, r) not in old_keys
    ]


# ---------------------------------------------------------------------------
# 3b. Permanent "already notified" ledger
# ---------------------------------------------------------------------------
# The per-repo snapshot answers "what changed since last run?", but it can
# be lost or fail to commit. The ledger is the durable record of what has
# actually been PUSHED to the phone, so a failed state commit, a reset
# snapshot, or a job being removed and re-added can't cause a repeat.
class LedgerError(RuntimeError):
    """The ledger exists but can't be trusted."""


def load_ledger() -> dict:
    if not LEDGER_FILE.exists():
        return {}
    try:
        data = json.loads(LEDGER_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        raise LedgerError(f"could not read ledger: {e}") from e
    if not isinstance(data, dict):
        raise LedgerError(f"ledger is a {type(data).__name__}, expected an object")
    return data


def _atomic_write(path: Path, text: str) -> None:
    """Write via a temp file and rename, so a run killed mid-write leaves
    the old file intact instead of a truncated one. A half-written ledger
    is exactly what forces the re-seed path in main()."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def save_ledger(ledger: dict):
    if DRY_RUN:
        return
    _atomic_write(LEDGER_FILE, json.dumps(ledger, indent=0, sort_keys=True))


def write_snapshot(state_file: Path, text: str):
    if DRY_RUN:
        return
    _atomic_write(state_file, text)


def _load_json_dict(path: Path) -> dict:
    """A small state file, or {} if it's missing or unreadable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_json_dict(path: Path, data: dict) -> None:
    if DRY_RUN:
        return
    if data:
        _atomic_write(path, json.dumps(data, indent=0, sort_keys=True))
    else:
        path.unlink(missing_ok=True)


# A URL containing a long numeric run is a specific job requisition
# (greenhouse job IDs, Workday JR numbers, ?gh_jid=, ?token=). Those are
# unambiguous: the URL alone identifies the posting.
#
# A URL WITHOUT one is usually an evergreen careers page a company reuses
# season after season (e.g. tower-research.com/open-positions). Keying
# those on the URL alone means the page is announced once and a genuinely
# new role behind it never surfaces. Since a missed posting costs more
# than a duplicate, those fold company+role into the key.
JOB_ID_RE = re.compile(r"\d{4,}")
# Standard UUIDs (Ashby, Lever, PinpointHQ, Dover, Workable, etc.) always
# name a single posting even when their hex digits contain no 4-digit run.
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
# Keys _canonical_job_path has already reduced to a single posting id
# (short Workday ids like "..._REQ636", or go.vansh.nyc shortlinks).
_CANONICAL_REQ_RE = re.compile(
    r"^(?:[^/]+\.myworkdayjobs\.com/req/|go\.vansh\.nyc/[^/?#]+$)"
)


def _is_requisition(key: str) -> bool:
    """True when a normalized URL names one posting on its own."""
    return bool(
        JOB_ID_RE.search(key)
        or UUID_RE.search(key)
        or _CANONICAL_REQ_RE.match(key)
    )

# Dropped from the role signature: wording that varies between repos
# without changing which job is meant.
SIG_STOPWORDS = {
    "us", "usa", "united", "states", "the", "a", "an", "of", "and", "at",
    "in", "for", "to", "onsite", "on", "site", "remote", "hybrid",
    "opportunity", "opportunities", "role", "roles", "program",
}


def _stem(token: str) -> str:
    # Crude but adequate: collapses engineer/engineering, researcher/research.
    for suffix in ("ing", "ers", "er", "s"):
        if len(token) > 5 and token.endswith(suffix):
            return token[: -len(suffix)]
    return token


def role_signature(row: dict) -> str:
    """Normalized company+role, tolerant of cosmetic wording differences.

    Deliberately KEEPS years and season words -- "... Summer 2026" and
    "... Summer 2027" must stay distinct, since telling those apart is
    the entire point of this fallback.
    """
    cells = row.get("cells") or []
    company = cells[0] if cells else ""
    role = cells[1] if len(cells) > 1 else ""
    text = re.sub(r"[^a-z0-9 ]", " ", f"{company} {role}".lower())
    tokens = {_stem(t) for t in text.split() if t and t not in SIG_STOPWORDS}
    return " ".join(sorted(tokens))


def ledger_key(repo: str, row: dict) -> str:
    """Identity used for 'have I already announced this?'.

    For a row with a real application link the key is GLOBAL (no repo
    prefix), because your repos overlap heavily -- 50 URLs appear in more
    than one and one careers page appears in all four, so a repo-scoped
    key would announce the same job up to four times.

    Rows with no link fall back to a repo-scoped text key, since bare
    text like "Software Engineer Intern" could easily collide between
    two unrelated postings in different repos.
    """
    link = row.get("link")
    if not link:
        return f"{repo}::{row['key']}"

    url = normalize_url(link)
    if _is_requisition(url):
        return url                                  # unambiguous requisition
    # Prefer the signature pinned at parse time; fall back for rows built
    # by hand (tests) that never went through extract_rows.
    sig = row.get("sig") or role_signature(row)
    return f"{url}#{sig}"                           # evergreen page: add role


def legacy_ledger_key(repo: str, row: dict) -> str | None:
    """The key this row carried while "↳" was still keyed on literally.

    Returns None when the old and new forms agree, which is the common
    case -- only an evergreen link whose company cell was written as a
    continuation marker is affected. Callers use this to recognise an
    already-announced posting whose key has since changed, rather than
    announcing it a second time.

    Unlike migrate_ledger this can't be a blind pass over the ledger: the
    old and new keys are only relatable through the row that produced
    them, so it needs the parsed row in hand.
    """
    link = row.get("link")
    if not link:
        return None                     # text keys never included the signature
    url = normalize_url(link)
    if _is_requisition(url):
        return None                     # requisition keys never included it either
    legacy = row.get("sig_legacy")
    if not legacy or legacy == row.get("sig"):
        return None
    return f"{url}#{legacy}"


def _recanonicalize_key(key: str) -> str:
    """Re-key a stored URL key through the current canonical form.

    Works on an already-normalized key ("host/path?query" with an
    optional "#signature"), not a URL, so it can't go through
    normalize_url -- that would read the whole schemeless key as a path.
    """
    head, hash_sep, sig = key.partition("#")
    base, _, query = head.partition("?")
    host, slash, rest = base.partition("/")
    parsed_query = {
        k: v[0] for k, v in parse_qs(query).items()
        if k.lower() not in TRACKING_PARAMS
    }
    raw_path = f"/{rest}" if slash and rest else ""
    host, path, parsed_query = _canonical_job_path(
        host, raw_path.lower(), parsed_query, raw_path=raw_path)
    out = host + path
    if parsed_query:
        out += "?" + urlencode(sorted(parsed_query.items()))
    # A key that now carries a requisition id no longer needs the role
    # signature that told evergreen pages apart (see ledger_key).
    if hash_sep and not _is_requisition(out):
        out += hash_sep + sig
    return out


def migrate_ledger(ledger: dict) -> tuple[dict, int]:
    """Bring stored keys onto the current identity format.

    Two rewrites, both of which exist so that changing how identity is
    computed doesn't re-announce postings already sent:

    1. Old repo-scoped URL keys ("owner/repo::example.com/job") become
       global, since a linked row is now keyed by URL alone.
    2. URL keys are re-canonicalized (see _canonical_job_path). This also
       MERGES the pairs already stored under two provider forms -- the
       earlier timestamp wins, being when the posting actually went out.
    """
    migrated, changed = {}, 0
    url_like = re.compile(r"^[\w.-]+\.[a-z]{2,}(/|\?|$)", re.I)
    known_repos = tuple(f"{r}::" for r in REPOS)
    for key, value in ledger.items():
        new_key = key
        if key.startswith(known_repos):
            _repo_part, rest = key.split("::", 1)
            if url_like.match(rest):        # URL keys become global
                new_key = rest
        if url_like.match(new_key):         # text fallbacks stay repo-scoped
            new_key = _recanonicalize_key(new_key)
        if new_key != key:
            changed += 1
        # Both forms of one posting can be present; keep the first sending.
        migrated[new_key] = min(migrated[new_key], value) if new_key in migrated else value
    return migrated, changed


# ---------------------------------------------------------------------------
# 4. Discord notifications
# ---------------------------------------------------------------------------
# Discord webhooks are rate limited (roughly 5 requests per 5 seconds per
# webhook) and a message can carry up to 10 embeds, so batching was the
# obvious way to survive a repo dumping 20 postings at once.
#
# One job per message costs more requests, but a reaction attaches to a
# MESSAGE, not to an embed -- so triage marks (applied / no / save) are
# meaningless on a ten-job card, and so is a single Apply button. Every
# posting therefore goes out solo, with no batched path for large runs:
# volume is held down by MAX_AGE_DAYS instead, and send_jobs_to_discord
# paces itself between messages.
DISCORD_WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL")

# Triage reactions, pre-placed on each card so marking a posting is one
# click instead of a trip through the emoji picker.
#
# A webhook cannot react to its own message -- only a bot can add a
# reaction -- so this needs DISCORD_BOT_TOKEN (a bot in the server with
# View Channel + Read Message History + Add Reactions). It is OPTIONAL:
# without it everything still posts, you just add the emoji yourself.
DISCORD_BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN")
TRIAGE_EMOJI = ["✅", "❌", "\U0001F516"]   # applied / no / shortlist
DISCORD_API = "https://discord.com/api/v10"

# Cards go out as the bot rather than through the webhook when a channel
# id is configured, because a webhook created in the channel-settings UI
# is not allowed to attach components -- and the Apply button IS a
# component. Needs Send Messages + Embed Links on top of the reaction
# permissions above.
#
# The button is a LINK button (style 5). Discord opens the URL itself and
# never calls back, so this stays a plain outbound script -- no endpoint,
# no signature checking, nothing to host. Buttons that report a click
# back (Applied / Saved) are a different thing entirely and would need
# all of that.
DISCORD_CHANNEL_ID = os.environ.get("DISCORD_CHANNEL_ID")
POST_AS_BOT = bool(DISCORD_BOT_TOKEN and DISCORD_CHANNEL_ID)
BUTTON_STYLE_SUCCESS = 3
BUTTON_STYLE_LINK = 5
# Attach a green "⚡ Auto-Fill" interactive button next to "Apply" on
# supported ATS cards (Greenhouse, Ashby, Lever). Handled locally by
# `python -m applier bot` over the Discord Gateway. Set to 0 to hide.
ENABLE_AUTOFILL_BUTTON = os.environ.get("ENABLE_AUTOFILL_BUTTON", "1") != "0"

# Nowhere to deliver means the run only prints what it would have sent
# and persists nothing. Writing state in that mode would mark postings as
# notified that nobody ever received.
DRY_RUN = not (DISCORD_WEBHOOK or POST_AS_BOT)
DISCORD_COLORS = {
    "SimplifyJobs/Summer2027-Internships": 0x5865F2,   # blurple
    "vanshb03/Summer2027-Internships": 0x57F287,       # green
    "speedyapply/2027-SWE-College-Jobs": 0xFEE75C,     # yellow
    "speedyapply/2027-AI-College-Jobs": 0xEB459E,      # pink
    ATS_REPO_ID: 0x00D1B2,                             # teal (direct ATS)
}

# Discord's documented hard caps. Exceeding any of these makes the whole
# request fail with a 400, so values get trimmed rather than risked.
MAX_EMBED_TITLE = 256
MAX_FIELD_VALUE = 1024
MAX_CONTENT = 2000


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "\u2026"


def _webhook_url(want_message: bool) -> str:
    """The webhook URL, with wait=true when the caller needs the message.

    Discord returns 204 No Content by default; wait=true makes it return
    the created message, which is the only way to learn the message id
    that reactions have to be attached to. Built with urlencode rather
    than string concatenation because the configured URL may already
    carry a query string (e.g. ?thread_id=...).
    """
    if not want_message:
        return DISCORD_WEBHOOK
    parts = urlparse(DISCORD_WEBHOOK)
    query = parse_qs(parts.query)
    query["wait"] = ["true"]
    return parts._replace(query=urlencode(query, doseq=True)).geturl()


# Status of the last failed _post_discord call, so a caller can tell a
# rejected payload (400) from Discord being down.
_last_post_status: int | None = None


def _post_discord(payload: dict, want_message: bool = False,
                  nonce: str | None = None) -> dict | None:
    """Send one message, as the bot when configured, else via webhook.

    Returns the created message on success (an empty dict when Discord
    sent no body), or None on failure. Callers must test `is not None`
    -- a successful post with no body is an empty, falsy dict.

    A timeout or 5xx does not mean the message wasn't created, so a retry
    can post it twice. As the bot, `nonce` with enforce_nonce makes
    Discord return the existing message instead of creating a second one.
    Webhooks have no equivalent, so there a retry may duplicate a card --
    deliberately: a duplicate costs less than a posting never sent.
    """
    global _last_post_status
    _last_post_status = None
    if DRY_RUN:
        print(f"[DRY RUN discord] {json.dumps(payload)[:1500]}")
        return {}

    if POST_AS_BOT:
        url = f"{DISCORD_API}/channels/{DISCORD_CHANNEL_ID}/messages"
        headers = {"Authorization": f"Bot {DISCORD_BOT_TOKEN}"}
        if nonce:
            payload = {**payload, "nonce": nonce, "enforce_nonce": True}
    else:
        # Components are rejected on a UI-created webhook, so drop the
        # button rather than lose the whole card to a 400.
        payload = {k: v for k, v in payload.items() if k != "components"}
        url = _webhook_url(want_message)
        headers = None

    for attempt in range(1, 6):
        try:
            resp = requests.post(url, json=payload, headers=headers, timeout=20)
        except requests.RequestException as e:
            print(f"Discord request error (attempt {attempt}): {e}")
            time.sleep(2 * attempt)
            continue

        if resp.status_code in (200, 204):
            try:
                return resp.json() if resp.content else {}
            except ValueError:
                return {}

        if resp.status_code == 429:
            # Discord tells us exactly how long to wait; respect it.
            try:
                wait = float(resp.json().get("retry_after", 2))
            except (ValueError, KeyError, TypeError):
                wait = 2.0
            print(f"Discord rate limited; waiting {wait:.1f}s (attempt {attempt}).")
            time.sleep(wait + 0.5)
            continue

        print(f"Discord returned {resp.status_code}: {resp.text[:300]}")
        _last_post_status = resp.status_code
        if 400 <= resp.status_code < 500:
            return None   # malformed payload; retrying won't help
        time.sleep(2 * attempt)

    print("Discord: giving up after repeated failures.")
    return None


def _add_triage_reactions(message: dict) -> None:
    """Pre-place the triage emoji on a posted card.

    Best effort by design. The card is already delivered by the time this
    runs, so a failure here must NOT bubble up -- treating it as a failed
    delivery would leave the posting out of the ledger and re-post it on
    the next run. A missing emoji you can add by hand; a duplicate card
    is noise in the feed.
    """
    if not (DISCORD_BOT_TOKEN and message.get("id") and message.get("channel_id")):
        return

    headers = {"Authorization": f"Bot {DISCORD_BOT_TOKEN}"}
    base = (f"{DISCORD_API}/channels/{message['channel_id']}"
            f"/messages/{message['id']}/reactions")

    for emoji in TRIAGE_EMOJI:
        # safe="" so the emoji is fully percent-encoded into the path.
        url = f"{base}/{quote(emoji, safe='')}/@me"
        for attempt in range(1, 4):
            try:
                resp = requests.put(url, headers=headers, timeout=20)
            except requests.RequestException as e:
                print(f"Reaction request error ({emoji}): {e}")
                break

            if resp.status_code in (200, 204):
                break
            if resp.status_code == 429:
                try:
                    wait = float(resp.json().get("retry_after", 1))
                except (ValueError, KeyError, TypeError):
                    wait = 1.0
                time.sleep(wait + 0.25)
                continue

            print(f"Reaction {emoji} failed: {resp.status_code} {resp.text[:200]}")
            break

        # Reaction endpoints are rate limited per channel and more
        # tightly than message sends, so pace them deliberately.
        time.sleep(0.3)


# Discord caps link-button URLs at 512 characters, and a bad embed url or
# button url fails the WHOLE message with a 400 -- which would then fail
# on every run until the posting aged out.
MAX_BUTTON_URL = 512


def safe_link(row: dict) -> str | None:
    """The row's link if Discord will accept it as a url, else None."""
    link = (row.get("link") or "").strip()
    if (not link.startswith(("http://", "https://")) or re.search(r"\s", link)
            or len(link) > MAX_BUTTON_URL or not urlparse(link).netloc):
        return None
    return link


_GREENHOUSE_HOSTS = frozenset({
    "boards.greenhouse.io",
    "job-boards.greenhouse.io",
    "boards.eu.greenhouse.io",
    "job-boards.eu.greenhouse.io",
})
_LEVER_HOSTS = frozenset({"jobs.lever.co", "jobs.eu.lever.co"})
_GREENHOUSE_JOB_PATH_RE = re.compile(r"^/(?:[^/]+/)+jobs/\d+(?:/.*)?$", re.IGNORECASE)
_UUID_LIKE_RE = re.compile(r"^[0-9a-f]{8,}(?:-[0-9a-f]{4,}){0,4}$", re.IGNORECASE)


def detect_autofill_ats(url: str) -> str | None:
    """Return 'greenhouse', 'ashby', or 'lever' if URL is a supported single-job
    posting for the local Auto-Fill button, else None.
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

    # Greenhouse: direct boards/job-boards URL or custom career site with ?gh_jid=<digits>
    gh_jid = (query.get("gh_jid") or [""])[0].strip()
    if host in _GREENHOUSE_HOSTS:
        if _GREENHOUSE_JOB_PATH_RE.match(path):
            return "greenhouse"
        if path.rstrip("/").lower().endswith("/embed/job_app") and (query.get("token") or [""])[0].strip().isdigit():
            return "greenhouse"
        if gh_jid.isdigit():
            return "greenhouse"
        return None
    if gh_jid.isdigit():
        return "greenhouse"

    # Ashby: jobs.ashbyhq.com/<company-slug>/<job-uuid>[/application]
    if host == "jobs.ashbyhq.com":
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 2 and parts[0].lower() != "embed" and _UUID_LIKE_RE.match(parts[1]):
            return "ashby"
        return None

    # Lever: jobs.lever.co/<company-slug>/<posting-uuid>[/apply]
    if host in _LEVER_HOSTS:
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 2 and _UUID_LIKE_RE.match(parts[1]):
            return "lever"
        return None

    return None


def build_apply_button(row: dict) -> list | None:
    """An action row holding the Apply link button — plus a green 'Auto-Fill'
    button when the posting is on a supported ATS (Greenhouse, Ashby, Lever).

    Some rows carry no application link at all, or one Discord would
    reject -- both just get a card with no button rather than a failed
    send.
    """
    link = safe_link(row)
    if not link:
        return None
    buttons = [{
        "type": 2,                       # button
        "style": BUTTON_STYLE_LINK,
        "label": "Apply",
        "url": link,
    }]
    if ENABLE_AUTOFILL_BUTTON:
        ats = detect_autofill_ats(link)
        if ats:
            buttons.append({
                "type": 2,               # button
                "style": BUTTON_STYLE_SUCCESS,
                "label": "Auto-Fill",
                "emoji": {"name": "\u26a1"},
                "custom_id": f"autofill:{ats}",
            })
    return [{
        "type": 1,                       # action row
        "components": buttons,
    }]


def _clean_display_company(company: str) -> str:
    """Strip leading aggregator flair (e.g. '🔥') so our own tier badge doesn't double up."""
    cleaned = re.sub(r"^[^A-Za-z0-9]+", "", (company or "").strip()).strip()
    return cleaned or (company or "").strip() or "Unknown"


def build_job_embed(repo: str, row: dict, label: str | None = None,
                    apply_field: bool | None = None) -> dict:
    # With a real Apply button on the message, the Apply field inside the
    # embed is the same link twice. Checked at call time, not bound as a
    # default, so tests can flip the transport.
    if apply_field is None:
        apply_field = not POST_AS_BOT

    cells = row["cells"]
    raw_company = cells[0] if cells else "Unknown"
    company = _clean_display_company(raw_company)
    role = cells[1] if len(cells) > 1 else "New posting"
    tier_info = company_tier_for_row(row)

    # Color and top author banner reflect company quality tier so S-tier
    # (Gold), A-tier (Purple), B-tier/Autodesk-level (Teal), and Arguable
    # high-pay (Amber) cards are visually unmistakable at a glance.
    if tier_info.tier is not None:
        title_text = f"{tier_info.emoji} {company} \u2014 {role}"
        color = tier_info.color
    else:
        title_text = f"{company} \u2014 {role}"
        color = DISCORD_COLORS.get(repo, 0x99AAB5)

    embed = {
        "title": _clip(title_text, MAX_EMBED_TITLE),
        "color": color,
        "footer": {"text": label or repo.split("/")[-1]},
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "fields": [],
    }
    if tier_info.tier is not None:
        embed["author"] = {"name": f"{tier_info.emoji} {tier_info.label}"}
    link = safe_link(row)
    if link:
        embed["url"] = link

    # Cell layout differs per repo, so label by position only where it's
    # unambiguous: index 2 is location in all four, and speedyapply adds
    # a compensation column at index 3.
    if len(cells) > 2 and cells[2]:
        embed["fields"].append({"name": "Location", "value": _clip(cells[2], MAX_FIELD_VALUE), "inline": True})
    if len(cells) > 3 and cells[3] and ("$" in cells[3] or "/hr" in cells[3].lower()):
        embed["fields"].append({"name": "Pay", "value": _clip(cells[3], MAX_FIELD_VALUE), "inline": True})
    if apply_field and link:
        embed["fields"].append({"name": "Apply", "value": _clip(f"[Open posting]({link})", MAX_FIELD_VALUE), "inline": True})

    # Tags last and full-width, so they read as one line under the
    # details rather than competing with them for a column.
    tags = classify(repo, label or "", row)
    if tags:
        embed["fields"].append({
            "name": "Tags",
            "value": _clip(" · ".join(tags), MAX_FIELD_VALUE),
            "inline": False,
        })

    return embed


# Phone push notifications show a message's CONTENT. Embed titles and
# fields don't reliably make it into the notification -- an embed-only
# message pushes as a bare "sent a message" -- so the company and role go
# in the content as well, and the card repeats them for the desktop view.
#
# Deliberately no markdown: bold survives in-channel but some clients
# show the raw asterisks in the notification itself, and a push that
# reads "**Meta** — ..." is worse than a plain one. Kept short because
# lock screens truncate around 100 characters.
MAX_PUSH_LINE = 150


def push_line(item: dict) -> str:
    """The one line you'll read on your phone: tier badge, company, then role."""
    row = item["row"]
    cells = row["cells"]
    company = _clean_display_company(cells[0] if cells else "")
    role = (cells[1] if len(cells) > 1 else "").strip() or "New posting"
    tier_info = company_tier_for_row(row)
    if tier_info.tier is not None:
        return _clip(f"{tier_info.emoji} [{tier_info.short}] {company} — {role}", MAX_PUSH_LINE)
    return _clip(f"{company} — {role}", MAX_PUSH_LINE)


def _nonce(item: dict) -> str:
    """Stable per posting, <= 25 chars as Discord requires."""
    key = ledger_key(item["repo"], item["row"])
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:25]


def _recent_channel_job_urls(limit: int = 100) -> set[str]:
    """Normalized job URLs on the channel's most recent cards.

    The local Mac sidecar (applier/tesla_watcher.py) posts straight to the
    channel without touching the repo ledger, so the channel itself is the
    only record this run can see of what it already sent. Best effort: any
    failure returns an empty set and posting carries on as before.
    """
    if not POST_AS_BOT or DRY_RUN:
        return set()
    try:
        resp = requests.get(
            f"{DISCORD_API}/channels/{DISCORD_CHANNEL_ID}/messages",
            headers={"Authorization": f"Bot {DISCORD_BOT_TOKEN}"},
            params={"limit": min(max(limit, 1), 100)},
            timeout=20,
        )
        if resp.status_code != 200:
            print(f"Recent-channel check skipped (Discord returned {resp.status_code}).")
            return set()
        messages = resp.json()
    except (requests.RequestException, ValueError) as e:
        print(f"Recent-channel check skipped: {e}")
        return set()

    urls: set[str] = set()
    for msg in messages if isinstance(messages, list) else []:
        for emb in msg.get("embeds") or []:
            if isinstance(emb.get("url"), str):
                urls.add(normalize_url(emb["url"]))
        for row in msg.get("components") or []:
            for child in row.get("components") or []:
                if isinstance(child.get("url"), str):
                    urls.add(normalize_url(child["url"]))
    return urls


def send_jobs_to_discord(pending: list[dict], on_delivered=None) -> list[dict]:
    """Post every new job as its own Discord card, one per message.

    Sorted stably by company tier (S -> A -> B -> E) so elite drops appear
    grouped together at the top of each delivery batch.

    Returns the items that actually reached Discord. Anything missing from
    that list must NOT be written to the ledger -- leaving it out is what
    makes the next run retry it instead of dropping it silently.

    on_delivered(item) runs straight after each successful card, so the
    caller can record it at once: a run that dies halfway must not forget
    the cards it already sent, or the next run posts them all again.
    """
    ordered = sorted(pending, key=lambda it: company_tier_for_row(it["row"]).sort_key)
    delivered = []
    already_in_channel = _recent_channel_job_urls() if ordered else set()

    for i, item in enumerate(ordered):
        link = item["row"].get("link")
        url = normalize_url(link) if link else ""
        # Only a requisition URL identifies one posting; an evergreen careers
        # page is shared by many roles, so its presence proves nothing.
        if url and url in already_in_channel and _is_requisition(url):
            print(f"Already in channel, not re-posting: {push_line(item)}")
            delivered.append(item)
            if on_delivered:
                on_delivered(item)
            continue

        payload = {
            "embeds": [build_job_embed(item["repo"], item["row"], item.get("label"))],
            # Phone notifications show content, not the embed.
            "content": push_line(item),
        }
        # One posting per message is what makes a single Apply button
        # unambiguous; _post_discord strips components on the webhook
        # transport, which cannot carry them.
        components = build_apply_button(item["row"])
        if components:
            payload["components"] = components

        # want_message: the reactions need the id of the card just posted.
        want = bool(DISCORD_BOT_TOKEN)
        message = _post_discord(payload, want_message=want, nonce=_nonce(item))
        if message is None and _last_post_status == 400:
            # Something in the card was rejected. The link is the usual
            # suspect; send the posting bare rather than never.
            print("Card rejected; retrying once without the link and button.")
            bare = {k: v for k, v in payload.items() if k != "components"}
            bare["embeds"] = [{k: v for k, v in e.items() if k != "url"} for e in bare["embeds"]]
            for e in bare["embeds"]:
                e["fields"] = [f for f in e.get("fields", []) if f.get("name") != "Apply"]
            message = _post_discord(bare, want_message=want, nonce=_nonce(item)[:24] + "b")
        if message is not None:
            delivered.append(item)
            if on_delivered:
                on_delivered(item)
            _add_triage_reactions(message)
        else:
            print("Posting failed to send; it will be retried next run.")
        # Stay comfortably under the webhook rate limit between messages.
        if i + 1 < len(ordered):
            time.sleep(1.2)

    return delivered


# ---------------------------------------------------------------------------
# 5. Main
# ---------------------------------------------------------------------------
def _log_delivery(item: dict, now: str) -> None:
    if DRY_RUN:
        return
    row = item["row"]
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps({
            "repo": item["repo"],
            "source": item.get("label"),
            "cells": row["cells"],
            "link": row["link"],
            # Logged as well as displayed, so the digest can group or
            # filter by tag without re-deriving anything.
            "tags": classify(item["repo"], item.get("label") or "", row),
            "seen_at": now,
        }) + "\n")


def main():
    STATE_DIR.mkdir(exist_ok=True)
    if DRY_RUN:
        print("DISCORD_WEBHOOK_URL is not set -- dry run. Notifications are printed "
              "below and no snapshot or ledger changes will be saved.")

    # No ledger yet means either a fresh install or an upgrade from the
    # earlier snapshot-only version. Either way, seed it from what's live
    # right now and send nothing -- otherwise the first run would push
    # every posting that already exists.
    seeding = not LEDGER_FILE.exists()
    # An unreadable ledger is rebuilt from the LAST snapshots rather than
    # from what's live now. Seeding from live would mark every posting
    # that appeared since the last good run as sent without sending it;
    # seeding from the snapshots lets the normal diff below announce them.
    reseed_from_snapshots = False
    try:
        ledger = load_ledger()
    except LedgerError as e:
        backup = LEDGER_FILE.with_name("notified.corrupt.json")
        if not DRY_RUN:
            LEDGER_FILE.replace(backup)
        print(f"::error::Ledger unreadable ({e}). Moved it to {backup} and rebuilding it "
              "from the last saved snapshots; postings new since then are still sent.")
        ledger, reseed_from_snapshots = {}, True
    ledger, migrated = migrate_ledger(ledger)
    if migrated:
        print(f"Migrated {migrated} ledger entries to the current key format "
              f"({len(ledger)} distinct postings after merging duplicate URL forms).")
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()

    full_ats_watchlist = []
    watchlist_err = None
    if ENABLE_DIRECT_ATS:
        try:
            full_ats_watchlist = load_watchlist(WATCHLIST_FILE)
        except Exception as e:
            watchlist_err = f"could not load {WATCHLIST_FILE.name}: {e}"
            print(f"::error::{watchlist_err}")
    ats_watchlist = filter_watchlist_lane(full_ats_watchlist, WATCH_LANE)
    run_github_sources = (WATCH_LANE != "fast")
    if WATCH_LANE == "fast":
        print(f"Lane=fast: polling {len(ats_watchlist)} priority ATS board(s) only.")
    ats_snapshots = _load_json_dict(ATS_SNAPSHOTS_FILE)

    # Pre-pass: when rebuilding a corrupt ledger, seed from ALL existing
    # snapshots BEFORE fetching/diffing any source, so cross-repo dedup
    # works regardless of SOURCES order and a fetch failure cannot drop
    # a source's snapshot from the rebuilt ledger.
    if reseed_from_snapshots:
        for repo, path, mode in SOURCES:
            label = source_id(repo, path)
            state_file = STATE_DIR / (f"{repo}_{path}".replace("/", "_").replace(".md", "") + ".txt")
            if state_file.exists():
                old_text = state_file.read_text(encoding="utf-8")
                for row in extract_rows(old_text):
                    if keep_row(row, mode, label):
                        ledger.setdefault(ledger_key(repo, row), now)
        for _keys in ats_snapshots.values():
            if isinstance(_keys, list):
                for _k in _keys:
                    if isinstance(_k, str):
                        ledger.setdefault(_k, now)

    undelivered = {}
    for k, v in _load_json_dict(UNDELIVERED_FILE).items():
        if k in ledger:
            continue
        # Drop undelivered entries that have already aged past MAX_AGE_DAYS.
        try:
            if (now_dt - datetime.fromisoformat(v)).days >= MAX_AGE_DAYS:
                continue
        except (ValueError, TypeError):
            pass
        undelivered[k] = v

    fetch_failures = _load_json_dict(FETCH_FAILURES_FILE)
    # Remove any stale owner-less keys or boards deleted from ats_watchlist.json.
    # Uses the FULL watchlist even during fast-lane runs so non-fast boards are
    # never pruned from fetch_failures or ats_snapshots.
    active_ats_keys = {ats_source_id(e) for e in full_ats_watchlist}
    valid_labels = {source_id(r, p) for r, p, _ in SOURCES} | active_ats_keys
    fetch_failures = {k: v for k, v in fetch_failures.items() if k in valid_labels}
    fetched = 0
    ats_fetched = 0
    ats_failed_fetch = 0

    pending = []          # rows that are new AND not already in the ledger
    seen_this_run = set() # guards against the same URL arriving from two repos
    active_fresh_keys = set()  # live fresh keys across fetched sources (for pruning undelivered)
    # Snapshots are held back until delivery is confirmed. Advancing a
    # snapshot past a posting that never made it to Discord would hide the
    # row from the next run's diff, and the ledger wouldn't catch it either
    # because an undelivered posting is deliberately never recorded there.
    snapshots = {}        # state_file -> new file text, written at the end
    ats_snapshots_updates = {}  # ats_source_key -> sorted list of current keys
    relabelled = 0        # ledger entries moved onto the post-"↳" key format

    # Poll direct ATS boards FIRST so already-seeded direct boards win over
    # secondary GitHub aggregators whenever both catch a job in the same run
    # (cleaner direct URLs, no shortlinks, and instant "⚡ Direct" tagging).
    if ats_watchlist:
        ats_t0 = time.monotonic()
        ats_seeded_boards = 0
        ats_seeded_rows = 0
        ats_new_count = 0
        ats_rate_limited = 0
        for entry, raw_rows, err in poll_ats_watchlist(ats_watchlist, now=now_dt):
            src_key = ats_source_id(entry)
            display_label = ats_display_label(entry)
            if err is not None:
                if is_rate_limit_error(err):
                    # Transient WAF 429 on shared CI runner IPs (e.g. Workday)
                    # does not mean a board is dead; clear any stale count so
                    # it never triggers false "dead source" workflow failures.
                    fetch_failures.pop(src_key, None)
                    ats_rate_limited += 1
                    continue
                fetch_failures[src_key] = int(fetch_failures.get(src_key, 0)) + 1
                ats_failed_fetch += 1
                print(f"Failed to fetch {src_key} ({fetch_failures[src_key]} run(s) in a row): {err}")
                continue
            ats_fetched += 1
            fetch_failures.pop(src_key, None)

            rows = []
            for raw in (raw_rows or []):
                row = {
                    "cells": raw["cells"],
                    "link": raw["link"],
                    "key": _row_identity(raw["cells"], raw["link"]),
                }
                row["sig"] = role_signature(row)
                if keep_row(row, "all", display_label):
                    rows.append(row)

            current_keys = sorted({ledger_key(ATS_REPO_ID, r) for r in rows})

            # Seed any brand-new ATS board (or a fresh install) silently into
            # ats_snapshots.json so adding companies never floods Discord.
            # On a normal (non-global-seeding) run we deliberately leave newly
            # seeded boards OUT of `ledger`, so if a fresh job also arrived on
            # SimplifyJobs in this exact same run, SimplifyJobs can still post it.
            if seeding or src_key not in ats_snapshots:
                if seeding:
                    for k in current_keys:
                        ledger[k] = now
                ats_snapshots_updates[src_key] = current_keys
                ats_seeded_boards += 1
                ats_seeded_rows += len(current_keys)
                continue

            prev_keys = set(ats_snapshots.get(src_key) or [])
            for r in rows:
                if is_fresh(r):
                    active_fresh_keys.add(ledger_key(ATS_REPO_ID, r))

            candidates = [
                r for r in rows
                if ledger_key(ATS_REPO_ID, r) not in prev_keys
                or ledger_key(ATS_REPO_ID, r) in undelivered
            ]
            for r in candidates:
                if not is_fresh(r):
                    undelivered.pop(ledger_key(ATS_REPO_ID, r), None)
            candidates = [r for r in candidates if is_fresh(r)]

            for r in candidates:
                k = ledger_key(ATS_REPO_ID, r)
                if k in ledger or k in seen_this_run:
                    continue
                seen_this_run.add(k)
                pending.append({
                    "repo": ATS_REPO_ID,
                    "label": display_label,
                    "row": r,
                    "ats_source_key": src_key,
                })
                ats_new_count += 1

            ats_snapshots_updates[src_key] = current_keys

        ats_elapsed = time.monotonic() - ats_t0
        rl_note = f", {ats_rate_limited} rate-limited" if ats_rate_limited else ""
        print(f"Direct ATS ({WATCH_LANE}): polled {len(ats_watchlist)} boards in {ats_elapsed:.1f}s "
              f"({ats_fetched} ok{rl_note}, {ats_failed_fetch} failed, "
              f"{ats_seeded_boards} newly seeded [{ats_seeded_rows} jobs], "
              f"{ats_new_count} new fresh candidate(s)).")

    for repo, path, mode in (SOURCES if run_github_sources else []):
        label = source_id(repo, path)
        state_file = STATE_DIR / (f"{repo}_{path}".replace("/", "_").replace(".md", "") + ".txt")
        try:
            new_text = fetch_file(repo, path)
        except Exception as e:
            fetch_failures[label] = int(fetch_failures.get(label, 0)) + 1
            print(f"Failed to fetch {label} ({fetch_failures[label]} run(s) in a row): {e}")
            continue
        fetched += 1
        fetch_failures.pop(label, None)

        rows = [r for r in extract_rows(new_text) if keep_row(r, mode, label)]

        if seeding or (reseed_from_snapshots and not state_file.exists()):
            for row in rows:
                ledger[ledger_key(repo, row)] = now
            write_snapshot(state_file, new_text)
            print(f"Seeded {len(rows):4} postings from {label}")
            continue

        old_text = state_file.read_text(encoding="utf-8") if state_file.exists() else None

        for r in rows:
            if is_fresh(r):
                active_fresh_keys.add(ledger_key(repo, r))

        # The snapshot narrows down what changed; the ledger has the final
        # say on whether it's ever been sent.
        if old_text is not None:
            candidates = find_new_rows(repo, old_text, new_text, mode, label)
            # Anything a previous run failed to deliver is a candidate again
            # (while still fresh), even if its snapshot has since moved on.
            known = {ledger_key(repo, r) for r in candidates}
            candidates += [r for r in rows if ledger_key(repo, r) in undelivered
                           and ledger_key(repo, r) not in known]
        else:
            # Snapshot lost (e.g. a state commit failed). Fall back to
            # checking every current row against the ledger.
            print(f"No snapshot for {label}; falling back to full ledger comparison.")
            candidates = rows

        # Enforce the freshness cutoff strictly: only postings strictly less
        # than MAX_AGE_DAYS old are ever posted to Discord.
        stale = sum(1 for r in candidates if not is_fresh(r))
        if stale:
            for r in candidates:
                if not is_fresh(r):
                    undelivered.pop(ledger_key(repo, r), None)
            candidates = [r for r in candidates if is_fresh(r)]
            print(f"{label}: skipped {stale} row(s) posted {MAX_AGE_DAYS}+ days ago.")

        unsent = []
        for r in candidates:
            k = ledger_key(repo, r)
            if k in ledger or k in seen_this_run:
                continue
            # Recorded under the pre-"↳" key format? Then it HAS been
            # announced. Move the record onto the current key so this run
            # stays quiet and the next one doesn't have to look again.
            legacy = legacy_ledger_key(repo, r)
            if legacy and legacy in ledger:
                ledger[k] = ledger.pop(legacy)
                relabelled += 1
                continue

            # Resolve redirect shortlinks (e.g. go.vansh.nyc) only for fresh,
            # unseen candidates so cross-repo dedup matches SimplifyJobs and
            # speedyapply, and the Apply button links straight to the ATS.
            link = r.get("link")
            if link:
                host = urlparse(link).netloc.lower()
                if host.startswith("www."):
                    host = host[4:]
                if host in SHORTLINK_HOSTS:
                    resolved = resolve_shortlink(link)
                    if resolved != link:
                        r["_shortlink_key"] = k
                        r["link"] = resolved
                        r["key"] = _row_identity(r["cells"], resolved)
                        # Re-check filters now that we have the real ATS URL
                        # (may reveal PhD/grad slug or foreign Workday path).
                        if not keep_row(r, mode, label):
                            ledger[r["_shortlink_key"]] = now
                            continue
                        k = ledger_key(repo, r)
                        if k in ledger or k in seen_this_run:
                            ledger[r["_shortlink_key"]] = now
                            continue
                        seen_this_run.add(r["_shortlink_key"])

            seen_this_run.add(k)   # same job in two lists -> announce once
            unsent.append(r)
        skipped = len(candidates) - len(unsent)
        if skipped:
            print(f"{label}: skipped {skipped} row(s) already known.")

        for row in unsent:
            pending.append({"repo": repo, "label": label, "row": row, "state_file": state_file})

        snapshots[state_file] = new_text

    _save_json_dict(FETCH_FAILURES_FILE, fetch_failures)
    problems = []
    if watchlist_err:
        problems.append(watchlist_err)
    if fetched == 0 and ats_fetched == 0:
        problems.append("every source failed to fetch")
    stuck = sorted(l for l, n in fetch_failures.items() if int(n) >= FETCH_ALERT_AFTER)
    if stuck:
        problems.append(f"no successful fetch in {FETCH_ALERT_AFTER}+ runs for: {', '.join(stuck)} "
                        "(renamed, archived or moved? check SOURCES / ats_watchlist.json)")

    if seeding:
        if ats_snapshots_updates:
            merged_ats = {k: v for k, v in ats_snapshots.items() if k in active_ats_keys}
            merged_ats.update(ats_snapshots_updates)
            _save_json_dict(ATS_SNAPSHOTS_FILE, merged_ats)
        save_ledger(ledger)
        print(f"Ledger seeded with {len(ledger)} postings. Future runs will notify only on genuinely new ones.")
        return _finish(problems)

    # An unusual count still gets one heads-up first, because a spike can
    # mean a repo rewrote its links or a list was renamed or replaced
    # wholesale rather than a genuine hiring surge, and this run can't tell
    # which. It doesn't change HOW the postings are sent -- they follow as
    # individual cards either way, same as any other run.
    if len(pending) > FLOOD_THRESHOLD:
        by_repo = {}
        for item in pending:
            k = item.get("label") or item["repo"]
            by_repo[k] = by_repo.get(k, 0) + 1
        breakdown = ", ".join(f"{r}: {n}" for r, n in by_repo.items())
        _post_discord({"embeds": [{
            "title": "Job watcher: unusual spike",
            "description": _clip(
                f"{len(pending)} postings looked new this run ({breakdown}). Could be a real "
                "surge, or a repo rewriting its links, or a list being renamed or replaced "
                "wholesale \u2014 this run can't tell which. They follow individually below. "
                "Nothing has been dropped.", 4096),
            "color": 0xED4245,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }]})
        print(f"FLOOD GUARD: {len(pending)} rows exceeded threshold of {FLOOD_THRESHOLD}; "
              "sent a heads-up, then every posting as its own card.")

    # Recorded card by card in memory and flushed periodically (and always in
    # finally), avoiding rewriting the full 1MB+ ledger on every single card
    # during spikes while still preserving progress if interrupted.
    LEDGER_FLUSH_EVERY = 10
    unsaved_cards = 0

    def record(item):
        nonlocal unsaved_cards
        row = item["row"]
        k = ledger_key(item["repo"], row)
        ledger[k] = now
        undelivered.pop(k, None)
        short_k = row.get("_shortlink_key")
        if short_k:
            ledger[short_k] = now
            undelivered.pop(short_k, None)
        _log_delivery(item, now)
        unsaved_cards += 1
        if unsaved_cards >= LEDGER_FLUSH_EVERY:
            save_ledger(ledger)
            unsaved_cards = 0

    try:
        delivered = send_jobs_to_discord(pending, on_delivered=record)
    finally:
        if unsaved_cards:
            save_ledger(ledger)

    # Only what Discord actually accepted goes in the ledger. The rest is
    # remembered in UNDELIVERED_FILE, and its source keeps the old
    # snapshot, so the next run retries it -- these are the same objects
    # that went into `pending`, hence the identity set.
    delivered_ids = {id(item) for item in delivered}
    failed = [item for item in pending if id(item) not in delivered_ids]
    failed_keys = set()
    for item in failed:
        k = ledger_key(item["repo"], item["row"])
        undelivered.setdefault(k, now)
        failed_keys.add(k)
        short_k = item["row"].get("_shortlink_key")
        if short_k:
            undelivered.setdefault(short_k, now)
            failed_keys.add(short_k)
    stale_sources = {item["state_file"] for item in failed if item.get("state_file")}
    stale_ats_sources = {item["ats_source_key"] for item in failed if item.get("ats_source_key")}

    # Prune undelivered entries that disappeared, closed, or aged out upstream
    # only on a full sweep where every enabled source succeeded.
    if run_github_sources and fetched == len(SOURCES) and ats_failed_fetch == 0:
        keep_keys = active_fresh_keys | failed_keys
        undelivered = {k: v for k, v in undelivered.items() if k in keep_keys}

    save_ledger(ledger)
    _save_json_dict(UNDELIVERED_FILE, undelivered)

    # A source holding undelivered postings keeps its old snapshot, so the
    # next run re-detects them. Sources that fully delivered move forward.
    for state_file, text in snapshots.items():
        if state_file in stale_sources:
            continue
        write_snapshot(state_file, text)

    if ENABLE_DIRECT_ATS:
        updated_ats_snapshots = {
            k: v for k, v in ats_snapshots.items() if k in active_ats_keys
        }
        for src_key, keys_list in ats_snapshots_updates.items():
            if src_key in stale_ats_sources:
                continue
            updated_ats_snapshots[src_key] = keys_list
        _save_json_dict(ATS_SNAPSHOTS_FILE, updated_ats_snapshots)

    if failed:
        problems.append(f"{len(failed)} posting(s) could not be delivered to Discord; they will "
                        f"be retried next run ({len(undelivered)} owed in total)")
    if relabelled:
        print(f"Carried {relabelled} ledger entr(ies) onto the resolved-continuation key format.")
    print(f"Done. {len(delivered)} posting(s) sent this run. Ledger holds {len(ledger)} known postings.")
    return _finish(problems)


def _finish(problems: list[str]) -> int:
    """Exit status for the run. State is already saved by now.

    Non-zero on purpose when something needs a human: a green run is the
    only signal anyone watches, and a watcher that quietly stops sending
    looks exactly like a quiet day.
    """
    for p in problems:
        print(f"::error::{p}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
