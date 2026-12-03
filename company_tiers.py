#!/usr/bin/env python3
"""
company_tiers.py

Benchmarks companies against Autodesk (B-tier floor) and assigns a visual
tier for Discord cards, push notifications, and daily digests.

Tiers (highest to lowest):
  S  👑  Elite (FAANG/Mag7, Quant/HFT, Frontier AI Labs, Elite Unicorns)
  A  💎  Great (clearly above Autodesk on comp, tech brand, or resume value)
  B  🔹  Solid (Autodesk level / arguable peer)
  E  ⚡  Arguable escape hatch (unlisted, non-blocklisted company that proves
         Autodesk+ level via verified pay >= $35/hr or prestige marker 🔥)

Anything unranked (None) is below the Autodesk bar and filtered out when
MIN_COMPANY_TIER is "B" (default).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

TIERS_PATH = Path(__file__).resolve().parent / "company_tiers.json"

# Rank order: lower number = higher prestige.
TIER_RANK = {"S": 0, "A": 1, "B": 2, "E": 3}

# Minimum tier threshold presets (env MIN_COMPANY_TIER).
# "B" (default) keeps S, A, B, and E (verified high-pay/notable arguables).
# "A" keeps S and A.
# "S" keeps S only.
# "all" disables filtering (still assigns visual tiers to ranked companies).
_TIER_THRESHOLDS = {
    "S": {"S"},
    "A": {"S", "A"},
    "B": {"S", "A", "B", "E"},
    "ALL": {"S", "A", "B", "E", None},
}

# Common English words or short tokens that must match the normalized company
# core EXACTLY (after stripping corporate suffixes like Inc/Corp/LLC/Labs)
# rather than prefix-matching arbitrary phrases like "Wise Foods" or "Box Lunch".
_EXACT_CORE_ONLY = frozenset({
    "ada", "ahl", "amd", "apple", "arm", "bain", "block", "bmo", "bny", "box",
    "cibc", "cinder", "citi", "clerk", "coda", "ctc", "deere", "drw", "dtcc",
    "ea", "esri", "f5", "figure", "fis", "float", "ford", "gm", "harvey",
    "hopper", "hp", "hpe", "hrt", "hsbc", "ibm", "imc", "intact", "jpl",
    "kkr", "kla", "lanl", "linear", "llnl", "loom", "lseg", "mercor", "meta",
    "mila", "miro", "modal", "nasa", "neon", "nrel", "nxp", "ornl", "oxide",
    "pega", "pika", "ptc", "qnx", "ramp", "rbc", "reka", "rtx", "sap", "sas",
    "scale", "sierra", "sig", "snap", "sofi", "square", "suno", "td", "tmx",
    "torc", "ubs", "usaa", "warp", "wing", "wise", "wix", "writer", "xtx",
    "zed", "zip", "2k",
})

# Trailing legal/geographic suffixes stripped when computing the core name.
_CORP_SUFFIX_RE = re.compile(
    r"(?:[\s,]+(?:"
    r"inc\.?|incorporated|llc|l\.l\.c\.?|ltd\.?|limited|corp\.?|corporation|"
    r"co\.?|company|companies|group|holdings?|plc|ag|gmbh|s\.a\.?|n\.v\.?|"
    r"international|global|usa|u\.s\.a\.?|u\.s\.|us|canada|north america|"
    r"americas|technologies|technology|systems|solutions|labs?|studios?|"
    r"financial|capital|partners|services|software|enterprises?|networks?|"
    r"semiconductors?|pharmaceuticals?|therapeutics?|biosciences?|"
    r"communications?|industries|motors?|automotive|robotics"
    r"))+\s*$",
    re.I,
)

# Leading emojis / symbols like "🔥NVIDIA" or "↳".
_LEAD_JUNK_RE = re.compile(r"^[^A-Za-z0-9]+")
_PAREN_RE = re.compile(r"\(([^()]+)\)")
_WS_RE = re.compile(r"\s+")

# Compensation parsers for the high-pay arguable escape hatch.
# Examples: "$55/hr", "$45 - $60/hr", "$52.50 / hour", "$8,500/mo", "$110k/yr"
_HOURLY_RE = re.compile(
    r"\$\s*(\d{2,3}(?:\.\d+)?)\s*(?:[-–—to\s]+\$?\s*(\d{2,3}(?:\.\d+)?))?\s*(?:/\s*h(?:ou)?r|per\s+h(?:ou)?r)",
    re.I,
)
_MONTHLY_RE = re.compile(
    r"\$\s*(\d{1,2},?\d{3})(?:\.\d+)?\s*(?:[-–—to\s]+\$?\s*(\d{1,2},?\d{3})(?:\.\d+)?)?\s*(?:/\s*mo(?:nth)?|per\s+month)",
    re.I,
)
_ANNUAL_RE = re.compile(
    r"\$\s*(\d{2,3})\s*k\b|\$\s*(\d{2,3},\d{3})\s*(?:/\s*y(?:ea)?r|annual|per\s+year)?",
    re.I,
)


@dataclass(frozen=True)
class CompanyTierResult:
    tier: str | None           # "S", "A", "B", "E", or None (below Autodesk)
    subtier: str | None        # e.g. "FAANG", "QUANT", "AI LAB", "ELITE", "HIGH PAY", "NOTABLE"
    label: str                 # Display banner e.g. "S-TIER · QUANT"
    emoji: str                 # Visual tier icon
    short: str                 # Short push tag e.g. "S", "A", "B", "+"
    color: int                 # Discord embed color int
    matched: str | None = None # Which alias or rule matched (for audit/debug)

    @property
    def sort_key(self) -> int:
        return TIER_RANK.get(self.tier, 99)


_DEFAULT_VISUALS = {
    "S": {"label": "S-TIER · ELITE", "emoji": "\U0001F451", "short": "S", "color": 0xF5B82E},
    "A": {"label": "A-TIER · GREAT", "emoji": "\U0001F48E", "short": "A", "color": 0x7C3AED},
    "B": {"label": "B-TIER · AUTODESK LEVEL", "emoji": "\U0001F539", "short": "B", "color": 0x2DD4BF},
    "E": {"label": "ARGUABLE · HIGH PAY", "emoji": "\u26A1", "short": "+", "color": 0xF59E0B},
}
_UNRANKED_VISUAL = CompanyTierResult(
    tier=None, subtier=None, label="UNRANKED", emoji="", short="", color=0x99AAB5
)


def _clean_text(raw: str) -> str:
    s = _LEAD_JUNK_RE.sub("", (raw or "").strip())
    s = s.replace("\u2019", "'").replace("\u2018", "'")
    s = _WS_RE.sub(" ", s).strip().lower()
    if s.startswith("the "):
        s = s[4:].strip()
    return s


def _core_variants(raw: str) -> tuple[str, str, list[str]]:
    """Return (clean_full, clean_core, paren_tokens) for matching."""
    full = _clean_text(raw)
    parens = [_clean_text(m) for m in _PAREN_RE.findall(full) if m.strip()]
    no_paren = _WS_RE.sub(" ", _PAREN_RE.sub(" ", full)).strip(" -–—·|/")
    # Also try stripping trailing corporate words iteratively
    core = no_paren
    for _ in range(3):
        stripped = _CORP_SUFFIX_RE.sub("", core).strip(" ,.-–—/")
        if not stripped or stripped == core:
            break
        core = stripped
    return full, core, parens


def parse_hourly_pay(pay_text: str) -> float | None:
    """Extract highest stated hourly-equivalent USD/CAD pay from a pay cell."""
    if not pay_text or "$" not in pay_text:
        return None
    m = _HOURLY_RE.search(pay_text)
    if m:
        vals = [float(g) for g in m.groups() if g]
        return max(vals) if vals else None
    m = _MONTHLY_RE.search(pay_text)
    if m:
        vals = [float(g.replace(",", "")) / 173.33 for g in m.groups() if g]
        return max(vals) if vals else None
    m = _ANNUAL_RE.search(pay_text)
    if m:
        if m.group(1):
            return (float(m.group(1)) * 1000.0) / 2080.0
        if m.group(2):
            return float(m.group(2).replace(",", "")) / 2080.0
    return None


class CompanyTierClassifier:
    """Loads company_tiers.json and classifies any company string."""

    def __init__(self, path: Path = TIERS_PATH):
        data = json.loads(path.read_text(encoding="utf-8"))
        self.min_tier_default = (data.get("min_tier_default") or "B").upper()
        self.high_pay_hourly_floor = float(
            os.environ.get("HIGH_PAY_HOURLY_FLOOR") or data.get("high_pay_hourly_floor", 35)
        )
        self.visuals = {**_DEFAULT_VISUALS, **(data.get("visuals") or {})}

        # Blocklist entries (exact OR leading-word match)
        self._block_exact: set[str] = set()
        self._block_prefix: list[re.Pattern] = []
        for b in data.get("blocklist") or []:
            nb = _clean_text(b)
            if not nb:
                continue
            self._block_exact.add(nb)
            if len(nb) >= 4 and nb not in {"shield", "ryan", "cox", "ey", "cai", "icf", "rsm", "bdo", "tcs", "hcl", "cvs", "ppl", "pwc"}:
                self._block_prefix.append(
                    re.compile(rf"^{re.escape(nb)}(?=$|[\s,\-–—/(&·.])")
                )

        # Build ordered lookup tables per tier: S -> A -> B
        # Exact lookup: alias -> (tier, subtier, alias)
        self._exact: dict[str, tuple[str, str | None, str]] = {}
        # Prefix lookup: list of (pattern, tier, subtier, alias), longest alias first
        prefix_items: list[tuple[int, int, str, str | None, str]] = []

        tiers_raw = data.get("tiers") or {}
        for tier_name in ("S", "A", "B"):
            tier_obj = tiers_raw.get(tier_name)
            if not tier_obj:
                continue
            if isinstance(tier_obj, dict):
                groups = list(tier_obj.items())
            else:
                groups = [(None, tier_obj)]

            for subtier, names in groups:
                for name in names:
                    alias = _clean_text(name)
                    if not alias:
                        continue
                    self._exact.setdefault(alias, (tier_name, subtier, alias))
                    # Also index core-stripped version if it stays distinctive
                    _, core_alias, _ = _core_variants(alias)
                    if core_alias and core_alias != alias and len(core_alias) >= 4 and core_alias not in _EXACT_CORE_ONLY:
                        self._exact.setdefault(core_alias, (tier_name, subtier, alias))
                    if len(alias) >= 4 and alias not in _EXACT_CORE_ONLY:
                        prefix_items.append((TIER_RANK[tier_name], -len(alias), tier_name, subtier, alias))

        # Match longest aliases first, breaking ties by higher tier (so
        # "IBM Research" [A] beats "IBM" [B], and "Google DeepMind" beats "Google").
        prefix_items.sort(key=lambda t: (t[1], t[0]))
        self._prefix: list[tuple[re.Pattern, str, str | None, str]] = [
            (re.compile(rf"^{re.escape(alias)}(?=$|[\s,\-–—/(&·.])"), tname, sub, alias)
            for _, _, tname, sub, alias in prefix_items
        ]

    def is_blocklisted(self, company: str) -> bool:
        full, core, parens = _core_variants(company)
        if not full:
            return False
        if full in self._block_exact or core in self._block_exact:
            return True
        for p in parens:
            if p in self._block_exact:
                return True
        for pat in self._block_prefix:
            if pat.search(full) or pat.search(core):
                return True
        return False

    def _make_result(self, tier: str, subtier: str | None, matched: str | None) -> CompanyTierResult:
        vis = self.visuals[tier]
        if tier == "S" and subtier:
            label = f"S-TIER · {subtier}"
        elif tier == "E" and subtier:
            label = f"ARGUABLE · {subtier}"
        else:
            label = vis["label"]
        return CompanyTierResult(
            tier=tier,
            subtier=subtier,
            label=label,
            emoji=vis["emoji"],
            short=vis["short"],
            color=int(vis["color"]),
            matched=matched,
        )

    def classify_company(
        self,
        company: str,
        pay_text: str = "",
        has_prestige_marker: bool | None = None,
    ) -> CompanyTierResult:
        """Return CompanyTierResult for a posting's company (+ optional pay cell)."""
        raw = (company or "").strip()
        if not raw:
            return _UNRANKED_VISUAL

        if has_prestige_marker is None:
            has_prestige_marker = "\U0001F525" in raw  # 🔥

        if self.is_blocklisted(raw):
            return _UNRANKED_VISUAL

        full, core, parens = _core_variants(raw)
        # Also test split on " / " or " - " (e.g. "NBCUniversal / DreamWorks",
        # "RBC - Royal Bank of Canada")
        parts = [full, core] + parens
        for sep in (" / ", " - ", " – ", " | "):
            if sep in full:
                for chunk in full.split(sep):
                    c = _clean_text(chunk)
                    if c:
                        parts.append(c)

        # 1. Exact match on full, core, parenthetical acronym, or slash/dash chunks
        best_exact = None
        for cand in parts:
            hit = self._exact.get(cand)
            if hit:
                if best_exact is None or TIER_RANK[hit[0]] < TIER_RANK[best_exact[0]]:
                    best_exact = hit
        if best_exact:
            return self._make_result(best_exact[0], best_exact[1], best_exact[2])

        # 2. Leading-anchor prefix match (longest alias first)
        for pat, tier_name, subtier, alias in self._prefix:
            if pat.search(full) or pat.search(core):
                return self._make_result(tier_name, subtier, alias)

        # 3. Escape hatch for unlisted, non-blocklisted companies:
        #    verified pay >= $35/hr OR SpeedyApply 🔥 prestige marker.
        hourly = parse_hourly_pay(pay_text)
        if hourly is not None and hourly >= self.high_pay_hourly_floor:
            return self._make_result("E", f"HIGH PAY (${hourly:.0f}/hr)", f"pay>={self.high_pay_hourly_floor:.0f}")
        if has_prestige_marker:
            return self._make_result("E", "NOTABLE", "fire-marker")

        return _UNRANKED_VISUAL


_DEFAULT_CLASSIFIER: CompanyTierClassifier | None = None


def get_classifier() -> CompanyTierClassifier:
    global _DEFAULT_CLASSIFIER
    if _DEFAULT_CLASSIFIER is None:
        _DEFAULT_CLASSIFIER = CompanyTierClassifier()
    return _DEFAULT_CLASSIFIER


def get_min_company_tier() -> str:
    raw = os.environ.get("MIN_COMPANY_TIER", "").strip().upper()
    if raw in _TIER_THRESHOLDS:
        return raw
    return get_classifier().min_tier_default


def company_meets_bar(
    company: str,
    pay_text: str = "",
    min_tier: str | None = None,
) -> bool:
    """True if this company meets MIN_COMPANY_TIER (default 'B' = Autodesk+)."""
    threshold = (min_tier or get_min_company_tier()).upper()
    allowed = _TIER_THRESHOLDS.get(threshold, _TIER_THRESHOLDS["B"])
    res = get_classifier().classify_company(company, pay_text=pay_text)
    return res.tier in allowed
