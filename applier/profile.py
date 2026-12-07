"""Applicant profile loader and job-country / prior-employment helpers."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

APPLIER_DIR = Path(__file__).resolve().parent
DEFAULT_PROFILE_PATH = APPLIER_DIR / "profile.yaml"

_CANADA_PATTERNS = re.compile(
    r"\b(canada|canadian|ontario|quebec|qu[eé]bec|british columbia|alberta|"
    r"manitoba|saskatchewan|nova scotia|toronto|ottawa|montr[eé]al|vancouver|"
    r"waterloo|calgary|edmonton|winnipeg|halifax|mississauga|markham|burnaby|"
    r"kanata|kitchener|london,\s*on)\b",
    re.IGNORECASE,
)

_USA_PATTERNS = re.compile(
    r"\b(united states|u\.s\.a?\.|usa|us only|san francisco|new york|nyc|"
    r"seattle|austin|boston|chicago|los angeles|mountain view|palo alto|"
    r"menlo park|sunnyvale|cupertino|san jose|santa clara|redmond|bellevue|"
    r"atlanta|denver|dallas|houston|miami|washington,\s*d\.?c\.?|arlington|"
    r"cambridge,\s*ma|pittsburgh|raleigh|durham|san diego|portland,\s*or|"
    r"california|texas|washington|massachusetts|illinois|virginia|new jersey|"
    r"north carolina|colorado|georgia|pennsylvania|maryland|minnesota|ohio)\b",
    re.IGNORECASE,
)

_US_STATE_CODE_RE = re.compile(
    r",\s*(AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|"
    r"MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|"
    r"WA|WV|WI|WY|DC)\b"
)

_CA_PROVINCE_CODE_RE = re.compile(
    r",\s*(ON|QC|BC|AB|MB|SK|NS|NB|NL|PE|NT|NU|YT)\b"
)


@dataclass
class WorkAuthCountry:
    authorized_to_work: bool | None = None
    require_sponsorship: bool | None = None


@dataclass
class ApplicantProfile:
    # Personal
    first_name: str = ""
    last_name: str = ""
    preferred_name: str = ""
    email: str = ""
    phone: str = ""
    pronouns: str = ""

    # Location
    city: str = ""
    state_or_province: str = ""
    postal_code: str = ""
    country: str = ""
    full_location: str = ""
    willing_to_relocate: bool | None = True

    # Links
    linkedin: str = ""
    github: str = ""
    website: str = ""
    portfolio: str = ""

    # Resume
    resume_path: Path | None = None
    resume_raw: str = ""

    # Education
    school: str = ""
    degree: str = ""
    major: str = ""
    gpa: str = ""
    gpa_scale: str = "4.0"
    start_month: str = ""
    start_year: str = ""
    graduation_month: str = ""
    graduation_year: str = ""
    currently_enrolled: bool | None = True
    coop_program: bool | None = True
    class_standing: str = ""

    # Experience
    current_company: str = ""
    current_title: str = ""
    years_experience: str = ""
    past_companies: list[str] = field(default_factory=list)

    # Availability
    target_term: str = ""
    earliest_start_date: str = ""
    available_duration: str = ""

    # Work auth
    work_auth_canada: WorkAuthCountry = field(default_factory=WorkAuthCountry)
    work_auth_usa: WorkAuthCountry = field(default_factory=WorkAuthCountry)

    # Defaults
    how_did_you_hear: str = "Job Board"
    over_18: bool | None = True
    accept_privacy_consent: bool = True

    # EEO
    eeo_gender: str = "Decline to self-identify"
    eeo_hispanic_latino: str = "Decline to self-identify"
    eeo_race: str = "Decline to self-identify"
    eeo_veteran: str = "I don't wish to answer"
    eeo_disability: str = "I do not want to answer"

    # Custom overrides
    custom_answers: dict[str, str] = field(default_factory=dict)

    @property
    def full_name(self) -> str:
        return " ".join(p for p in (self.first_name, self.last_name) if p).strip()

    @property
    def graduation_display(self) -> str:
        return " ".join(p for p in (self.graduation_month, self.graduation_year) if p).strip()

    def has_worked_at(self, company_name: str) -> bool:
        if not company_name:
            return False
        norm_target = _norm_company(company_name)
        if not norm_target:
            return False
        candidates = list(self.past_companies)
        if self.current_company:
            candidates.append(self.current_company)
        for c in candidates:
            norm_c = _norm_company(c)
            if norm_c and (norm_c == norm_target or norm_c in norm_target or norm_target in norm_c):
                return True
        return False

    def auth_for_country(self, country_key: str | None) -> WorkAuthCountry | None:
        if country_key == "canada":
            return self.work_auth_canada
        if country_key == "usa":
            return self.work_auth_usa
        return None

    def warnings(self) -> list[str]:
        """Return setup warnings for missing/placeholder fields."""
        msgs: list[str] = []
        if not self.first_name or not self.last_name:
            msgs.append("personal.first_name / last_name is missing")
        if not self.email or "example.com" in self.email:
            msgs.append("personal.email is missing or still a placeholder")
        if not self.phone or "555-000" in self.phone:
            msgs.append("personal.phone is missing (phone inputs will be left for manual fill)")
        if not self.resume_path or not self.resume_path.is_file():
            msgs.append(f"resume_pdf not found ({self.resume_raw or 'unset'})")
        if self.work_auth_usa.authorized_to_work is None or self.work_auth_usa.require_sponsorship is None:
            msgs.append("work_authorization.usa has unset values (US work-auth questions will pause for manual review)")
        if self.work_auth_canada.authorized_to_work is None or self.work_auth_canada.require_sponsorship is None:
            msgs.append("work_authorization.canada has unset values (Canada work-auth questions will pause for manual review)")
        return msgs


def _norm_company(name: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).strip()
    cleaned = re.sub(r"\b(inc|corp|corporation|llc|ltd|limited|technologies|technology|co)\b", "", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _as_str(val: Any, default: str = "") -> str:
    if val is None:
        return default
    return str(val).strip()


def _as_opt_bool(val: Any) -> bool | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("true", "yes", "1", "y"):
        return True
    if s in ("false", "no", "0", "n"):
        return False
    return None


def resolve_profile_path(explicit: str | Path | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_path = os.environ.get("APPLIER_PROFILE_PATH", "").strip()
    if env_path:
        p = Path(env_path).expanduser()
        return p.resolve() if p.is_absolute() else (APPLIER_DIR / p).resolve()
    return DEFAULT_PROFILE_PATH


def load_profile(path: str | Path | None = None) -> ApplicantProfile:
    """Load and validate applicant profile YAML using yaml.safe_load."""
    profile_path = resolve_profile_path(path)
    if not profile_path.is_file():
        raise FileNotFoundError(
            f"Applicant profile not found at {profile_path}. "
            f"Copy {APPLIER_DIR / 'profile.example.yaml'} to {DEFAULT_PROFILE_PATH} and fill in your details."
        )

    with open(profile_path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}

    if not isinstance(data, dict):
        raise ValueError(f"Invalid profile YAML in {profile_path}: expected a mapping.")

    personal = data.get("personal") or {}
    location = data.get("location") or {}
    links = data.get("links") or {}
    edu = data.get("education") or {}
    exp = data.get("experience") or {}
    avail = data.get("availability") or {}
    wa = data.get("work_authorization") or {}
    defaults = data.get("defaults") or {}
    eeo = data.get("eeo") or {}
    custom = data.get("custom_answers") or {}

    resume_raw = _as_str(data.get("resume_pdf"))
    resume_path: Path | None = None
    if resume_raw:
        rp = Path(resume_raw).expanduser()
        resolved = rp.resolve() if rp.is_absolute() else (profile_path.parent / rp).resolve()
        if resolved.is_file() and resolved.suffix.lower() == ".pdf":
            resume_path = resolved

    city = _as_str(location.get("city"))
    state = _as_str(location.get("state_or_province"))
    country = _as_str(location.get("country"))
    full_loc = _as_str(location.get("full_location")) or ", ".join(p for p in (city, state, country) if p)

    website = _as_str(links.get("website"))
    portfolio = _as_str(links.get("portfolio")) or website

    past_raw = exp.get("past_companies") or []
    past_companies = [str(c).strip() for c in past_raw if str(c).strip()] if isinstance(past_raw, list) else []

    wa_ca = wa.get("canada") or {}
    wa_us = wa.get("usa") or {}

    custom_answers = {
        str(k).strip().lower(): str(v).strip()
        for k, v in custom.items()
        if str(k).strip() and v is not None and str(v).strip()
    } if isinstance(custom, dict) else {}

    return ApplicantProfile(
        first_name=_as_str(personal.get("first_name")),
        last_name=_as_str(personal.get("last_name")),
        preferred_name=_as_str(personal.get("preferred_name")) or _as_str(personal.get("first_name")),
        email=_as_str(personal.get("email")),
        phone=_as_str(personal.get("phone")),
        pronouns=_as_str(personal.get("pronouns")),
        city=city,
        state_or_province=state,
        postal_code=_as_str(location.get("postal_code")),
        country=country,
        full_location=full_loc,
        willing_to_relocate=_as_opt_bool(location.get("willing_to_relocate")),
        linkedin=_as_str(links.get("linkedin")),
        github=_as_str(links.get("github")),
        website=website,
        portfolio=portfolio,
        resume_path=resume_path,
        resume_raw=resume_raw,
        school=_as_str(edu.get("school")),
        degree=_as_str(edu.get("degree")),
        major=_as_str(edu.get("major")),
        gpa=_as_str(edu.get("gpa")),
        gpa_scale=_as_str(edu.get("gpa_scale"), "4.0"),
        start_month=_as_str(edu.get("start_month")),
        start_year=_as_str(edu.get("start_year")),
        graduation_month=_as_str(edu.get("graduation_month")),
        graduation_year=_as_str(edu.get("graduation_year")),
        currently_enrolled=_as_opt_bool(edu.get("currently_enrolled")),
        coop_program=_as_opt_bool(edu.get("coop_program")),
        class_standing=_as_str(edu.get("class_standing")),
        current_company=_as_str(exp.get("current_company")),
        current_title=_as_str(exp.get("current_title")),
        years_experience=_as_str(exp.get("years_experience")),
        past_companies=past_companies,
        target_term=_as_str(avail.get("target_term")),
        earliest_start_date=_as_str(avail.get("earliest_start_date")),
        available_duration=_as_str(avail.get("available_duration")),
        work_auth_canada=WorkAuthCountry(
            authorized_to_work=_as_opt_bool(wa_ca.get("authorized_to_work")),
            require_sponsorship=_as_opt_bool(wa_ca.get("require_sponsorship")),
        ),
        work_auth_usa=WorkAuthCountry(
            authorized_to_work=_as_opt_bool(wa_us.get("authorized_to_work")),
            require_sponsorship=_as_opt_bool(wa_us.get("require_sponsorship")),
        ),
        how_did_you_hear=_as_str(defaults.get("how_did_you_hear"), "Job Board"),
        over_18=_as_opt_bool(defaults.get("over_18")),
        accept_privacy_consent=bool(defaults.get("accept_privacy_consent", True)),
        eeo_gender=_as_str(eeo.get("gender"), "Decline to self-identify"),
        eeo_hispanic_latino=_as_str(eeo.get("hispanic_latino"), "Decline to self-identify"),
        eeo_race=_as_str(eeo.get("race"), "Decline to self-identify"),
        eeo_veteran=_as_str(eeo.get("veteran"), "I don't wish to answer"),
        eeo_disability=_as_str(eeo.get("disability"), "I do not want to answer"),
        custom_answers=custom_answers,
    )


def detect_job_country(location: str = "", title: str = "", tags: list[str] | None = None) -> str | None:
    """Infer 'usa' or 'canada' from job location/title/tags.

    Returns None when neither or BOTH countries match so work-authorization
    questions safely pause for review instead of guessing.
    """
    tag_text = " ".join(tags or [])
    has_ca = False
    has_us = False

    if "🇨🇦" in tag_text or "canada" in tag_text.lower():
        has_ca = True
    if "🇺🇸" in tag_text or "usa" in tag_text.lower():
        has_us = True

    for text in (location or "", title or ""):
        if _CANADA_PATTERNS.search(text) or _CA_PROVINCE_CODE_RE.search(text):
            has_ca = True
        if _USA_PATTERNS.search(text) or _US_STATE_CODE_RE.search(text):
            has_us = True

    if has_ca and not has_us:
        return "canada"
    if has_us and not has_ca:
        return "usa"
    return None
