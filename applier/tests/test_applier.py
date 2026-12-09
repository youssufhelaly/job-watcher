"""Unit tests for check_jobs Auto-Fill button integration and applier modules."""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

# Allow importing both `check_jobs` and `applier` from repo root
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import ats_sources  # noqa: E402
import check_jobs  # noqa: E402
from applier.ats_detect import detect_ats, is_direct_greenhouse_host, normalize_apply_url  # noqa: E402
from applier.fillers.base import BaseFiller, FillReport, watch_for_submission  # noqa: E402
from applier.overlay import _REVIEW_STYLE_JS, inject_review_overlay  # noqa: E402
from applier.profile import ApplicantProfile, WorkAuthCountry, detect_job_country  # noqa: E402
from applier.question_matcher import JobMeta, decide_answer, match_best_option  # noqa: E402


def _sample_profile() -> ApplicantProfile:
    return ApplicantProfile(
        first_name="Jane",
        last_name="Doe",
        preferred_name="Jane",
        email="jane@example.com",
        phone="+1-555-000-1234",
        city="Ottawa",
        state_or_province="Ontario",
        country="Canada",
        full_location="Ottawa, Ontario, Canada",
        willing_to_relocate=True,
        linkedin="https://linkedin.com/in/jane-doe",
        github="https://github.com/janedoe",
        website="https://example.com",
        portfolio="https://example.com",
        school="University of Ottawa",
        degree="Bachelor of Applied Science",
        major="Software Engineering",
        gpa="3.95",
        start_month="September",
        start_year="2023",
        graduation_month="December",
        graduation_year="2027",
        currently_enrolled=True,
        coop_program=True,
        class_standing="Junior",
        current_company="Acme Corp",
        current_title="Software Engineering Intern",
        years_experience="2",
        past_companies=["Acme Corp", "Beta Labs"],
        target_term="Summer 2027",
        earliest_start_date="2027-05-01",
        available_duration="12-16 weeks",
        work_auth_canada=WorkAuthCountry(authorized_to_work=True, require_sponsorship=False),
        work_auth_usa=WorkAuthCountry(authorized_to_work=False, require_sponsorship=True),
        how_did_you_hear="Job Board",
        over_18=True,
        accept_privacy_consent=True,
        custom_answers={"favorite editor": "Cursor"},
    )


class TestAtsDetectionAndButton(unittest.TestCase):
    def test_supported_urls_parity_between_check_jobs_and_applier(self):
        cases = [
            ("https://job-boards.greenhouse.io/minitab/jobs/8222281003", "greenhouse"),
            ("https://boards.greenhouse.io/opensesame/jobs/8435502?gh_jid=8435502", "greenhouse"),
            ("https://job-boards.eu.greenhouse.io/company/jobs/123456", "greenhouse"),
            ("https://boards.greenhouse.io/embed/job_app?for=stripe&token=987654", "greenhouse"),
            ("https://prizepicks.com/position?gh_jid=8209421003", "greenhouse"),
            ("https://careers.airbnb.com/positions/1234/?gh_jid=654321", "greenhouse"),
            ("https://jobs.ashbyhq.com/openai/16c75d81-08af-4d95-8dfe-15fc0516b57a", "ashby"),
            ("https://jobs.ashbyhq.com/rivianvw.tech/bd4056f5-e391-4d27-9314-70122a4fa34c/application?embed=true", "ashby"),
            ("https://jobs.lever.co/palantir/9cc07826-a8bc-4ad4-a570-b54eabc95774/apply?utm_source=Simplify", "lever"),
            ("https://jobs.lever.co/zoox/1a41e141-7e0b-4474-b4eb-bf89032bd7a8", "lever"),
            # Unsupported / non-single-job URLs must return None
            ("https://boards.greenhouse.io/anthropic", None),
            ("https://jobs.ashbyhq.com/openai", None),
            ("https://jobs.lever.co/palantir", None),
            ("https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite/job/123", None),
            ("https://www.amazon.jobs/en/jobs/10620592/robotics-intern", None),
            ("https://careers-garmin.icims.com/jobs/23236/job", None),
            ("https://evil.example.com/phish", None),
            ("javascript:alert(1)", None),
            ("", None),
        ]
        for url, expected in cases:
            with self.subTest(url=url):
                self.assertEqual(check_jobs.detect_autofill_ats(url), expected)
                self.assertEqual(detect_ats(url), expected)

    def test_build_apply_button_adds_autofill_only_when_supported(self):
        gh_row = {"link": "https://job-boards.greenhouse.io/stripe/jobs/123456"}
        comps = check_jobs.build_apply_button(gh_row)
        self.assertIsNotNone(comps)
        buttons = comps[0]["components"]
        self.assertEqual(len(buttons), 2)
        self.assertEqual(buttons[0]["style"], check_jobs.BUTTON_STYLE_LINK)
        self.assertEqual(buttons[0]["label"], "Apply")
        self.assertEqual(buttons[1]["style"], check_jobs.BUTTON_STYLE_SUCCESS)
        self.assertEqual(buttons[1]["label"], "Auto-Fill")
        self.assertEqual(buttons[1]["custom_id"], "autofill:greenhouse")

        wd_row = {"link": "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite/job/123"}
        wd_comps = check_jobs.build_apply_button(wd_row)
        self.assertEqual(len(wd_comps[0]["components"]), 1)
        self.assertEqual(wd_comps[0]["components"][0]["label"], "Apply")

    def test_normalize_apply_url(self):
        u, ats = normalize_apply_url(
            "https://jobs.ashbyhq.com/rivianvw.tech/bd4056f5-e391-4d27-9314-70122a4fa34c?embed=true&utm_source=Simplify"
        )
        self.assertEqual(ats, "ashby")
        self.assertEqual(u, "https://jobs.ashbyhq.com/rivianvw.tech/bd4056f5-e391-4d27-9314-70122a4fa34c/application")

        u2, ats2 = normalize_apply_url(
            "https://jobs.lever.co/zoox/1a41e141-7e0b-4474-b4eb-bf89032bd7a8?utm_source=Simplify&ref=Simplify"
        )
        self.assertEqual(ats2, "lever")
        self.assertEqual(u2, "https://jobs.lever.co/zoox/1a41e141-7e0b-4474-b4eb-bf89032bd7a8/apply")

        u3, ats3 = normalize_apply_url(
            "http://job-boards.greenhouse.io/stripe/jobs/12345?utm_source=Simplify"
        )
        self.assertEqual(ats3, "greenhouse")
        self.assertEqual(u3, "https://job-boards.greenhouse.io/stripe/jobs/12345")

        with self.assertRaises(ValueError):
            normalize_apply_url("https://nvidia.wd5.myworkdayjobs.com/job/123")

        self.assertTrue(is_direct_greenhouse_host("https://job-boards.greenhouse.io/x/jobs/1"))
        self.assertFalse(is_direct_greenhouse_host("https://prizepicks.com/position?gh_jid=123"))


class TestQuestionMatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.profile = _sample_profile()
        self.us_job = JobMeta(url="https://job-boards.greenhouse.io/stripe/jobs/1", ats="greenhouse", company="Stripe", role="SWE Intern", location="San Francisco, CA", country="usa")
        self.ca_job = JobMeta(url="https://jobs.ashbyhq.com/cohere/11111111-1111-1111-1111-111111111111", ats="ashby", company="Cohere", role="SWE Intern", location="Toronto, Canada", country="canada")
        self.ambig_job = JobMeta(url="https://jobs.lever.co/acme/11111111-1111-1111-1111-111111111111", ats="lever", company="Acme", role="SWE Intern", location="Remote", country=None)

    def test_country_detection(self):
        self.assertEqual(detect_job_country("San Francisco, CA"), "usa")
        self.assertEqual(detect_job_country("Toronto, ON"), "canada")
        self.assertEqual(detect_job_country("Remote", tags=["🇨🇦 Canada"]), "canada")
        self.assertIsNone(detect_job_country("Toronto, Canada / San Francisco, CA"))
        self.assertIsNone(detect_job_country("Remote"))

    def test_work_auth_and_sponsorship_country_aware(self):
        # US job -> authorized False, sponsorship True
        d1 = decide_answer("Are you legally authorized to work in the United States?", self.profile, self.us_job, required=True)
        self.assertEqual(d1.value, "No")
        self.assertFalse(d1.needs_review)

        d2 = decide_answer("Will you now or in the future require sponsorship for employment visa status?", self.profile, self.us_job, required=True)
        self.assertEqual(d2.value, "Yes")

        # Canada job -> authorized True, sponsorship False
        d3 = decide_answer("Are you legally authorized to work in Canada?", self.profile, self.ca_job, required=True)
        self.assertEqual(d3.value, "Yes")
        d4 = decide_answer("Do you require visa sponsorship?", self.profile, self.ca_job, required=True)
        self.assertEqual(d4.value, "No")

        # Ambiguous job with generic question -> MUST pause for review, never guess!
        d5 = decide_answer("Are you legally authorized to work?", self.profile, self.ambig_job, required=True)
        self.assertIsNone(d5.value)
        self.assertTrue(d5.needs_review)

        # Unconfigured profile work_auth -> MUST pause for review!
        unset_profile = _sample_profile()
        unset_profile.work_auth_usa = WorkAuthCountry(None, None)
        d6 = decide_answer("Are you legally authorized to work in the US?", unset_profile, self.us_job, required=True)
        self.assertIsNone(d6.value)
        self.assertTrue(d6.needs_review)

    def test_essays_and_citizenship_never_guessed(self):
        d_essay = decide_answer("Why do you want to work at Stripe?", self.profile, self.us_job, field_type="textarea", required=True)
        self.assertIsNone(d_essay.value)
        self.assertTrue(d_essay.needs_review)

        # Essay mentioning a GitHub link must STILL be flagged as an essay, never auto-filled with a bare URL
        d_proj = decide_answer(
            "Tell us about your favorite project and include a GitHub link",
            self.profile,
            self.us_job,
            field_type="textarea",
            required=True,
        )
        self.assertIsNone(d_proj.value)
        self.assertTrue(d_proj.needs_review)
        self.assertEqual(d_proj.kind, "essay")

        d_itar = decide_answer("Are you a U.S. Citizen or Permanent Resident (ITAR)?", self.profile, self.us_job, required=True)
        self.assertIsNone(d_itar.value)
        self.assertTrue(d_itar.needs_review)

    def test_prior_employment_and_referral_beat_links(self):
        prior_job = JobMeta(url="https://job-boards.greenhouse.io/acmecorp/jobs/1", ats="greenhouse", company="Acme Corp", country="canada")
        d_yes = decide_answer("Have you previously worked at Acme Corp?", self.profile, prior_job, required=True)
        self.assertEqual(d_yes.value, "Yes")

        d_no = decide_answer("Have you previously worked at Stripe?", self.profile, self.us_job, required=True)
        self.assertEqual(d_no.value, "No")

        d_hear = decide_answer(
            "How did you hear about this role? (LinkedIn, Website, Referral)",
            self.profile,
            self.us_job,
            field_type="text",
            required=True,
        )
        self.assertEqual(d_hear.value, "Job Board")
        self.assertEqual(d_hear.kind, "source")

        d_hear_sel = decide_answer(
            "Where did you find this job? (Company Website, LinkedIn, GitHub)",
            self.profile,
            self.us_job,
            field_type="select",
            required=True,
        )
        self.assertEqual(d_hear_sel.value, "Job Board")

        # Dropdowns mentioning LinkedIn should never try to select the applicant's LinkedIn URL
        d_sel_li = decide_answer("Do you use LinkedIn?", self.profile, self.us_job, field_type="select", required=False)
        self.assertIsNone(d_sel_li.value)

    def test_state_verb_vs_province_and_location_guards(self):
        # Verb "state" must NEVER fill Ontario
        for prompt in (
            "Please state your availability",
            "Please state any conflicts of interest",
            "State your desired compensation",
        ):
            with self.subTest(prompt=prompt):
                d = decide_answer(prompt, self.profile, self.us_job, field_type="text", required=True)
                self.assertIsNone(d.value)
                self.assertTrue(d.needs_review)

        d_bool_state = decide_answer("Are you a resident of New York State?", self.profile, self.us_job, field_type="boolean", required=True)
        self.assertIsNone(d_bool_state.value)

        # Real geographic State/Province fields still match cleanly
        for prompt in ("State", "State *", "Province", "State / Province", "State/Province/Region", "Current State", "State of Residence"):
            with self.subTest(prompt=prompt):
                self.assertEqual(decide_answer(prompt, self.profile, self.us_job).value, "Ontario")

        self.assertEqual(decide_answer("City / State", self.profile, self.us_job).value, "Ottawa, Ontario")

        # Relocation / preferred-office location questions on text inputs must not fill full_location
        d_reloc = decide_answer("Are you willing to relocate to this office location?", self.profile, self.us_job, field_type="text", required=True)
        self.assertIsNone(d_reloc.value)
        d_pref = decide_answer("Preferred work location", self.profile, self.us_job, field_type="text", required=True)
        self.assertIsNone(d_pref.value)

    def test_education_links_and_custom_answers(self):
        self.assertEqual(decide_answer("University / School *", self.profile, self.us_job).value, "University of Ottawa")
        self.assertEqual(decide_answer("Expected Graduation Year", self.profile, self.us_job).value, "2027")
        self.assertEqual(decide_answer("Expected Graduation Month", self.profile, self.us_job).value, "December")
        self.assertEqual(decide_answer("Expected Graduation Date", self.profile, self.us_job, field_type="date").value, "2027-12-01")
        self.assertEqual(decide_answer("LinkedIn Profile", self.profile, self.us_job).value, self.profile.linkedin)
        self.assertEqual(decide_answer("GitHub URL", self.profile, self.us_job).value, self.profile.github)
        self.assertEqual(decide_answer("What is your favorite editor?", self.profile, self.us_job).value, "Cursor")

    def test_consent_vs_marketing_checkboxes(self):
        d_priv = decide_answer("I acknowledge the Candidate Privacy Policy", self.profile, self.us_job, field_type="checkbox", required=True)
        self.assertIs(d_priv.value, True)

        d_mkt = decide_answer("I consent to receive marketing emails and SMS updates", self.profile, self.us_job, field_type="checkbox", required=False)
        self.assertIsNone(d_mkt.value)

        d_notice = decide_answer("Applicant Privacy Notice", self.profile, self.us_job, field_type="combobox", required=True)
        self.assertEqual(d_notice.value, "I acknowledge")
        self.assertEqual(
            match_best_option(str(d_notice.value), ["Select...", "I acknowledge receipt of the Applicant Privacy Notice"]),
            "I acknowledge receipt of the Applicant Privacy Notice",
        )

        d_know = decide_answer("Do you know anyone who works at Smartsheet?", self.profile, self.us_job, field_type="text", required=True)
        self.assertEqual(d_know.value, "No")

    def test_option_matching(self):
        self.assertEqual(
            match_best_option("Decline to self-identify", ["Male", "Female", "I don't wish to answer"]),
            "I don't wish to answer",
        )
        self.assertEqual(
            match_best_option("Bachelor of Applied Science", ["Select...", "High School", "Bachelor's Degree", "Master's Degree", "PhD"]),
            "Bachelor's Degree",
        )
        self.assertEqual(
            match_best_option("Yes", ["Select one", "Yes, I am authorized", "No, I am not"]),
            "Yes, I am authorized",
        )
        self.assertEqual(
            match_best_option("No", ["Select one", "Yes", "No", "Not Applicable"]),
            "No",
        )
        self.assertEqual(
            match_best_option("December", ["Jan", "Feb", "Dec"]),
            "Dec",
        )
        self.assertEqual(
            match_best_option("Software Engineering", ["Mathematics", "Computer Science", "Software Engineering"]),
            "Software Engineering",
        )
        # Whole-token boundary protection: prevent bogus substring matches
        self.assertIsNone(match_best_option("Ontario", ["Rio", "California", "Texas"]))
        self.assertIsNone(match_best_option("Start", ["Art", "Music"]))
        self.assertIsNone(match_best_option("Male", ["Female", "Non-binary"]))
        # Legitimate whole-token containment & reverse containment still work
        self.assertEqual(match_best_option("December 2027", ["2026", "2027", "2028"]), "2027")
        self.assertEqual(match_best_option("Ottawa, Ontario, Canada", ["United States", "Canada"]), "Canada")
        self.assertEqual(
            match_best_option("University of Ottawa", ["Carleton University", "University of Ottawa (Canada)"]),
            "University of Ottawa (Canada)",
        )


class _FakeLocator:
    def __init__(self, count: int = 0, on_scroll=None) -> None:
        self._count = count
        self._on_scroll = on_scroll
        self.first = self

    async def count(self) -> int:
        return self._count

    async def scroll_into_view_if_needed(self, timeout: int = 2000) -> None:
        if self._on_scroll:
            self._on_scroll()


class _FakeFrame:
    def __init__(
        self,
        url: str,
        *,
        body_text: str = "",
        submit_count: int = 0,
        review_ids: set[str] | None = None,
    ) -> None:
        self.url = url
        self.body_text = body_text
        self.submit_count = submit_count
        self.review_ids = set(review_ids or ())
        self.evaluated: list[tuple[str, object]] = []
        self.scrolled_frame_el = False
        self.scrolled_target = False
        self._detached = False

    def is_detached(self) -> bool:
        return self._detached

    async def frame_element(self):
        return _FakeLocator(1, on_scroll=lambda: setattr(self, "scrolled_frame_el", True))

    def locator(self, selector: str) -> _FakeLocator:
        if "submit" in selector:
            return _FakeLocator(self.submit_count)
        for rid in self.review_ids:
            if f'[data-jw-review-id="{rid}"]' in selector:
                return _FakeLocator(1, on_scroll=lambda: setattr(self, "scrolled_target", True))
        return _FakeLocator(0)

    async def evaluate(self, script: str, arg=None):
        self.evaluated.append((script, arg))
        if "innerText" in script:
            return self.body_text
        if arg in self.review_ids:
            self.scrolled_target = True
            return True
        return False


class _FakePage(_FakeFrame):
    def __init__(self, url: str, *, frames: list[_FakeFrame] | None = None, **kwargs) -> None:
        super().__init__(url, **kwargs)
        self.main_frame = self
        self.frames = [self] + list(frames or [])
        self.exposed: dict[str, object] = {}
        self._closed = False

    def is_closed(self) -> bool:
        return self._closed

    async def expose_function(self, name: str, fn) -> None:
        self.exposed[name] = fn


class TestEmbeddedIframeOverlayAndWatcher(unittest.IsolatedAsyncioTestCase):
    async def test_overlay_injects_style_and_scroll_bridge_into_child_iframe(self):
        iframe = _FakeFrame(
            "https://boards.greenhouse.io/embed/job_app?for=waymo&token=8464008",
            review_ids={"jw-rev-1"},
        )
        page = _FakePage("https://careers.withwaymo.com/jobs?gh_jid=8464008", frames=[iframe])
        report = FillReport(url=page.url, ats="greenhouse", company="Waymo", role="ML Intern")
        report.add_review("Cover Letter", "Open-ended question", review_id="jw-rev-1")

        filler = BaseFiller()
        await filler.finalize_overlay(page, report, scope=iframe)

        # Style tag must be injected into the child iframe
        self.assertTrue(any(script == _REVIEW_STYLE_JS for script, _ in iframe.evaluated))
        # Initial review scroll must scroll both iframe container and field inside iframe
        self.assertTrue(iframe.scrolled_frame_el)
        self.assertTrue(iframe.scrolled_target)
        # Exposed JS->Python scroll bridge must work when clicking HUD items
        self.assertIn("__jwScrollToReviewField", page.exposed)
        bridge = page.exposed["__jwScrollToReviewField"]
        iframe.scrolled_target = False
        self.assertTrue(await bridge("jw-rev-1"))
        self.assertTrue(iframe.scrolled_target)
        # Invalid review IDs must be rejected
        self.assertFalse(await bridge("not-a-valid-id"))

    async def test_watch_for_submission_detects_iframe_confirmation_text(self):
        iframe = _FakeFrame(
            "https://boards.greenhouse.io/embed/job_app?for=waymo&token=8464008",
            body_text="Thank you for applying to Waymo! Your application has been submitted.",
            submit_count=0,
        )
        page = _FakePage(
            "https://careers.withwaymo.com/jobs?gh_jid=8464008",
            body_text="Careers at Waymo",
            frames=[iframe],
        )
        called = False

        async def _on_sub() -> None:
            nonlocal called
            called = True

        detected = await watch_for_submission(
            page, page.url, _on_sub, timeout_seconds=1, poll_interval=0.01
        )
        self.assertTrue(detected)
        self.assertTrue(called)

    async def test_watch_for_submission_ignores_iframe_while_submit_button_visible(self):
        iframe = _FakeFrame(
            "https://boards.greenhouse.io/embed/job_app?for=waymo&token=8464008",
            body_text="Thank you for applying — complete the form below.",
            submit_count=1,
        )
        page = _FakePage(
            "https://careers.withwaymo.com/jobs?gh_jid=8464008",
            body_text="Careers at Waymo",
            frames=[iframe],
        )
        called = False

        async def _on_sub() -> None:
            nonlocal called
            called = True

        detected = await watch_for_submission(
            page, page.url, _on_sub, timeout_seconds=0.03, poll_interval=0.01
        )
        self.assertFalse(detected)
        self.assertFalse(called)

    async def test_watch_for_submission_detects_iframe_confirmation_url_change(self):
        iframe = _FakeFrame(
            "https://boards.greenhouse.io/embed/job_app?for=waymo&token=8464008",
            body_text="Form",
            submit_count=1,
        )
        page = _FakePage(
            "https://careers.withwaymo.com/jobs?gh_jid=8464008",
            body_text="Careers at Waymo",
            frames=[iframe],
        )
        called = False

        async def _on_sub() -> None:
            nonlocal called
            called = True

        import asyncio

        async def _navigate_iframe():
            await asyncio.sleep(0.02)
            iframe.url = "https://boards.greenhouse.io/embed/job_app/confirmation?token=8464008"

        nav_task = asyncio.create_task(_navigate_iframe())
        detected = await watch_for_submission(
            page, page.url, _on_sub, timeout_seconds=1, poll_interval=0.01
        )
        await nav_task
        self.assertTrue(detected)
        self.assertTrue(called)


class TestWatcherCanonicalizationAndRoleFilter(unittest.TestCase):
    def test_custom_domain_icims_urls_deduplicate(self):
        self.assertEqual(
            check_jobs.normalize_url("https://careers.viasat.com/jobs/10907?lang=en-us"),
            check_jobs.normalize_url("https://careers-viasat.icims.com/jobs/10907/job"),
        )
        self.assertEqual(
            check_jobs.normalize_url("https://careers.viasat.com/jobs/10907?lang=en-us"),
            "viasat.icims.com/jobs/10907",
        )
        self.assertEqual(
            check_jobs.normalize_url("https://careers.keysight.com/jobs/58523"),
            check_jobs.normalize_url("https://careers-keysight.icims.com/jobs/58523/job"),
        )
        self.assertEqual(
            check_jobs.normalize_url("https://careers.ice.com/jobs/12830?iis=LinkedIn&lang=en-us&mode=apply"),
            "ice.icims.com/jobs/12830",
        )
        self.assertEqual(
            check_jobs.normalize_url("https://careers.kpmg.ca/jobs/33301?icims=1"),
            "kpmg.icims.com/jobs/33301",
        )
        self.assertEqual(
            check_jobs.normalize_url("https://careers.na.panasonic.com/jobs/51629?icims=1"),
            "panasonic.icims.com/jobs/51629",
        )
        # Greenhouse custom domains and non-iCIMS slugs must remain intact
        self.assertEqual(
            check_jobs.normalize_url("https://careers.duolingo.com/jobs/8805925002?gh_jid=8805925002"),
            "greenhouse.io/jobs/8805925002",
        )
        self.assertEqual(
            check_jobs.normalize_url("https://careers.appian.com/jobs/8041237-software-engineering-intern"),
            "careers.appian.com/jobs/8041237-software-engineering-intern",
        )

    def test_ats_tech_intern_role_filter_drops_non_swe_industrial_roles(self):
        should_drop = [
            # Mechanical / industrial / hardware / electrical / silicon
            "Internship - Mechanical Engineer",
            "Internship - Process Engineer",
            "Internship - Factory Quality Engineer",
            "Internship - Thermal design",
            "Internship-Field Service Engineer",
            "Internship - G2M & Mechanical Competency Engineer",
            "Internship - Optical Alignment & Metrology Competency Engineer",
            "Quality Engineering Co-op 2027",
            "Intern: Quality Engineering (Summer 2027)",
            "Manufacturing Engineering Intern",
            "Mechanical Design Engineering Intern",
            "Mechanical Lab Engineering Intern (May/June - December 2027)",
            "Intern, Supplier Industrialization Engineer, Summer 2027",
            "OEM Solutions Sales Engineering Undergraduate Intern",
            "Design Assurance Engineer Intern",
            "Universal Creative, Placemaking Design Internship – Summer 2027",
            "Hardware Engineer II (Co-op) - United States",
            "PCB Design Co-Op (Jan-June)",
            "Electrical Engineer Intern",
            "Internship: Electrical Assembler (4 to 8-Month) - Milton, ON",
            "Silicon Technology Research and Development Hardware Engineering Intern 2027",
            "Research Intern 2027 - Superconducting Circuit Design for Quantum Computing",
            "SI/PI Intern",
            "Audio Electronic Design Engineer Intern",
            "Compute Electrical Engineer Co-op",
            # UX / Design / PM / TPM / Support / Business / IT Admin
            "Product Design INTERN",
            "UX Research INTERN",
            "Product Management Intern - AI Experiences Team",
            "Internship, Software Firmware Technical Program Manager (Winter/Spring 2027)",
            "Business Analyst Intern, BS - Summer 2027",
            "Marketing Data Analytics and Automation - Marketing Intern 2027",
            "Product Support Engineer Intern - Service Engineering",
            "Intern, IT Salesforce Engineering, Summer 2027",
            "Robotics - System Admin Engineer Intern 2027",
            "Test Engineering Intern",
            "Internship – Production Data Analyst",
            "Data Collection Engineer Intern",
            "AI Program Intern",
            "AI Analyst / AI Automation Specialist Intern",
            "2027 - AI and People Transformation Intern, NYC",
            "AI Governance & Policy Intern",
            "Summer Intern - AI for Drug Discovery",
            "Data Analyst Intern - LIVE",
        ]
        for title in should_drop:
            with self.subTest(drop=title):
                self.assertFalse(ats_sources.is_tech_intern_role(title))

        should_keep = [
            "Software Engineer Intern",
            "Software Engineer Intern, AI Enablement (USA)",
            "Software Engineering Intern - UI/UX",
            "Backend Software Engineer Intern - Digital Content Center",
            "ML Ops & Automation Intern",
            "Embedded SW Engineering Intern",
            "Research Scientist Intern - AI Alignment",
            "Systems Research Engineer Intern - GPU Programming",
            "Security Research Intern",
            "Data Pipeline Engineer Intern",
            "AI Performance Engineer Intern",
            "Internship-Firmware Engineer",
            "Internship/Co-op: Data Engineer",
            "Software Quality Assurance Engineer",
            "Software Engineering - Mechanical Engineering internship: automated simulation reporting",
            "Data Science - Supply Chain Management internship",
            "AI for Embedded System Intern",
            "GPU Compiler Engineering Intern",
            "Software Engineer Intern - Sales Platform",
            "Agentic AI Engineer Intern - Summer 2027",
            "Machine Learning Engineer - Internship",
            "Internship, RL Engineer, Tesla SI (Fall 2026/Winter 2027)",
            "Large Model Algorithm Researcher Intern",
            "2027 Summer Intern - AI Acceleration Engineering",
            "Platform Infrastructure Intern",
            "AI and GPU Research Undergraduate Intern",
            "Information Security Engineering Intern, Detection and Response",
            "Cybersecurity Software Engineer Intern",
            "Research Intern 2027 – GPU Acceleration for Quantum Computing Applications",
            "Scalable Firmware Update Systems Intern",
            "Firmware/Software Engineer Intern",
            "Reinforcement Learning Engineer Intern",
            "Perception Engineer Intern",
        ]
        for title in should_keep:
            with self.subTest(keep=title):
                self.assertTrue(ats_sources.is_tech_intern_role(title))

    def test_check_jobs_keep_row_enforces_software_only(self):
        non_sw_row = {
            "cells": ["Tesla", "Audio Electronic Design Engineer Intern", "Palo Alto, CA", "0d"],
            "link": "https://www.tesla.com/careers/search/job/audio-291000",
        }
        self.assertFalse(check_jobs.keep_row(non_sw_row, "all", "SimplifyJobs"))

        sw_row = {
            "cells": ["Tesla", "Software Engineer Intern, Autopilot (Summer 2027)", "Palo Alto, CA", "0d"],
            "link": "https://www.tesla.com/careers/search/job/swe-291001",
        }
        self.assertTrue(check_jobs.keep_row(sw_row, "all", "SimplifyJobs"))


class TestDiscordMessageExtraction(unittest.TestCase):
    def test_extract_job_from_message(self):
        from applier.bot import extract_job_from_message

        fake_msg = SimpleNamespace(
            components=[
                SimpleNamespace(
                    children=[
                        SimpleNamespace(url="https://job-boards.greenhouse.io/anthropic/jobs/999999"),
                        SimpleNamespace(custom_id="autofill:greenhouse"),
                    ]
                )
            ],
            embeds=[
                SimpleNamespace(
                    title="👑 Anthropic — Software Engineer Intern (Summer 2027)",
                    url="https://job-boards.greenhouse.io/anthropic/jobs/999999",
                    fields=[
                        SimpleNamespace(name="Location", value="San Francisco, CA"),
                        SimpleNamespace(name="Tags", value="👑 S-TIER · 🧠 AI/ML · 🇺🇸 USA"),
                    ],
                )
            ],
            content="",
        )
        meta = extract_job_from_message(fake_msg)
        self.assertEqual(meta["url"], "https://job-boards.greenhouse.io/anthropic/jobs/999999")
        self.assertEqual(meta["company"], "Anthropic")
        self.assertEqual(meta["role"], "Software Engineer Intern (Summer 2027)")
        self.assertEqual(meta["location"], "San Francisco, CA")
        self.assertIn("🇺🇸 USA", meta["tags"])


class TestTeslaSidecarWatcher(unittest.TestCase):
    def test_seed_then_notify_with_cross_source_dedup(self):
        import tempfile
        from applier.tesla_watcher import poll_tesla_once

        base_payload = {
            "lookup": {
                "locations": {
                    "401022": "Palo Alto, California",
                    "600200": "Grünheide (mark), Brandenburg",
                },
                "departments": {"10": "Vehicle Software"},
                "sites": {"US": "United States", "DE": "Germany"},
            },
            "geo": [
                {"id": "5", "sites": [{"id": "US", "states": [{"id": "CA", "cities": {"Palo Alto": ["401022"]}}]}]},
                {"id": "3", "sites": [{"id": "DE", "cities": {"Grünheide": ["600200"]}}]},
            ],
            "listings": [
                {
                    "id": "292511",
                    "t": "Internship, Software Engineer, Vehicle Software (Summer 2027)",
                    "dp": "10",
                    "l": "401022",
                    "y": 3,
                },
                {
                    "id": "281033",
                    "t": "Software Engineering Internship (m/w/d)",
                    "dp": "10",
                    "l": "600200",
                    "y": 3,
                },
            ],
        }

        sent_messages: list[dict] = []

        class FakeMsg:
            def __init__(self):
                self.reactions: list[str] = []

            async def add_reaction(self, emoji: str) -> None:
                self.reactions.append(emoji)

        class FakeChannel:
            def __init__(self, history_msgs=None):
                self._history = history_msgs or []

            async def history(self, limit: int = 30):
                for m in self._history[:limit]:
                    yield m

            async def send(self, content=None, embed=None, view=None):
                m = FakeMsg()
                sent_messages.append({"content": content, "embed": embed, "view": view, "msg": m})
                return m

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                seen_file = Path(tmp) / "tesla_seen.json"
                ledger_file = Path(tmp) / "notified.json"
                # Repo ledger already has job 300001 (e.g. SimplifyJobs beat us to it)
                ledger_file.write_text(json.dumps({"tesla.com/careers/search/job/300001": "2026-12-09"}), encoding="utf-8")

                # Channel history already has job 300002 (e.g. Vansh posted while Mac slept)
                hist_msg = SimpleNamespace(
                    embeds=[SimpleNamespace(url="https://www.tesla.com/careers/search/job/swe-300002?ref=Vansh")],
                    components=[],
                )
                channel = FakeChannel(history_msgs=[hist_msg])

                # 1. First run: seeds silently (DE job filtered out, only US job seeded)
                async def fetch_initial():
                    return base_payload

                s1 = await poll_tesla_once(
                    channel=channel,
                    seen_file=seen_file,
                    repo_ledger_file=ledger_file,
                    fetch_fn=fetch_initial,
                )
                self.assertEqual(s1, {"total": 1, "new": 0, "sent": 0, "seeded": 1})
                self.assertEqual(len(sent_messages), 0)

                # 2. Second run: 3 new US roles appear (300001 in repo ledger, 300002 in channel history,
                #    300003 genuinely brand new, plus a PhD-only role that must be filtered out)
                second_payload = json.loads(json.dumps(base_payload))
                second_payload["listings"].extend([
                    {"id": "300001", "t": "Software Engineer Intern (Summer 2027)", "dp": "10", "l": "401022", "y": 3},
                    {"id": "300002", "t": "Firmware Engineer Intern (Summer 2027)", "dp": "10", "l": "401022", "y": 3},
                    {"id": "300003", "t": "Internship, Autopilot AI Software Engineer (Summer 2027)", "dp": "10", "l": "401022", "y": 3},
                    {"id": "300004", "t": "PhD Research Intern, Vision (Summer 2027)", "dp": "10", "l": "401022", "y": 3},
                ])

                async def fetch_second():
                    return second_payload

                s2 = await poll_tesla_once(
                    channel=channel,
                    seen_file=seen_file,
                    repo_ledger_file=ledger_file,
                    fetch_fn=fetch_second,
                )
                self.assertEqual(s2, {"total": 4, "new": 1, "sent": 1, "seeded": 0})
                self.assertEqual(len(sent_messages), 1)
                self.assertIn("Tesla", sent_messages[0]["content"])
                self.assertIn("Autopilot AI Software Engineer", sent_messages[0]["content"])
                self.assertEqual(len(sent_messages[0]["msg"].reactions), 3)

                # 3. Third run with same payload: zero duplicates!
                s3 = await poll_tesla_once(
                    channel=channel,
                    seen_file=seen_file,
                    repo_ledger_file=ledger_file,
                    fetch_fn=fetch_second,
                )
                self.assertEqual(s3, {"total": 4, "new": 0, "sent": 0, "seeded": 0})
                self.assertEqual(len(sent_messages), 1)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
