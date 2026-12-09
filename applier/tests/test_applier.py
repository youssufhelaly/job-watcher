"""Unit tests for check_jobs Auto-Fill button integration and applier modules."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

# Allow importing both `check_jobs` and `applier` from repo root
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import check_jobs  # noqa: E402
from applier.ats_detect import detect_ats, is_direct_greenhouse_host, normalize_apply_url  # noqa: E402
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

        d_itar = decide_answer("Are you a U.S. Citizen or Permanent Resident (ITAR)?", self.profile, self.us_job, required=True)
        self.assertIsNone(d_itar.value)
        self.assertTrue(d_itar.needs_review)

    def test_prior_employment_matches_past_companies(self):
        prior_job = JobMeta(url="https://job-boards.greenhouse.io/acmecorp/jobs/1", ats="greenhouse", company="Acme Corp", country="canada")
        d_yes = decide_answer("Have you previously worked at Acme Corp?", self.profile, prior_job, required=True)
        self.assertEqual(d_yes.value, "Yes")

        d_no = decide_answer("Have you previously worked at Stripe?", self.profile, self.us_job, required=True)
        self.assertEqual(d_no.value, "No")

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


if __name__ == "__main__":
    unittest.main()
