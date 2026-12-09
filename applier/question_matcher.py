"""Deterministic ATS question classifier and dropdown option matcher.

Maps form field labels + types to exact values from ApplicantProfile, and
explicitly flags open-ended essays, citizenship/ITAR questions, or unconfigured
work-authorization questions as `needs_review=True` rather than guessing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .profile import ApplicantProfile

_MONTH_NUM = {
    "january": "01", "jan": "01",
    "february": "02", "feb": "02",
    "march": "03", "mar": "03",
    "april": "04", "apr": "04",
    "may": "05",
    "june": "06", "jun": "06",
    "july": "07", "jul": "07",
    "august": "08", "aug": "08",
    "september": "09", "sep": "09", "sept": "09",
    "october": "10", "oct": "10",
    "november": "11", "nov": "11",
    "december": "12", "dec": "12",
}

_DECLINE_TOKENS = (
    "decline to self",
    "decline to answer",
    "decline to identify",
    "decline",
    "prefer not to",
    "do not wish to",
    "don't wish to",
    "do not want to",
    "don't want to",
    "choose not to",
    "i do not wish",
    "i don't wish",
    "not wish to answer",
)

_ESSAY_RE = re.compile(
    r"(why\s+(do\s+you\s+want|are\s+you\s+interested|would\s+you\s+like|this\s+role|join)|"
    r"what\s+(excites|interests|motivates|draws)\s+you|"
    r"tell\s+us\s+(about|why|more)|"
    r"describe\s+(a\s+|your\s+|an\s+)|"
    r"share\s+(a\s+|an\s+|your\s+)(project|example|experience|story)|"
    r"proudest|most\s+challenging|technical\s+challenge|"
    r"cover\s+letter|additional\s+information|anything\s+else\s+you)",
    re.IGNORECASE,
)

_CITIZENSHIP_EXPORT_RE = re.compile(
    r"(export\s+control|\bitar\b|\bear\b|security\s+clearance|secret\s+clearance|"
    r"u\.?s\.?\s+citizen|united\s+states\s+citizen|permanent\s+resident|green\s+card|"
    r"protected\s+individual|u\.?s\.?\s+person|dual\s+citizen|country\s+of\s+citizenship|"
    r"citizenship\s+status)",
    re.IGNORECASE,
)

_SPONSORSHIP_RE = re.compile(
    r"(sponsor|sponsorship|visa\s+status|require\s+.*visa|need\s+.*visa|"
    r"immigration\s+sponsorship|\bh-?1b\b|\bj-?1\b|\btn\s+visa\b)",
    re.IGNORECASE,
)

_WORK_AUTH_RE = re.compile(
    r"(legally\s+authorized|authorized\s+to\s+work|eligible\s+to\s+work|"
    r"right\s+to\s+work|legally\s+permitted\s+to\s+work|work\s+authorization|"
    r"legally\s+eligible\s+to\s+work|lawfully\s+authorized)",
    re.IGNORECASE,
)

# Match geographic State/Province field labels without false-matching the
# English verb "state" (e.g. "Please state your availability").
_STATE_PROVINCE_LABEL_RE = re.compile(
    r"^(?:current\s+|home\s+|mailing\s+|address\s+|your\s+|us\s+)?state"
    r"(?:\s*/\s*(?:province|region|territory)|\s+or\s+(?:province|region|territory))*$",
    re.IGNORECASE,
)
_STATE_PROVINCE_PHRASE_RE = re.compile(
    r"\b(?:province|state\s*/\s*(?:province|region|territory)|"
    r"state\s+or\s+(?:province|region|territory)|"
    r"state\s+of\s+residence|home\s+state|current\s+state|"
    r"mailing\s+state|residence\s+state|which\s+state|what\s+state)\b",
    re.IGNORECASE,
)

_REVERSE_MATCH_STOPWORDS = frozenset({
    "the", "and", "for", "not", "yes", "all", "any", "one", "per", "out",
    "other", "none",
})


@dataclass
class JobMeta:
    url: str
    ats: str
    company: str = ""
    role: str = ""
    location: str = ""
    country: str | None = None  # "usa" | "canada" | None


@dataclass
class AnswerDecision:
    value: str | bool | None = None
    needs_review: bool = False
    reason: str = ""
    kind: str = ""  # semantic tag e.g. "first_name", "work_auth", "eeo", "essay"


def normalize_label(label: str) -> str:
    text = (label or "").replace("\xa0", " ").replace("\n", " ").strip()
    # Remove trailing required markers like " *", " ✱", or "(required)"
    text = re.sub(r"\s*[*✱∗]+\s*$", "", text)
    text = re.sub(r"\(\s*(required|optional)\s*\)", "", text, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", text).strip()


def _bool_str(val: bool) -> str:
    return "Yes" if val else "No"


def _question_country(low: str, job: JobMeta) -> str | None:
    has_us = bool(re.search(r"\b(united\s+states|u\.s\.a?\.|usa|the\s+u\.s\.)\b", low))
    has_ca = bool(re.search(r"\b(canada|canadian)\b", low))
    if has_us and not has_ca:
        return "usa"
    if has_ca and not has_us:
        return "canada"
    if has_us and has_ca:
        return None
    return job.country


def decide_answer(
    label: str,
    profile: ApplicantProfile,
    job: JobMeta,
    *,
    field_type: str = "text",
    required: bool = False,
    name_attr: str = "",
) -> AnswerDecision:
    """Decide what value (if any) to fill for a form field."""
    clean = normalize_label(label)
    low = clean.lower()
    attr_low = (name_attr or "").lower()

    # 1. Explicit user custom overrides (checked first so user can customize anything)
    for substr, ans in profile.custom_answers.items():
        if substr and substr in low:
            return AnswerDecision(value=ans, reason="Matched custom_answers", kind="custom")

    # 2. Never auto-fill open-ended essays or cover letters (even if they mention including a link)
    if _ESSAY_RE.search(low) and field_type != "url":
        if required:
            return AnswerDecision(
                value=None,
                needs_review=True,
                reason="Open-ended question — write or review manually",
                kind="essay",
            )
        return AnswerDecision(value=None, needs_review=False, reason="Optional open-ended field", kind="essay")

    # 3. Citizenship / Export Control / Security Clearance — never guess!
    if _CITIZENSHIP_EXPORT_RE.search(low):
        return AnswerDecision(
            value=None,
            needs_review=required,
            reason="Citizenship / export-control question — verify manually",
            kind="citizenship",
        )

    # 4. Sponsorship & Work Authorization (country-aware, never guesses if unset/ambiguous)
    if _SPONSORSHIP_RE.search(low):
        c = _question_country(low, job)
        auth = profile.auth_for_country(c)
        if auth is None or auth.require_sponsorship is None:
            return AnswerDecision(
                value=None,
                needs_review=required or True,
                reason=f"Sponsorship question ({c or 'ambiguous country'}) — configure in profile.yaml or select manually",
                kind="sponsorship",
            )
        return AnswerDecision(
            value=_bool_str(auth.require_sponsorship),
            reason=f"Sponsorship ({c})",
            kind="sponsorship",
        )

    if _WORK_AUTH_RE.search(low):
        c = _question_country(low, job)
        auth = profile.auth_for_country(c)
        if auth is None or auth.authorized_to_work is None:
            return AnswerDecision(
                value=None,
                needs_review=required or True,
                reason=f"Work authorization ({c or 'ambiguous country'}) — configure in profile.yaml or select manually",
                kind="work_auth",
            )
        return AnswerDecision(
            value=_bool_str(auth.authorized_to_work),
            reason=f"Work authorization ({c})",
            kind="work_auth",
        )

    # 5. EEO / Voluntary Self-Identification
    if re.search(r"\b(hispanic|latino|latina|latinx)\b", low):
        return AnswerDecision(value=profile.eeo_hispanic_latino, reason="EEO Hispanic/Latino", kind="eeo")
    if re.search(r"\b(gender|sex)\b", low) and "pronoun" not in low:
        return AnswerDecision(value=profile.eeo_gender, reason="EEO Gender", kind="eeo")
    if re.search(r"\b(race|ethnicity|ethnic)\b", low):
        return AnswerDecision(value=profile.eeo_race, reason="EEO Race/Ethnicity", kind="eeo")
    if re.search(r"\b(veteran|military\s+status|protected\s+veteran)\b", low):
        return AnswerDecision(value=profile.eeo_veteran, reason="EEO Veteran", kind="eeo")
    if re.search(r"\b(disability|disabled|handicap)\b", low):
        return AnswerDecision(value=profile.eeo_disability, reason="EEO Disability", kind="eeo")
    if re.search(r"\b(sexual\s+orientation|lgbtq|transgender)\b", low):
        return AnswerDecision(value="Decline to self-identify", reason="EEO Sexual Orientation", kind="eeo")

    # 6. Prior Employment & Referrals (checked before Links so prompts like
    #    "How did you hear about us? (LinkedIn, Website, Referral)" never get
    #    filled with the applicant's personal LinkedIn/website URL)
    if re.search(r"(previously\s+(worked|employed|interned)|former\s+employee|ever\s+(worked|been\s+employed)|currently\s+employed\s+by)", low):
        worked = profile.has_worked_at(job.company)
        return AnswerDecision(value=_bool_str(worked), reason=f"Prior employment at {job.company or 'company'}", kind="prior_employment")
    if re.search(r"(how\s+did\s+you\s+hear|where\s+did\s+you\s+(hear|learn|find)|referral\s+source|how\s+you\s+heard)", low):
        return AnswerDecision(value=profile.how_did_you_hear or "Job Board", kind="source")
    if re.search(r"(referred\s+by|name\s+of\s+.*referr|employee\s+referral)", low):
        if field_type in ("radio", "boolean", "select", "combobox") and re.search(r"\b(were\s+you|have\s+you\s+been|did\s+someone)\b", low):
            return AnswerDecision(value="No", kind="referred_bool")
        return AnswerDecision(value=None, needs_review=required, reason="Referral name (leave blank if none)", kind="referral")
    if re.search(
        r"(do\s+you\s+know\s+anyone\s+who\s+works|know\s+anyone\s+(currently\s+)?(working|employed)|"
        r"relatives?\s+(currently\s+)?(working|employed)|family\s+members?\s+(working|employed))",
        low,
    ):
        return AnswerDecision(value="No", reason="Default: No (override in custom_answers if you know someone)", kind="know_anyone")

    # 7. Links (text/url inputs only, checked before generic name/website patterns)
    if field_type not in ("radio", "boolean", "select", "combobox", "checkbox"):
        if "linkedin" in low or "linkedin" in attr_low:
            return AnswerDecision(value=profile.linkedin or None, needs_review=required and not profile.linkedin, kind="linkedin")
        if "github" in low or "gitlab" in low or "github" in attr_low:
            return AnswerDecision(value=profile.github or None, needs_review=required and not profile.github, kind="github")
        if re.search(r"\b(portfolio|personal\s+website|personal\s+site|website|homepage)\b", low) or "portfolio" in attr_low:
            val = profile.portfolio or profile.website or None
            return AnswerDecision(value=val, needs_review=required and not val, kind="website")
        if re.search(r"\b(twitter|x\s+profile|dribbble|behance|kaggle|scholar|stackoverflow)\b", low):
            return AnswerDecision(value=None, needs_review=required, reason="Optional social link", kind="other_link")

    # 8. Core Personal Identity
    if re.search(r"\b(preferred\s+first\s+name|preferred\s+name|nickname)\b", low):
        return AnswerDecision(value=profile.preferred_name or profile.first_name or None, kind="preferred_name")
    if re.search(r"\b(first\s+name|given\s+name)\b", low) or attr_low == "first_name":
        return AnswerDecision(value=profile.first_name or None, needs_review=required and not profile.first_name, kind="first_name")
    if re.search(r"\b(last\s+name|family\s+name|surname)\b", low) or attr_low == "last_name":
        return AnswerDecision(value=profile.last_name or None, needs_review=required and not profile.last_name, kind="last_name")
    if "pronoun" in low:
        return AnswerDecision(value=profile.pronouns or None, needs_review=required and not profile.pronouns, kind="pronouns")
    if re.search(r"\b(email|e-mail)\b", low) or attr_low == "email":
        return AnswerDecision(value=profile.email or None, needs_review=required and not profile.email, kind="email")
    if re.search(r"\b(phone|mobile|telephone|cell)\b", low) or attr_low == "phone":
        if not profile.phone or "555-000" in profile.phone:
            return AnswerDecision(value=None, needs_review=required, reason="Add personal.phone in applier/profile.yaml", kind="phone")
        return AnswerDecision(value=profile.phone, kind="phone")

    # Full name (avoid matching "company name", "school name", "referrer name", "manager name")
    if (
        re.search(r"\b(full\s+name|legal\s+name|your\s+name|candidate\s+name)\b", low)
        or low == "name"
        or attr_low in ("name", "_systemfield_name")
    ) and not re.search(r"\b(company|employer|school|university|college|referr|employee|manager|project)\b", low):
        return AnswerDecision(value=profile.full_name or None, needs_review=required and not profile.full_name, kind="full_name")

    # 9. Education
    if re.search(r"\b(school|university|college|institution|alma\s+mater)\b", low) and "high school" not in low:
        return AnswerDecision(value=profile.school or None, needs_review=required and not profile.school, kind="school")
    if re.search(r"\b(degree|education\s+level|highest\s+level\s+of\s+education|current\s+degree)\b", low):
        return AnswerDecision(value=profile.degree or None, needs_review=required and not profile.degree, kind="degree")
    if re.search(r"\b(major|discipline|field\s+of\s+study|area\s+of\s+study|concentration|academic\s+program)\b", low):
        return AnswerDecision(value=profile.major or None, needs_review=required and not profile.major, kind="major")
    if re.search(r"\b(gpa|cgpa|grade\s+point)\b", low):
        return AnswerDecision(value=profile.gpa or None, needs_review=required and not profile.gpa, kind="gpa")

    if re.search(r"(graduation|grad\s+date|graduating|class\s+of|expected\s+completion|degree\s+completion)", low):
        if "month" in low:
            return AnswerDecision(value=profile.graduation_month or None, kind="grad_month")
        if "year" in low or "class of" in low or field_type == "number":
            return AnswerDecision(value=profile.graduation_year or None, kind="grad_year")
        if field_type == "date" and profile.graduation_year:
            m = _MONTH_NUM.get(profile.graduation_month.lower(), "12")
            return AnswerDecision(value=f"{profile.graduation_year}-{m}-01", kind="grad_date")
        return AnswerDecision(value=profile.graduation_display or profile.graduation_year or None, kind="grad_date")

    if re.search(r"\b(currently\s+enrolled|enrolled\s+in\s+(a|an)|pursuing\s+(a|an)|returning\s+to\s+school|full[- ]time\s+student)\b", low):
        if profile.currently_enrolled is not None:
            return AnswerDecision(value=_bool_str(profile.currently_enrolled), kind="currently_enrolled")
    if re.search(r"\b(co-?op\s+program|enrolled\s+in\s+.*co-?op)\b", low):
        if profile.coop_program is not None:
            return AnswerDecision(value=_bool_str(profile.coop_program), kind="coop_program")
    if re.search(r"\b(class\s+standing|year\s+in\s+school|current\s+academic\s+year|grade\s+level|student\s+status)\b", low):
        return AnswerDecision(value=profile.class_standing or None, needs_review=required and not profile.class_standing, kind="class_standing")

    # 10. Current Employment / Experience
    if re.search(
        r"\b(current\s+company|current\s+employer|present\s+employer|"
        r"present\s+or\s+last\s+employer|current\s+or\s+last\s+employer|"
        r"most\s+recent\s+employer|current\s+organization)\b",
        low,
    ) or attr_low == "org":
        return AnswerDecision(value=profile.current_company or None, kind="current_company")
    if re.search(r"\b(current\s+title|current\s+role|current\s+position|job\s+title)\b", low):
        return AnswerDecision(value=profile.current_title or None, kind="current_title")
    if re.search(r"\b(years\s+of\s+.*experience|how\s+many\s+years)\b", low):
        return AnswerDecision(value=profile.years_experience or None, needs_review=required and not profile.years_experience, kind="years_exp")

    # 11. Availability & Relocation
    if re.search(r"\b(relocat|in[- ]person|on[- ]site|hybrid|commut)\b", low) and field_type in ("radio", "boolean", "select", "combobox"):
        if profile.willing_to_relocate is not None:
            return AnswerDecision(value=_bool_str(profile.willing_to_relocate), kind="relocate")
    if re.search(r"\b(which\s+term|internship\s+term|preferred\s+term|desired\s+term|season|cohort)\b", low):
        return AnswerDecision(value=profile.target_term or None, needs_review=required and not profile.target_term, kind="target_term")
    if re.search(r"\b(earliest\s+start|available\s+start|start\s+date|when\s+can\s+you\s+start|availability\s+date)\b", low) and "education" not in low:
        return AnswerDecision(value=profile.earliest_start_date or None, needs_review=required and not profile.earliest_start_date, kind="start_date")
    if re.search(r"\b(duration|how\s+many\s+weeks|internship\s+length|length\s+of\s+availability)\b", low):
        return AnswerDecision(value=profile.available_duration or None, needs_review=required and not profile.available_duration, kind="duration")

    # 12. Location fields
    if re.search(r"\b(postal\s+code|zip\s+code|zip/postal)\b", low):
        return AnswerDecision(value=profile.postal_code or None, needs_review=required and not profile.postal_code, kind="postal_code")
    if re.search(r"\b(country\s+of\s+residence|current\s+country)\b", low) or low == "country":
        return AnswerDecision(value=profile.country or None, needs_review=required and not profile.country, kind="country")
    if (
        re.search(r"\bcity\b", low)
        and re.search(r"\b(state|province)\b", low)
        and "relocat" not in low
        and field_type != "boolean"
    ):
        city_state = ", ".join(p for p in (profile.city, profile.state_or_province) if p) or profile.full_location
        return AnswerDecision(value=city_state or None, needs_review=required and not city_state, kind="location")
    if (
        field_type != "boolean"
        and "united states" not in low
        and not re.search(r"\b(relocat|willing)\b", low)
        and (
            _STATE_PROVINCE_LABEL_RE.match(low)
            or _STATE_PROVINCE_PHRASE_RE.search(low)
            or attr_low in ("state", "province", "state_province", "address_state")
        )
    ):
        return AnswerDecision(value=profile.state_or_province or None, needs_review=required and not profile.state_or_province, kind="state")
    if re.search(r"\b(city|current\s+city)\b", low) and "relocat" not in low:
        return AnswerDecision(value=profile.city or None, needs_review=required and not profile.city, kind="city")
    if (
        re.search(r"\b(location|where\s+are\s+you\s+(located|based)|current\s+location)\b", low)
        or attr_low in ("location", "_systemfield_location", "candidate-location")
    ) and not re.search(
        r"\b(preferred\s+(?:work\s+|office\s+)?location|office\s+location|work\s+location\s+preference|desired\s+location|which\s+location|relocat)\b",
        low,
    ):
        return AnswerDecision(value=profile.full_location or None, needs_review=required and not profile.full_location, kind="location")

    # 13. Age & Privacy / Consent checkboxes
    if re.search(r"\b(at\s+least\s+18|18\s+years|over\s+18|legal\s+age)\b", low):
        if profile.over_18 is not None:
            return AnswerDecision(value=_bool_str(profile.over_18), kind="over_18")
    if re.search(
        r"\b(privacy\s+(notice|policy)|applicant\s+privacy|candidate\s+privacy|"
        r"acknowledge\s+receipt|data\s+protection|candidate\s+notice)\b",
        low,
    ) and not re.search(r"\b(sms|text\s+message|marketing|newsletter|promotional)\b", low):
        if profile.accept_privacy_consent:
            if field_type == "checkbox":
                return AnswerDecision(value=True, reason="Privacy/application consent", kind="consent")
            if field_type in ("combobox", "select", "radio", "boolean"):
                return AnswerDecision(value="I acknowledge", reason="Privacy notice acknowledgment", kind="consent")
    if field_type == "checkbox" and re.search(
        r"\b(privacy|consent|acknowledge|terms|gdpr|certify|agree|confirm|data\s+protection|candidate\s+notice)\b",
        low,
    ) and not re.search(r"\b(sms|text\s+message|marketing|newsletter|promotional)\b", low):
        if profile.accept_privacy_consent:
            return AnswerDecision(value=True, reason="Privacy/application consent", kind="consent")

    # 14. Unknown question -> NEVER guess; flag if required!
    return AnswerDecision(
        value=None,
        needs_review=required,
        reason="Custom question — review manually" if required else "Optional custom question",
        kind="unknown",
    )


def _norm_opt(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _contains_phrase(haystack_norm: str, needle_norm: str) -> bool:
    """Whole-token phrase containment on `_norm_opt()` strings."""
    if not haystack_norm or not needle_norm:
        return False
    return f" {needle_norm} " in f" {haystack_norm} "


def match_best_option(desired: str, options: list[str]) -> str | None:
    """Pick the best matching option label from a dropdown / radio group.

    Returns the exact option string from `options`, or None if no confident match.
    """
    if not desired or not options:
        return None
    desired_clean = desired.strip()
    desired_low = desired_clean.lower()
    desired_norm = _norm_opt(desired_clean)

    # Filter out blank/placeholder options like "Select...", "--", "Choose..."
    valid = [
        o for o in options
        if o and o.strip() and not re.match(r"^(-+|select(\s+one|\s+an\s+option|\.\.\.)?|choose(\s+one|\.\.\.)?|please\s+select)$", o.strip(), re.IGNORECASE)
    ]
    if not valid:
        return None

    # 1. Exact case-insensitive match
    for opt in valid:
        if opt.strip().lower() == desired_low:
            return opt

    # 2. Normalized exact match
    for opt in valid:
        if _norm_opt(opt) == desired_norm:
            return opt

    # 3. Decline / opt-out EEO family
    if any(tok in desired_low for tok in _DECLINE_TOKENS):
        for opt in valid:
            ol = opt.lower()
            if any(tok in ol for tok in _DECLINE_TOKENS):
                return opt

    # 3b. Privacy / acknowledgment consent options
    if desired_low in ("i acknowledge", "acknowledge", "i agree", "accept"):
        for pat in ("acknowledge", "i agree", "agree", "accept", "confirm", "understand", "yes"):
            for opt in valid:
                if pat in opt.lower():
                    return opt

    # 4. Strict Yes / No matching
    if desired_low in ("yes", "true"):
        for opt in valid:
            ol = _norm_opt(opt)
            if ol == "yes" or ol.startswith("yes "):
                return opt
        return None
    if desired_low in ("no", "false"):
        for opt in valid:
            ol = _norm_opt(opt)
            if ol == "no" or ol.startswith("no "):
                return opt
        return None

    # 5. Degree synonyms
    if "bachelor" in desired_low or desired_low in ("bs", "ba", "basc", "bsc", "beng"):
        degree_patterns = (
            "bachelor of applied science", "b.a.sc", "basc",
            "bachelor's", "bachelors", "bachelor", "b.s.", "b.sc", "bs/ba", "undergraduate",
        )
        for pat in degree_patterns:
            for opt in valid:
                if pat in opt.lower():
                    return opt

    # 6. Major / Discipline synonyms
    if "software engineering" in desired_low:
        for pat in (
            "software engineering",
            "computer and software",
            "computer science",
            "computer engineering",
            "engineering",
        ):
            for opt in valid:
                if pat in opt.lower():
                    return opt

    # 7. Referral source synonyms
    if desired_low in ("job board", "online job board", "company website", "linkedin", "github"):
        for pat in (desired_low, "job board", "online", "github", "linkedin", "career", "website", "other"):
            for opt in valid:
                if pat in opt.lower():
                    return opt

    # 8. Month matching ("December" <-> "Dec" <-> "12")
    if desired_low in _MONTH_NUM:
        m_num = _MONTH_NUM[desired_low]
        m_short = desired_low[:3]
        for opt in valid:
            ol = opt.strip().lower()
            if ol == desired_low or ol == m_short or ol.startswith(m_short) or ol.lstrip("0") == m_num.lstrip("0"):
                return opt

    # 9. Class standing synonyms
    if desired_low in ("junior", "3rd year", "third year"):
        for pat in ("junior", "3rd", "third", "rising senior", "undergraduate"):
            for opt in valid:
                if pat in opt.lower():
                    return opt
    if desired_low in ("senior", "4th year", "fourth year"):
        for pat in ("senior", "4th", "fourth", "final", "undergraduate"):
            for opt in valid:
                if pat in opt.lower():
                    return opt

    # 10. Whole-token containment match (preferring shortest option containing full desired phrase)
    contains = [opt for opt in valid if _contains_phrase(_norm_opt(opt), desired_norm)]
    if contains:
        contains.sort(key=lambda s: len(s))
        return contains[0]

    # 11. Whole-token reverse containment (option is a clean token subset of desired, e.g. "2027" in "December 2027")
    rev = [
        opt for opt in valid
        if (opt_norm := _norm_opt(opt))
        and len(opt_norm) >= 3
        and opt_norm not in _REVERSE_MATCH_STOPWORDS
        and _contains_phrase(desired_norm, opt_norm)
    ]
    if rev:
        rev.sort(key=lambda s: -len(_norm_opt(s)))
        return rev[0]

    return None
