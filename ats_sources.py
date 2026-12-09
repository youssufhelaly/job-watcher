#!/usr/bin/env python3
"""
ats_sources.py

Direct public-JSON / server-rendered ATS poller for a curated company
watchlist (ats_watchlist.json). Supports twenty-one unauthenticated sources:
  - greenhouse         (boards-api.greenhouse.io)
  - ashby              (api.ashbyhq.com)
  - lever              (api.lever.co)
  - workday            (*.myworkdayjobs.com/wday/cxs/...)
  - amazon             (www.amazon.jobs/en/search.json)
  - google             (www.google.com/about/careers/applications/jobs/results/)
  - eightfold_pcsx     (Microsoft, Qualcomm, Lam Research, MercadoLibre, etc.)
  - eightfold_v2       (Netflix)
  - smartrecruiters    (api.smartrecruiters.com/v1/companies/{slug}/postings)
  - oracle             (*.oraclecloud.com/hcmRestApi/.../recruitingCEJobRequisitions)
  - deshaw             (www.deshaw.com/careers/internships __NEXT_DATA__)
  - jibe               (iCIMS Jibe JSON API: AMD, Garmin, Keysight, Schneider)
  - radancy            (Radancy/TalentBrew HTML: Intuit, Arm Holdings)
  - avature            (Avature SearchJobs HTML: Synopsys, Sandisk)
  - attrax             (Attrax /en/jobs/ HTML: SAP, ADP)
  - successfactors_rss (SAP SuccessFactors RMK RSS: Seagate, TE Connectivity)
  - apple              (jobs.apple.com/api/v1/search with CSRF token)
  - meta               (metacareers.com/graphql with self-healing doc_id)
  - ibm                (www-api.ibm.com/search/api/v2 Elasticsearch API)
  - shopify            (www.shopify.com/careers/search server-rendered HTML)
  - tesla              (www.tesla.com/cua-api/apps/careers/state via Chrome TLS/H2)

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
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlparse

from bs4 import BeautifulSoup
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
_VALID_PATH_RE = re.compile(r"^/[A-Za-z0-9._/%-]*$")

# Matches intern / internship(s) / co-op on non-alphanumeric boundaries so
# "International", "Internal", and "Cooperative" never false-match.
_INTERN_COOP_RE = re.compile(
    r"(?<![a-z0-9])(intern(?:ships?|s)?|co[-\s_]?ops?)(?![a-z0-9])", re.I
)

# Google's INTERN_AND_APPRENTICE listings also use "Student Researcher" and
# "STEP" without the literal word "Intern".
_GOOGLE_STUDENT_RE = re.compile(
    r"(?<![a-z0-9])(intern(ship|s)?|co[-\s_]?ops?|student\s+researcher|step|apprentice)(?![a-z0-9])",
    re.I,
)

# Default to software-related internships only (SWE, AI/ML, Data Eng/Science,
# Security, Cloud/Infra/DevOps/SRE, Embedded/Firmware, Compiler/GPU, Quant Dev,
# SDET). Set SOFTWARE_ONLY=0 to restore broader hardware/EE/UX/PM tech roles.
SOFTWARE_ONLY = os.environ.get("SOFTWARE_ONLY", "1") != "0"

# Roles whose job function itself is explicitly non-software even when they
# support a software/AI org ("Software Firmware Technical Program Manager",
# "Product Management Intern - AI Experiences Team", "UX Researcher").
_HARD_NON_SOFTWARE_ROLE_RE = re.compile(
    r"(?<![a-z0-9])("
    r"technical\s+program\s+manag\w*|program\s+manag\w*|product\s+manag\w*|"
    r"project\s+manag\w*|scrum\s+master|agile\s+coach|ai\s+program|product\s+owner|"
    r"ux\s+research\w*|ux\s+design\w*|ui\s+design\w*|product\s+design\w*|"
    r"visual\s+design\w*|graphic\s+design\w*|brand\s+design\w*|industrial\s+design\w*|"
    r"interaction\s+design\w*|design\s+studio|photographer|retoucher|"
    r"recruiter|recruiting|talent\s+acquisition|business\s+analyst|business\s+solutions|"
    r"business\s+insights|data\s+collection|data\s+annotat\w*|data\s+label\w*|"
    r"product\s+support|service\s+eng\w*|technical\s+support|customer\s+support|"
    r"customer\s+success|it\s+salesforce|salesforce\s+admin|system\s+admin\w*|sysadmin|"
    r"electrical\s+assembler|service\s+technician|manufacturing\s+trainee|"
    r"data\s+analyst|ai\s+analyst"
    r")(?![a-z0-9])",
    re.I,
)

# Non-software disciplines (hardware/EE/silicon/mechanical/physical/business/ops)
# that are dropped unless the title ALSO explicitly names a software/AI/data-eng
# role (e.g. "Software Engineer Intern - Sales Platform", "Firmware/Software Engineer").
_NON_SOFTWARE_TITLE_RE = re.compile(
    r"(?<![a-z0-9])("
    r"hardware|electrical|electronic(?:s)?|circuit|superconducting|silicon|asic|fpga|vlsi|rtl|pcb|"
    r"rf\s+eng\w*|radio\s+frequency|antenna|wireless\s+connectivity|mixed[\s-]?signal|analog|"
    r"signal\s+integrity|power\s+integrity|si/pi|si\s+hardware|power\s+electronics|inverter|"
    r"lv\s+architecture|high[\s-]?voltage|battery|cell\s+eng\w*|semiconductor|wafer|lithography|"
    r"photonics|optical|laser|acoustic|board\s+design|physical\s+design|chip\s+design|ic\s+design|"
    r"design\s+verification|dft|cad\s+eng\w*|cae\s+eng\w*|mechanical|mechatronics|thermal|"
    r"aerodynamics|propulsion|flight\s+sciences|vehicle\s+design|vehicle\s+performance|"
    r"drive\s+systems|powertrain|chassis|structural\s+eng\w*|materials\s+eng\w*|metallurgy|"
    r"chemical\s+eng\w*|chemistry|biology|virology|pharmacology|oncology|biomarker|drug\s+discovery|"
    r"civil\s+eng\w*|environmental\s+eng\w*|manufacturing|industrialization|"
    r"industrial\s+eng\w*|process\s+eng\w*|metrology|packaging\s+eng\w*|hvac|assembler|"
    r"technician|machinist|product\s+safety|safety\s+eng\w*|quality\s+eng\w*|factory\s+quality|"
    r"design\s+assurance|supplier\s+\w+|field\s+service|field\s+applications|applications\s+eng\w*|"
    r"designer|ui/ux|video\s+editor|content\s+creator|digital\s+content|animation|art\s+intern|"
    r"creative\s+intern|placemaking|"
    r"ai\s+(?:transformation|enablement|governance|strategy|policy|communications?|creative|video\s+creator)|"
    r"data\s+governance|people\s+transformation|"
    r"tpm|help\s*desk|it\s+support|desktop\s+support|business\s+intelligence|"
    r"business\s+operations|bizops|revops|revenue\s+operations|proto\s+operations|"
    r"operations\s+eng\w*|operations\s+intern|marketing|sales|finance|fp&a|financial\s+analyst|"
    r"accounting|accountant|tax|audit|treasury|legal|counsel|attorney|paralegal|compliance|"
    r"regulatory|policy|human\s+resources|hr|people\s+ops|people\s+operations|communications|"
    r"public\s+relations|supply\s+chain|logistics|warehouse|fulfillment|procurement|sourcing|"
    r"facilities|real\s+estate|clinical|nursing|medical|retail|underwriting|actuarial|"
    r"investment\s+banking|wealth\s+management|equity\s+research|corporate\s+development|"
    r"investor\s+relations|go-to-market|gtm|partnerships|alliances|deal\s+desk|event\s+manag\w*|"
    r"executive\s+assistant|administrative|ehs|health\s+and\s+safety"
    r")(?![a-z0-9])",
    re.I,
)

# Positive software / computing / AI / data-engineering signals required under SOFTWARE_ONLY=1.
_SOFTWARE_CORE_TITLE_RE = re.compile(
    r"(?<![a-z0-9])("
    r"software|swe|sde|sdet|developer|programmer|coding|computer\s+science|cs\s+intern|"
    r"(?:embedded\s+)?sw\s+(?:eng\w*|dev\w*|validation|test\w*)|"
    r"step\s+intern|explore\s+intern|"
    r"backend|back-end|frontend|front-end|full[\s-]?stack|web\s+dev\w*|web\s+eng\w*|"
    r"mobile\s+(?:eng\w*|dev\w*|app)|ios\s+(?:eng\w*|dev\w*)|android\s+(?:eng\w*|dev\w*)|"
    r"application\s+dev\w*|"
    r"cloud\s+(?:eng\w*|dev\w*|software|infra\w*|security|architect\w*|platform|computing|network\s+eng\w*|services)|"
    r"infrastructure\s+(?:eng\w*|software|dev\w*|intern)|platform\s+(?:eng\w*|infra\w*)|"
    r"architecture\s+platform|cdn\s+platform|"
    r"devops|sre|site\s+reliability|distributed\s+systems|operating\s+systems|systems\s+software|"
    r"systems\s+research\s+eng\w*|software\s+systems|compiler|kernel|"
    r"database\s+(?:eng\w*|dev\w*|internals|systems)|ai-native\s+databases?|"
    r"data\s+engin\w*|data\s+scien\w*|analytics\s+eng\w*|"
    r"data\s+(?:pipeline|platforms?|lake|warehouse|infra\w*)\s+(?:eng\w*|intern|infra\w*)|"
    r"machine\s+learning|deep\s+learning|ml\s*ops|"
    r"ml\s+(?:eng\w*|research\w*|scien\w*|intern|infra\w*|platform|systems|inference|performance|compiler)|"
    r"rl\s+eng\w*|"
    r"ai\s+(?:eng\w*|research\w*|scien\w*|platform|infra\w*|agent\w*|model\w*|systems?|software|tooling|"
    r"dev\w*|accelerat\w*|compute|inference|performance|alignment|safety|post-training|"
    r"foundation\s+model\w*|security|labs|storage|networking|serving)|"
    r"(?:applied|agentic|generative|open\s+source|frontier)\s+ai\b|"
    r"ai/ml|ml/ai|genai|llm|large\s+model|foundation\s+models?|world\s+models?|"
    r"neural\s+(?:graphics|representations?)|multimodal\s+(?:robot\s+learning|agentic)|"
    r"nlp|natural\s+language|computer\s+vision|reinforcement\s+learning|applied\s+scien\w*|"
    r"cybersecurity|cyber\s+security|infosec|appsec|secops|"
    r"security\s+(?:eng\w*|research\w*|platforms?)|"
    r"cyber\s+(?:eng\w*|operations\s+eng\w*|systems\s+eng\w*|effects\s+eng\w*|research\w*)|"
    r"(?:defensive|offensive)\s+cyber|reverse\s+eng\w*|"
    r"information\s+security|application\s+security|product\s+security|"
    r"cryptography|offensive\s+security|penetration\s+test\w*|red\s+team|"
    r"firmware|embedded\s+(?:software|systems?|eng\w*|linux|dev\w*)|rtos|"
    r"gpu\s+(?:software|compiler|accelerat\w*|compute|eng\w*|kernel|driver|research\w*|programming)|cuda|"
    r"graphics\s+(?:software|eng\w*|programming)|game\s+(?:dev\w*|eng\w*|programmer)|"
    r"simulation\s+(?:software|eng\w*)|autonomy\s+(?:software|eng\w*)|robotics\s+software|"
    r"perception\s+(?:eng\w*|software|intern)|sensor\s+fusion|slam|motion\s+planning|path\s+planning|"
    r"quant(?:itative)?\s+(?:dev\w*|eng\w*|research\w*|trad\w*)|algorithm\w*\s+(?:eng\w*|dev\w*|research\w*|intern)|"
    r"blockchain|smart\s+contract|protocol\s+eng\w*|network(?:ing)?\s+software|"
    r"solutions\s+architect|forward\s+deployed|developer\s+productivity|developer\s+tools|"
    r"developer\s+experience|devex|software\s+tooling|release\s+eng\w*|build\s+eng\w*|"
    r"qa\s+automation|test\s+automation|software\s+qa|software\s+quality|software\s+test\w*|"
    r"automation\s+eng\w*|quantum\s+software"
    r")(?![a-z0-9])",
    re.I,
)

# Narrow software rescue when a title also mentions a non-software domain
# (e.g. "Software Engineer Intern - Sales Platform", "Data Science - Supply Chain").
_SOFTWARE_RESCUE_TITLE_RE = re.compile(
    r"(?<![a-z0-9])("
    r"software|swe|sde|sdet|developer|programmer|backend|back-end|frontend|front-end|"
    r"full[\s-]?stack|devops|sre|site\s+reliability|machine\s+learning|deep\s+learning|"
    r"ml\s+eng\w*|rl\s+eng\w*|ai\s+eng\w*|ai/ml|genai|llm|nlp|computer\s+vision|"
    r"reinforcement\s+learning|data\s+scien\w*|data\s+engin\w*|compiler|kernel|"
    r"distributed\s+systems|firmware|embedded\s+software|software\s+qa|software\s+quality|"
    r"software\s+test\w*|appsec|cybersecurity\s+software|cloud\s+software|gpu\s+accelerat\w*|cuda"
    r")(?![a-z0-9])",
    re.I,
)

# Strictly software-specific department names used ONLY for bare generic titles
# like "Summer 2027 Intern" (never bare "Engineering", which includes mechanical/EE).
_SOFTWARE_DEPT_RE = re.compile(
    r"(?<![a-z0-9])("
    r"software|software\s+engineering|computer\s+science|ai|ml|machine\s+learning|"
    r"data\s+engineering|data\s+science|developer|devops|cloud|infrastructure|security"
    r")(?![a-z0-9])",
    re.I,
)
_GENERIC_INTERN_TITLE_RE = re.compile(
    r"^\s*(?:(?:summer|fall|winter|spring|20\d\d)\s+)*(?:undergrad(?:uate)?\s+)?"
    r"(?:intern(?:ship)?|co-?op)(?:\s*(?:[-–—|,(]\s*)?(?:summer|fall|winter|spring|20\d\d|\d{4}|us|usa|canada|remote|\)))*\s*$",
    re.I,
)


def is_software_intern_role(title: str, department: str = "") -> bool:
    """True when a posting is a software/AI/ML/data-eng/security/firmware role.

    Drops electrical/hardware/silicon/PCB/mechanical/industrial roles, UX/UI &
    product design, PM/TPM/program management, IT admin/support, and business/
    marketing/operations tracks.
    """
    t = (title or "").strip()
    d = (department or "").strip()
    if not t:
        return False

    if _HARD_NON_SOFTWARE_ROLE_RE.search(t):
        return False

    if _NON_SOFTWARE_TITLE_RE.search(t):
        return bool(_SOFTWARE_RESCUE_TITLE_RE.search(t))

    if _SOFTWARE_CORE_TITLE_RE.search(t):
        return True

    # Bare generic title like "Summer 2027 Intern": accept only if the ATS
    # department explicitly names a software/AI/data org.
    if d and _GENERIC_INTERN_TITLE_RE.match(t) and _SOFTWARE_DEPT_RE.search(d) and not _NON_TECH_DEPT_RE.search(d):
        return True
    return False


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
    r"automation|electrical|aerospace|propulsion|simulation|"
    r"modeling|modelling|math(?:ematics)?|statistics|statistical|econometrics|"
    r"speech|audio|vision|science|scientist|analyst|design|product|"
    r"it\s+intern|it\s+co-?op|it\s+summer|digital\s+technology"
    r")(?![a-z0-9])",
    re.I,
)

# Explicitly non-technical and non-computing physical/industrial engineering
# intern tracks common on broad company ATS boards (e.g. ASML, Bosch, RTX).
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
    r"trust\s+and\s+safety\s+policy|content\s+moderation|venture\s+studio|"
    r"mechanical|thermal|manufacturing|industrialization|industrial\s+eng\w*|"
    r"process\s+eng\w*|field\s+service|factory\s+quality|quality\s+eng\w*|"
    r"design\s+assurance|supplier\s+(?:quality|industrialization|eng\w*)|"
    r"optical\s+alignment|metrology|chemical\s+eng\w*|civil\s+eng\w*|"
    r"structural\s+eng\w*|materials\s+eng\w*|packaging\s+eng\w*|"
    r"environmental\s+eng\w*|hvac|placemaking"
    r")(?![a-z0-9])",
    re.I,
)

# Narrow strong-computing rescue: if a title matches _NON_TECH_TITLE_RE
# (e.g. "Software Engineer Intern - Sales Tools", "Data Science - Supply Chain",
# or "Software Quality Assurance Engineer"), only an explicit computing/AI/
# data/quant/hardware/embedded/security role rescues it -- NEVER bare
# "engineer"/"engineering" (which would otherwise rescue "Mechanical Engineer",
# "Process Engineer", "Factory Quality Engineer", or "Sales Engineering").
_RESCUE_TECH_TITLE_RE = re.compile(
    r"(?<![a-z0-9])("
    r"software|swe|sde|developer|programmer|"
    r"machine\s+learning|deep\s+learning|ml|ai|nlp|llm|computer\s+vision|genai|"
    r"data\s+scien\w*|data\s+engin\w*|applied\s+scien\w*|research\s+scien\w*|"
    r"quant(?:itative)?|trader|trading|hardware|embedded|firmware|silicon|"
    r"asic|fpga|vlsi|rtl|robotics|autonomy|security|cybersecurity|infosec|"
    r"appsec|cryptography|devops|sre|site\s+reliability|backend|back-end|"
    r"frontend|front-end|full[\s-]?stack|mobile|ios|android|compiler|kernel|"
    r"gpu|cpu|cuda|sdet|infrastructure|distributed\s+systems|cloud|"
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
    "jibe": "iCIMS Jibe",
    "radancy": "Radancy",
    "avature": "Avature",
    "attrax": "Attrax",
    "successfactors_rss": "SuccessFactors",
    "apple": "Apple",
    "meta": "Meta",
    "ibm": "IBM",
    "shopify": "Shopify",
    "tesla": "Tesla",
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
        elif ats in ("jibe", "radancy", "avature", "attrax", "successfactors_rss"):
            host = str(item.get("host") or "").strip().lower()
            if not host or not _VALID_HOST_RE.match(host):
                continue
            search_path = str(item.get("path") or "").strip()
            if search_path and not _VALID_PATH_RE.match(search_path):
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
    if ats == "apple":
        return "ats:apple/careers"
    if ats == "meta":
        return "ats:meta/careers"
    if ats == "ibm":
        return "ats:ibm/careers"
    if ats == "shopify":
        return "ats:shopify/careers"
    if ats == "tesla":
        return "ats:tesla/careers"
    if ats in ("eightfold_pcsx", "eightfold_v2"):
        return f"ats:eightfold/{entry['domain'].lower()}"
    if ats == "oracle":
        return f"ats:oracle/{entry['host'].lower()}/{entry['site']}"
    if ats in ("jibe", "radancy", "avature", "attrax", "successfactors_rss"):
        return f"ats:{ats}/{entry['host'].lower()}"
    return f"ats:{ats}/{entry['slug'].lower()}"


def ats_display_label(entry: dict[str, Any]) -> str:
    """Short human-readable source label shown in the Discord card footer."""
    return f"Direct ATS · {_ATS_DISPLAY_NAMES.get(entry['ats'].lower(), entry['ats'])}"


def is_tech_intern_role(title: str, department: str = "") -> bool:
    """True when an ATS intern/co-op posting passes the active role filter.

    With SOFTWARE_ONLY=1 (default), restricts to software-related internships
    (SWE, AI/ML, Data Eng/Science, Security, Cloud/Infra/DevOps/SRE, Embedded/
    Firmware, Compiler/GPU, Quant Dev, SDET). Set SOFTWARE_ONLY=0 to allow
    broader hardware/EE/UX/PM technical internships.
    """
    if SOFTWARE_ONLY:
        return is_software_intern_role(title, department)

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
    text = re.sub(r"^posted(?:\s+on)?\s*:?\s*", "", text, flags=re.I)
    if not text:
        return ""
    for fmt in ("%Y-%m-%d", "%B %d, %Y", "%b %d, %Y", "%d-%b-%Y", "%m/%d/%Y"):
        try:
            d = datetime.strptime(text, fmt).date()
            days = max(0, (now.date() - d).days)
            return f"{days}d"
        except ValueError:
            continue
    return ""


def _parse_rfc2822_age(pub_date: Any, now: datetime) -> str:
    if not isinstance(pub_date, str) or not pub_date.strip():
        return ""
    try:
        dt = parsedate_to_datetime(pub_date.strip())
    except (TypeError, ValueError):
        return ""
    return _age_str_from_dt(dt, now)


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
                        form_data: dict[str, Any] | None = None,
                        params: Any = None,
                        headers: dict[str, str] | None = None,
                        wd_cluster: str | None = None) -> requests.Response:
    """Execute GET/POST with one polite retry on transient network/5xx/429."""
    breaker = _ACTIVE_WD_BREAKER if wd_cluster else None
    if wd_cluster and breaker and breaker.is_tripped(wd_cluster):
        raise RateLimitError(f"Workday {wd_cluster} throttled on this runner IP")

    def _send() -> requests.Response:
        if post_body is not None:
            return session.post(url, json=post_body, headers=headers, timeout=ATS_TIMEOUT)
        if form_data is not None:
            return session.post(url, data=form_data, headers=headers, timeout=ATS_TIMEOUT)
        return session.get(url, params=params, headers=headers, timeout=ATS_TIMEOUT)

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
                    resp = _send()
            else:
                resp = _send()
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
              form_data: dict[str, Any] | None = None,
              params: Any = None,
              headers: dict[str, str] | None = None,
              wd_cluster: str | None = None) -> Any:
    resp = _request_with_retry(
        session, url, post_body=post_body, form_data=form_data,
        params=params, headers=headers, wd_cluster=wd_cluster,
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


_META_DEFAULT_DOC_ID = "40084319704492118"
_META_LSD_RE = re.compile(r'"LSD",\[\],\{"token":"([^"]+)"\}')
_META_JS_URL_RE = re.compile(
    r"https://static\.xx\.fbcdn\.net/rsrc\.php/[A-Za-z0-9._/%?=&-]+\.js(?:\?[A-Za-z0-9._/%?=&-]*)?"
)
_META_DOC_ID_RES = (
    re.compile(r'CareersJobSearchResultsDataQuery[^"]{0,40}"[^0-9]{0,80}(\d{15,20})'),
    re.compile(r'id:"(\d{15,20})"[^}]{0,120}name:"CareersJobSearchResultsDataQuery"'),
)
_SHOPIFY_JOB_HREF_RE = re.compile(r"^/careers/[^/?#]+_[0-9a-f-]{36}$", re.I)
_SFRSS_TRAILING_LOC_RE = re.compile(r"^(.*?)\s*\(([^()]*,[^()]*)\)\s*$")
_XML_DANGEROUS_RE = re.compile(r"<!(?:DOCTYPE|ENTITY)\b", re.I)


def _fetch_jibe(session: requests.Session, entry: dict[str, Any],
                now: datetime) -> list[dict[str, Any]]:
    host = entry["host"].strip().lower()
    company = entry["company"]
    api_url = f"https://{host}/api/jobs"
    data = _get_json(
        session,
        api_url,
        params={
            "keywords": "intern",
            "limit": 50,
            "sortBy": "posted_date",
            "descending": "true",
        },
    )
    jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(jobs, list):
        raise ValueError(f"unexpected Jibe payload for {host}")

    rows: list[dict[str, Any]] = []
    for item in jobs:
        if not isinstance(item, dict):
            continue
        d = item.get("data") if isinstance(item.get("data"), dict) else item
        title = str(d.get("title") or "").strip()
        if not title or not _INTERN_COOP_RE.search(title):
            continue
        raw_cats = d.get("categories")
        if isinstance(raw_cats, list):
            dept = ", ".join(
                str(c.get("name") or "").strip()
                for c in raw_cats
                if isinstance(c, dict) and c.get("name")
            )
        else:
            dept = str(d.get("category") or "").strip()
        if not is_tech_intern_role(title, dept):
            continue

        req_id = str(d.get("slug") or d.get("req_id") or "").strip()
        canonical_url = _valid_https_url(str(d.get("canonical_url") or ""))
        if req_id and re.match(r"^[A-Za-z0-9._-]+$", req_id):
            link = _valid_https_url(f"https://{host}/jobs/{req_id}")
        else:
            link = canonical_url or _valid_https_url(str(d.get("apply_url") or ""))
        if not link:
            continue

        location = str(d.get("full_location") or d.get("short_location") or "").strip()
        if not location:
            parts = [str(d.get(k) or "").strip() for k in ("city", "state", "country")]
            location = ", ".join(p for p in parts if p)
        age = _parse_iso_age(d.get("posted_date") or d.get("create_date"), now)
        rows.append(_make_raw_row(company, title, location, age, link))
    return rows


def _fetch_radancy(session: requests.Session, entry: dict[str, Any],
                   now: datetime) -> list[dict[str, Any]]:
    host = entry["host"].strip().lower()
    path = str(entry.get("path") or "/search-jobs/intern").strip()
    company = entry["company"]
    base_url = f"https://{host}"
    resp = _request_with_retry(
        session,
        f"{base_url}{path}",
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    soup = BeautifulSoup(resp.text, "html.parser")
    cards = soup.select("#search-results-list ul li")
    if not cards:
        cards = soup.select("li.job-card, li[data-job-id]")

    rows: list[dict[str, Any]] = []
    seen_links: set[str] = set()
    for card in cards:
        anchor = card.select_one("a[data-job-id], a[href*='/job/']")
        if not anchor or not anchor.get("href"):
            continue
        h2 = anchor.select_one("h2, h3") or card.select_one("h2, h3")
        title = (h2.get_text(" ", strip=True) if h2 else anchor.get_text(" ", strip=True)).strip()
        if not title or not _INTERN_COOP_RE.search(title):
            continue

        cat_el = card.select_one(".category")
        dept = str(card.get("data-category") or (cat_el.get_text(" ", strip=True) if cat_el else "")).strip()
        if not is_tech_intern_role(title, dept):
            continue

        link = _valid_https_url(urljoin(f"{base_url}/", str(anchor["href"]).strip()))
        if not link or link in seen_links:
            continue
        seen_links.add(link)

        loc_el = card.select_one(".job-location, .location")
        location = loc_el.get_text(" ", strip=True) if loc_el else ""
        date_el = card.select_one(".job-date-posted, time")
        age = _parse_date_age(date_el.get_text(" ", strip=True), now) if date_el else ""
        rows.append(_make_raw_row(company, title, location, age, link))
    return rows


def _fetch_avature(session: requests.Session, entry: dict[str, Any],
                   now: datetime) -> list[dict[str, Any]]:
    host = entry["host"].strip().lower()
    path = str(entry.get("path") or "/careers/SearchJobs/intern").strip()
    company = entry["company"]
    base_url = f"https://{host}"
    resp = _request_with_retry(
        session,
        f"{base_url}{path}",
        params={"jobRecordsPerPage": 30, "jobOffset": 0},
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    soup = BeautifulSoup(resp.text, "html.parser")
    articles = soup.select("article.article--result")

    rows: list[dict[str, Any]] = []
    seen_links: set[str] = set()
    for art in articles:
        anchor = art.select_one("h3 a[href*='JobDetail'], a[href*='JobDetail']")
        if not anchor or not anchor.get("href"):
            continue
        title = " ".join(anchor.get_text(" ", strip=True).split())
        if not title or not _INTERN_COOP_RE.search(title):
            continue
        if not is_tech_intern_role(title):
            continue

        raw_href = str(anchor["href"]).strip()
        link = _valid_https_url(urljoin(f"{base_url}/", raw_href))
        if not link or link in seen_links:
            continue
        seen_links.add(link)

        loc_el = art.select_one(".list-item-location, .list-item-city")
        location = loc_el.get_text(" ", strip=True) if loc_el else ""
        if not location:
            for sp in art.select(".article__header__text__subtitle span"):
                classes = " ".join(sp.get("class") or [])
                if any(skip in classes for skip in ("jobId", "hireType", "posted", "separator")):
                    continue
                txt = sp.get_text(" ", strip=True)
                if txt and txt not in ("•", "-", "|"):
                    location = txt
                    break

        posted_el = art.select_one(".list-item-posted")
        age = _parse_date_age(posted_el.get_text(" ", strip=True), now) if posted_el else ""
        rows.append(_make_raw_row(company, title, location, age, link))
    return rows


def _fetch_attrax(session: requests.Session, entry: dict[str, Any],
                  now: datetime) -> list[dict[str, Any]]:
    host = entry["host"].strip().lower()
    path = str(entry.get("path") or "/en/jobs/").strip()
    company = entry["company"]
    base_url = f"https://{host}"
    resp = _request_with_retry(
        session,
        f"{base_url}{path}",
        params={"search": "intern", "orderby": "date"},
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    soup = BeautifulSoup(resp.text, "html.parser")
    cards = soup.select(".card-job")

    rows: list[dict[str, Any]] = []
    seen_links: set[str] = set()
    for card in cards:
        anchor = card.select_one("h2 a[href*='/jobs/'], a[href*='/jobs/']")
        if not anchor or not anchor.get("href"):
            continue
        title = " ".join(anchor.get_text(" ", strip=True).split())
        if not title or not _INTERN_COOP_RE.search(title):
            continue

        location = ""
        dept = ""
        loc_el = card.select_one(".job-meta-location")
        if loc_el:
            location = loc_el.get_text(" ", strip=True)
        for li in card.select("li"):
            txt = " ".join(li.get_text(" ", strip=True).split())
            low = txt.lower()
            if not location and low.startswith("locations"):
                location = re.sub(r"^locations?\s*:\s*", "", txt, flags=re.I).strip()
            elif not dept and (low.startswith("teams") or low.startswith("department")):
                dept = re.sub(r"^(?:teams?|department)\s*:\s*", "", txt, flags=re.I).strip()

        if not is_tech_intern_role(title, dept):
            continue

        link = _valid_https_url(urljoin(f"{base_url}/", str(anchor["href"]).strip()))
        if not link or link in seen_links:
            continue
        seen_links.add(link)

        age = ""
        time_el = card.select_one("time")
        if time_el:
            dt_attr = str(time_el.get("datetime") or "").strip()
            age = _parse_iso_age(dt_attr, now) or _parse_date_age(dt_attr, now) or _parse_date_age(time_el.get_text(" ", strip=True), now)
        rows.append(_make_raw_row(company, title, location, age, link))
    return rows


def _fetch_successfactors_rss(session: requests.Session, entry: dict[str, Any],
                              now: datetime) -> list[dict[str, Any]]:
    host = entry["host"].strip().lower()
    path = str(entry.get("path") or "/services/rss/job/").strip()
    company = entry["company"]
    resp = _request_with_retry(
        session,
        f"https://{host}{path}",
        params={"keywords": "intern"},
        headers={"Accept": "application/rss+xml, application/xml, text/xml;q=0.9,*/*;q=0.8"},
    )
    xml_text = resp.text or ""
    if _XML_DANGEROUS_RE.search(xml_text):
        raise ValueError(f"disallowed XML declaration in SuccessFactors RSS from {host}")
    root = ET.fromstring(xml_text)

    rows: list[dict[str, Any]] = []
    for item in root.findall(".//item"):
        raw_title = " ".join((item.findtext("title") or "").split())
        if not raw_title or not _INTERN_COOP_RE.search(raw_title):
            continue
        location = ""
        title = raw_title
        m = _SFRSS_TRAILING_LOC_RE.match(raw_title)
        if m:
            title = m.group(1).strip()
            location = m.group(2).strip()
        if not title or not is_tech_intern_role(title):
            continue

        raw_link = (item.findtext("link") or "").strip()
        parsed_link = urlparse(raw_link)
        clean_link = f"{parsed_link.scheme}://{parsed_link.netloc}{parsed_link.path}" if parsed_link.scheme else ""
        link = _valid_https_url(clean_link)
        if not link:
            continue

        age = _parse_rfc2822_age(item.findtext("pubDate"), now)
        rows.append(_make_raw_row(company, title, location, age, link))
    return rows


def _fetch_apple(session: requests.Session, entry: dict[str, Any],
                 now: datetime) -> list[dict[str, Any]]:
    company = entry["company"]
    csrf_resp = _request_with_retry(
        session,
        "https://jobs.apple.com/api/v1/CSRFToken",
        headers={"Referer": "https://jobs.apple.com/en-us/search"},
    )
    csrf = csrf_resp.headers.get("x-apple-csrf-token")
    if not csrf:
        raise ValueError("missing x-apple-csrf-token from jobs.apple.com")

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Origin": "https://jobs.apple.com",
        "Referer": "https://jobs.apple.com/en-us/search",
        "x-apple-csrf-token": csrf,
    }
    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for page in range(1, 4):
        data = _get_json(
            session,
            "https://jobs.apple.com/api/v1/search",
            post_body={
                "query": "",
                "filters": {
                    "teams": [{"team": "teamsAndSubTeams-STDNT", "subTeam": "subTeam-INTRN"}],
                    "locations": ["postLocation-USA", "postLocation-CANC"],
                },
                "page": page,
                "locale": "en-us",
                "sort": "newest",
                "format": {"longDate": "MMMM D, YYYY", "mediumDate": "MMM D, YYYY"},
            },
            headers=headers,
        )
        res = data.get("res") if isinstance(data, dict) else None
        results = res.get("searchResults") if isinstance(res, dict) else None
        if not isinstance(results, list):
            if page == 1:
                raise ValueError("unexpected Apple /api/v1/search payload")
            break
        if not results:
            break

        for item in results:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("positionId") or "").strip()
            if not pid or pid in seen_ids:
                continue
            seen_ids.add(pid)
            title = str(item.get("postingTitle") or "").strip()
            if not title or not _INTERN_COOP_RE.search(title):
                continue
            team_obj = item.get("team")
            dept = str(team_obj.get("teamName") or "").strip() if isinstance(team_obj, dict) else ""
            if not is_tech_intern_role(title, dept):
                continue

            locs: list[str] = []
            for loc in (item.get("locations") or [])[:4]:
                if not isinstance(loc, dict):
                    continue
                parts = [
                    str(loc.get(k) or "").strip()
                    for k in ("city", "stateProvince", "countryName")
                ]
                loc_str = ", ".join(p for p in parts if p) or str(loc.get("name") or "").strip()
                if loc_str and loc_str not in locs:
                    locs.append(loc_str)
            location = " | ".join(locs)
            age = (
                _parse_iso_age(item.get("postDateInGMT"), now)
                or _parse_date_age(item.get("postingDate"), now)
            )
            link = f"https://jobs.apple.com/en-us/details/{quote(pid, safe='')}"
            rows.append(_make_raw_row(company, title, location, age, link))

        if len(results) < 20:
            break
    return rows


def _discover_meta_doc_id(session: requests.Session, html: str) -> str | None:
    """Fallback scanner when Meta rotates CareersJobSearchResultsDataQuery's doc_id."""
    js_urls = sorted(set(_META_JS_URL_RE.findall(html)))
    for js_url in js_urls[:25]:
        if urlparse(js_url).netloc.lower() != "static.xx.fbcdn.net":
            continue
        try:
            resp = session.get(js_url, timeout=10)
            if resp.status_code != 200 or "CareersJobSearchResultsDataQuery" not in resp.text:
                continue
            for pat in _META_DOC_ID_RES:
                m = pat.search(resp.text)
                if m:
                    return m.group(1)
        except requests.RequestException:
            continue
    return None


def _fetch_meta(session: requests.Session, entry: dict[str, Any],
                now: datetime) -> list[dict[str, Any]]:
    del now  # Meta GraphQL results carry no posting date; snapshot diff detects new IDs.
    company = entry["company"]
    page_resp = _request_with_retry(
        session,
        "https://www.metacareers.com/jobs?q=intern",
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Sec-Fetch-User": "?1",
        },
    )
    m_lsd = _META_LSD_RE.search(page_resp.text)
    if not m_lsd:
        raise ValueError("could not extract LSD token from metacareers.com")
    lsd = m_lsd.group(1)

    variables = json.dumps({
        "search_input": {
            "q": "intern",
            "divisions": [],
            "offices": [],
            "roles": [],
            "leadership_levels": [],
            "saved_jobs": [],
            "saved_searches": [],
            "sub_teams": [],
            "teams": [],
            "is_leadership": False,
            "is_remote_only": False,
            "sort_by_new": True,
            "results_per_page": None,
        }
    })
    gql_headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "X-FB-LSD": lsd,
        "X-FB-Friendly-Name": "CareersJobSearchResultsDataQuery",
        "Origin": "https://www.metacareers.com",
        "Referer": "https://www.metacareers.com/jobs?q=intern",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }

    def _query(doc_id: str) -> list[dict[str, Any]] | None:
        payload = _get_json(
            session,
            "https://www.metacareers.com/graphql",
            form_data={
                "lsd": lsd,
                "fb_api_caller_class": "RelayModern",
                "fb_api_req_friendly_name": "CareersJobSearchResultsDataQuery",
                "variables": variables,
                "doc_id": doc_id,
            },
            headers=gql_headers,
        )
        root = payload.get("data") if isinstance(payload, dict) else None
        box = root.get("job_search_with_featured_jobs_v2") if isinstance(root, dict) else None
        jobs = box.get("all_jobs") if isinstance(box, dict) else None
        return jobs if isinstance(jobs, list) else None

    all_jobs = _query(_META_DEFAULT_DOC_ID)
    if all_jobs is None:
        fresh_doc_id = _discover_meta_doc_id(session, page_resp.text)
        if not fresh_doc_id or fresh_doc_id == _META_DEFAULT_DOC_ID:
            raise ValueError("unexpected Meta GraphQL payload (doc_id may have rotated)")
        all_jobs = _query(fresh_doc_id)
        if all_jobs is None:
            raise ValueError("Meta GraphQL retry with discovered doc_id failed")

    rows: list[dict[str, Any]] = []
    for job in all_jobs:
        if not isinstance(job, dict):
            continue
        jid = str(job.get("id") or "").strip()
        title = str(job.get("title") or "").strip()
        if not jid or not title or not _INTERN_COOP_RE.search(title):
            continue
        teams = [str(x) for x in (job.get("teams") or []) if x]
        sub_teams = [str(x) for x in (job.get("sub_teams") or []) if x]
        dept = ", ".join(teams + sub_teams)
        if not is_tech_intern_role(title, dept):
            continue

        raw_locs = job.get("locations")
        locs = [str(x).strip() for x in raw_locs[:4] if x] if isinstance(raw_locs, list) else []
        location = " | ".join(locs)
        link = f"https://www.metacareers.com/jobs/{quote(jid, safe='')}"
        rows.append(_make_raw_row(company, title, location, "", link))
    return rows


def _fetch_ibm(session: requests.Session, entry: dict[str, Any],
               now: datetime) -> list[dict[str, Any]]:
    del now  # IBM search API results carry no posting timestamp; snapshot diff detects new IDs.
    company = entry["company"]
    data = _get_json(
        session,
        "https://www-api.ibm.com/search/api/v2",
        post_body={
            "appId": "careers",
            "scopes": ["careers2"],
            "query": {
                "bool": {
                    "must": [{
                        "simple_query_string": {
                            "query": "intern",
                            "fields": ["title^5", "keywords"],
                        }
                    }]
                }
            },
            "_source": [
                "title",
                "url",
                "field_keyword_05",
                "field_keyword_08",
                "field_keyword_17",
                "field_keyword_18",
                "field_keyword_19",
            ],
            "size": 100,
            "from": 0,
        },
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Origin": "https://www.ibm.com",
            "Referer": "https://www.ibm.com/careers/search",
        },
    )
    hits_obj = data.get("hits") if isinstance(data, dict) else None
    hits = hits_obj.get("hits") if isinstance(hits_obj, dict) else None
    if not isinstance(hits, list):
        raise ValueError("unexpected IBM careers search payload")

    rows: list[dict[str, Any]] = []
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        src = hit.get("_source")
        if not isinstance(src, dict):
            continue
        title = str(src.get("title") or "").strip()
        if not title or not _INTERN_COOP_RE.search(title):
            continue
        dept = str(src.get("field_keyword_08") or "").strip()
        if not is_tech_intern_role(title, dept):
            continue
        link = _valid_https_url(str(src.get("url") or ""))
        if not link:
            continue
        location = str(src.get("field_keyword_19") or src.get("field_keyword_05") or "").strip()
        rows.append(_make_raw_row(company, title, location, "", link))
    return rows


def _fetch_shopify(session: requests.Session, entry: dict[str, Any],
                   now: datetime) -> list[dict[str, Any]]:
    del now  # Shopify search cards carry no posting date; snapshot diff detects new UUIDs.
    company = entry["company"]
    resp = _request_with_retry(
        session,
        "https://www.shopify.com/careers/search",
        params={"keywords": "intern"},
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    soup = BeautifulSoup(resp.text, "html.parser")
    rows: list[dict[str, Any]] = []
    seen_links: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if not _SHOPIFY_JOB_HREF_RE.match(href):
            continue
        heading = anchor.select_one("h2, h3, h4")
        title = " ".join(
            (heading.get_text(" ", strip=True) if heading else anchor.get_text(" ", strip=True)).split()
        )
        if not title or not _INTERN_COOP_RE.search(title):
            continue
        if not is_tech_intern_role(title):
            continue
        link = _valid_https_url(f"https://www.shopify.com{href}")
        if not link or link in seen_links:
            continue
        seen_links.add(link)
        location = ""
        if heading:
            full_txt = " ".join(anchor.get_text(" ", strip=True).split())
            remainder = full_txt.replace(title, "", 1).strip(" -·|")
            if remainder and len(remainder) <= 80:
                location = remainder
        rows.append(_make_raw_row(company, title, location, "", link))
    return rows


_TESLA_STATE_URL = "https://www.tesla.com/cua-api/apps/careers/state"
# Akamai Bot Manager on tesla.com enforces a hard Chrome major-version cutoff
# (>= 143 -> HTTP 200; <= 142 -> HTTP 403). curl_cffi's `impersonate="chrome"`
# supplies Chrome's BoringSSL TLS + HTTP/2 fingerprint, while explicit
# Chrome/145+ UA & Sec-Ch-Ua headers clear the version check.
_TESLA_CHROME_MAJOR = "145"
_TESLA_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        f"AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{_TESLA_CHROME_MAJOR}.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.tesla.com/careers/search/",
    "Sec-Ch-Ua": (
        f'"Chromium";v="{_TESLA_CHROME_MAJOR}", "Not.A/Brand";v="24", '
        f'"Google Chrome";v="{_TESLA_CHROME_MAJOR}"'
    ),
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"macOS"',
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}


_ALLOWED_PROXY_SCHEMES = ("http://", "https://", "socks5://", "socks5h://")


def _tesla_proxy_config() -> dict[str, str] | None:
    raw = os.environ.get("TESLA_PROXY_URL", "").strip()
    if not raw:
        return None
    if not raw.startswith(_ALLOWED_PROXY_SCHEMES):
        raise ValueError("TESLA_PROXY_URL must start with http://, https://, socks5://, or socks5h://")
    return {"http": raw, "https": raw}


def _tesla_get_json(url: str) -> dict[str, Any]:
    """Fetch Tesla's careers state JSON using Chrome TLS/HTTP2 impersonation.

    Tesla's Akamai Bot Manager rejects HTTP/1.1 (requests) and Python OpenSSL/h2
    (httpx) with HTTP 403, while Chrome TLS+HTTP/2 via curl_cffi receives the
    entire JSON job catalogue in a single GET. Set optional TESLA_PROXY_URL to
    route this single request through a residential/ISP proxy when running on
    cloud datacenter IPs (Azure/Cloudflare) that Akamai blocks. WAF/challenge
    blocks raise RateLimitError so datacenter throttling never fails the run.
    """
    try:
        from curl_cffi import requests as cffi_requests
    except ImportError as exc:
        raise RuntimeError(
            "tesla adapter requires curl_cffi (pip install curl_cffi)"
        ) from exc

    proxies = _tesla_proxy_config()
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            kwargs: dict[str, Any] = {
                "impersonate": "chrome",
                "default_headers": False,
                "headers": _TESLA_HEADERS,
                "timeout": ATS_TIMEOUT,
            }
            if proxies is not None:
                kwargs["proxies"] = proxies
            resp = cffi_requests.get(url, **kwargs)
        except Exception as exc:
            # Redact raw exception text when a proxy is configured so proxy
            # credentials (user:pass@host) can never leak into CI logs.
            last_err = RuntimeError(f"Tesla request failed ({type(exc).__name__})") if proxies else exc
            if attempt == 0:
                time.sleep(1.5)
                continue
            raise last_err from None
        if resp.status_code in (403, 429, 503):
            raise RateLimitError(f"HTTP {resp.status_code} (Akamai WAF) for {url}")
        if resp.status_code in (500, 502, 504) and attempt == 0:
            time.sleep(1.5)
            continue
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code} for {url}")
        try:
            data = resp.json()
        except ValueError as exc:
            snippet = (resp.text or "")[:200].lower()
            if "<html" in snippet or "access denied" in snippet:
                raise RateLimitError(f"Akamai HTML challenge for {url}") from exc
            raise ValueError(f"invalid JSON from {url}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("listings"), list):
            raise ValueError("unexpected Tesla careers state payload")
        return data
    raise last_err or RuntimeError(f"failed to fetch {url}")


def parse_tesla_state(company: str, data: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse Tesla /cua-api/apps/careers/state JSON into normalized ATS rows."""
    if not isinstance(data, dict) or not isinstance(data.get("listings"), list):
        raise ValueError("unexpected Tesla careers state payload")
    lookup = data.get("lookup") if isinstance(data.get("lookup"), dict) else {}
    locations_map = lookup.get("locations") if isinstance(lookup.get("locations"), dict) else {}
    departments_map = lookup.get("departments") if isinstance(lookup.get("departments"), dict) else {}
    sites_map = lookup.get("sites") if isinstance(lookup.get("sites"), dict) else {}

    loc_to_country: dict[str, str] = {}
    for reg in data.get("geo") or []:
        if not isinstance(reg, dict):
            continue
        for site in reg.get("sites") or []:
            if not isinstance(site, dict):
                continue
            site_id = str(site.get("id") or "").strip().upper()
            if not site_id:
                continue
            cities = site.get("cities")
            if isinstance(cities, dict):
                for lids in cities.values():
                    if isinstance(lids, list):
                        for lid in lids:
                            loc_to_country[str(lid)] = site_id
            for state in site.get("states") or []:
                if not isinstance(state, dict):
                    continue
                st_cities = state.get("cities")
                if isinstance(st_cities, dict):
                    for lids in st_cities.values():
                        if isinstance(lids, list):
                            for lid in lids:
                                loc_to_country[str(lid)] = site_id

    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for job in data.get("listings") or []:
        if not isinstance(job, dict):
            continue
        jid = str(job.get("id") or "").strip()
        title = str(job.get("t") or "").strip()
        if not jid or jid in seen_ids or not title:
            continue
        if not _INTERN_COOP_RE.search(title):
            continue
        dept = str(departments_map.get(str(job.get("dp") or "")) or "").strip()
        if not is_tech_intern_role(title, dept):
            continue
        seen_ids.add(jid)

        lid = str(job.get("l") or "").strip()
        loc_label = str(locations_map.get(lid) or "").strip()
        country = loc_to_country.get(lid, "")
        low_loc = loc_label.lower()
        if country == "US":
            if "usa" not in low_loc and "united states" not in low_loc:
                location = f"{loc_label}, USA" if loc_label else "USA"
            else:
                location = loc_label
        elif country == "CA":
            if "canada" not in low_loc:
                location = f"{loc_label}, Canada" if loc_label else "Canada"
            else:
                location = loc_label
        elif country and country in sites_map:
            country_name = str(sites_map[country]).strip()
            if country_name and country_name.lower() not in low_loc:
                location = f"{loc_label}, {country_name}" if loc_label else country_name
            else:
                location = loc_label
        else:
            location = loc_label

        slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
        if slug:
            raw_link = f"https://www.tesla.com/careers/search/job/{slug}-{quote(jid, safe='')}"
        else:
            raw_link = f"https://www.tesla.com/careers/search/job/{quote(jid, safe='')}"
        link = _valid_https_url(raw_link)
        if not link:
            continue
        rows.append(_make_raw_row(company, title, location, "", link))
    return rows


def _fetch_tesla(session: requests.Session, entry: dict[str, Any],
                 now: datetime) -> list[dict[str, Any]]:
    del session, now  # Uses curl_cffi Chrome TLS/H2; state JSON has no post date.
    data = _tesla_get_json(_TESLA_STATE_URL)
    return parse_tesla_state(entry["company"], data)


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
    "jibe": _fetch_jibe,
    "radancy": _fetch_radancy,
    "avature": _fetch_avature,
    "attrax": _fetch_attrax,
    "successfactors_rss": _fetch_successfactors_rss,
    "apple": _fetch_apple,
    "meta": _fetch_meta,
    "ibm": _fetch_ibm,
    "shopify": _fetch_shopify,
    "tesla": _fetch_tesla,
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
