"""Lever ATS form filler (jobs.lever.co/<company>/<posting-id>/apply).

Handles Lever's standard resume parser flow (upload Resume first, wait for
Lever's AJAX parser to finish, then overwrite with clean profile values),
standard URLs/contact/location autocomplete, custom question cards, and EEO
dropdowns.
"""

from __future__ import annotations

import asyncio
import re

from playwright.async_api import Locator, Page

from ..profile import ApplicantProfile, detect_job_country
from ..question_matcher import JobMeta, decide_answer, match_best_option, normalize_label
from .base import BaseFiller, FillReport

_CLOSED_RE = re.compile(
    r"(posting\s+is\s+no\s+longer\s+available|sorry,\s+we\s+couldn't\s+find|job\s+not\s+found|closed)",
    re.IGNORECASE,
)


class LeverFiller(BaseFiller):
    ats_name = "lever"

    async def fill(self, page: Page, job: JobMeta, profile: ApplicantProfile) -> FillReport:
        report = FillReport(url=job.url, ats="lever", company=job.company, role=job.role)

        try:
            await page.goto(job.url, wait_until="domcontentloaded", timeout=30000)
        except Exception as e:
            report.error = f"Could not load Lever page: {e}"
            return report

        await asyncio.sleep(1.0)

        # If we landed on the posting overview instead of /apply, click Apply
        if await page.locator('form#application-form, input[name="name"]').count() == 0:
            apply_btn = page.locator('a:has-text("Apply for this job"), a.postings-btn[href*="/apply"]').first
            try:
                if await apply_btn.count() > 0 and await apply_btn.is_visible():
                    await apply_btn.click(timeout=3000)
                    await page.wait_for_load_state("domcontentloaded", timeout=10000)
                    await asyncio.sleep(0.8)
            except Exception:
                pass

        if await page.locator('form#application-form, input[name="name"]').count() == 0:
            body_txt = await self._body_preview(page)
            if _CLOSED_RE.search(body_txt):
                report.error = "This Lever job posting appears to be closed or removed."
            else:
                report.error = "Could not locate the Lever application form on this page."
            await self.finalize_overlay(page, report, first_review_scroll=False)
            return report

        await self._enrich_job_meta(page, job, report)

        # 1. Upload Resume FIRST and wait for Lever's AJAX resume parser so it doesn't clobber our fields
        if profile.resume_path:
            resume_input = page.locator('input[type="file"][name="resume"], #resume-upload-input').first
            if await resume_input.count() > 0 and await self.upload_file(resume_input, profile.resume_path):
                report.resume_uploaded = True
                await self._wait_for_resume_parse(page)
            else:
                report.add_review("Resume", "Could not auto-attach Resume.pdf — upload manually")
        else:
            report.add_review("Resume", "resume_pdf not configured or file missing in applier/profile.yaml")

        # 2. Fill standard Lever contact + links + location (overwriting Lever's resume parser)
        await self._fill_standard_fields(page, profile, report)

        # 3. Fill custom question cards
        await self._fill_custom_questions(page, job, profile, report)

        # 4. Fill Lever EEO dropdowns
        await self._fill_eeo_section(page, profile, report)

        # 5. Detect CAPTCHA (Lever frequently uses hCaptcha)
        report.has_captcha = await self.detect_captcha(page)

        # 6. Inject in-page Review & Submit HUD
        await self.finalize_overlay(page, report)
        return report

    async def _body_preview(self, page: Page) -> str:
        try:
            return await page.evaluate("() => (document.body?.innerText || '').slice(0, 2000)")
        except Exception:
            return ""

    async def _enrich_job_meta(self, page: Page, job: JobMeta, report: FillReport) -> None:
        try:
            if not job.role:
                h2 = page.locator(".posting-header h2, h2").first
                if await h2.count() > 0:
                    job.role = (await h2.inner_text(timeout=1000) or "").strip()
                    report.role = job.role
            if not job.country:
                loc_text = ""
                loc_el = page.locator(".posting-categories .location, .posting-header").first
                if await loc_el.count() > 0:
                    loc_text = (await loc_el.inner_text(timeout=1000) or "").strip()
                job.country = detect_job_country(location=job.location or loc_text, title=job.role)
        except Exception:
            pass

    async def _wait_for_resume_parse(self, page: Page) -> None:
        """Wait up to ~4s for Lever's client-side resume parser to complete."""
        for _ in range(8):
            await asyncio.sleep(0.5)
            try:
                done = await page.locator(".resume-upload-success:visible").count() > 0
                working = await page.locator(".resume-upload-working:visible").count() > 0
                if done and not working:
                    await asyncio.sleep(0.4)
                    return
            except Exception:
                return

    async def _fill_standard_fields(
        self, page: Page, profile: ApplicantProfile, report: FillReport
    ) -> None:
        fields = [
            ('input[name="name"]', "Full Name", profile.full_name, True),
            ('input[name="email"]', "Email", profile.email, True),
            ('input[name="org"]', "Current Company", profile.current_company, False),
            ('input[name="urls[LinkedIn]"]', "LinkedIn URL", profile.linkedin, False),
            ('input[name="urls[GitHub]"]', "GitHub URL", profile.github, False),
            ('input[name="urls[Portfolio]"]', "Portfolio URL", profile.portfolio, False),
            ('input[name="urls[Website]"]', "Website URL", profile.website, False),
            ('input[name="urls[Other]"]', "Other Website", profile.website, False),
        ]
        for sel, label, val, req in fields:
            loc = page.locator(sel).first
            try:
                if await loc.count() == 0 or not await loc.is_visible():
                    continue
            except Exception:
                continue
            if val and await self.fill_text(loc, val, overwrite=True):
                report.add_filled(label)
            elif req:
                await self.mark_for_review(loc, report, label, f"Missing {label} in applier/profile.yaml")

        # Phone
        phone = page.locator('input[name="phone"]').first
        try:
            if await phone.count() > 0 and await phone.is_visible():
                if profile.phone and "555-000" not in profile.phone:
                    if await self.fill_text(phone, profile.phone, overwrite=True):
                        report.add_filled("Phone")
                elif await phone.get_attribute("required") is not None:
                    await self.mark_for_review(phone, report, "Phone", "Add personal.phone in applier/profile.yaml")
        except Exception:
            pass

        # Current Location (Lever uses a typeahead dropdown on input[name="location"])
        loc_input = page.locator('input[name="location"]').first
        try:
            if await loc_input.count() > 0 and await loc_input.is_visible() and profile.full_location:
                await loc_input.click(timeout=2000)
                await loc_input.fill("")
                await loc_input.type(profile.full_location, delay=25, timeout=4000)
                await asyncio.sleep(0.7)
                suggestion = page.locator(".dropdown-results .dropdown-location, .location-result").first
                if await suggestion.count() > 0 and await suggestion.is_visible():
                    await suggestion.click(timeout=2000)
                report.add_filled("Current Location")
        except Exception:
            pass

        # Pronouns checkboxes if present (optional, skip unless configured)
        if profile.pronouns:
            pronoun_checks = page.locator('input[name="pronouns"]')
            cnt = await pronoun_checks.count()
            for i in range(cnt):
                try:
                    val = (await pronoun_checks.nth(i).get_attribute("value") or "").lower()
                    if profile.pronouns.lower() in val:
                        await pronoun_checks.nth(i).check(timeout=1500)
                        report.add_filled("Pronouns")
                        break
                except Exception:
                    continue

    async def _fill_custom_questions(
        self, page: Page, job: JobMeta, profile: ApplicantProfile, report: FillReport
    ) -> None:
        standard_names = {
            "resume", "name", "email", "phone", "location", "org", "comments", "pronouns",
        }
        questions = page.locator("li.application-question")
        q_count = await questions.count()

        for i in range(q_count):
            q = questions.nth(i)
            try:
                if not await q.is_visible():
                    continue
                # Skip standard fields & URL inputs handled above
                first_input = q.locator("input, select, textarea").first
                if await first_input.count() == 0:
                    continue
                fname = (await first_input.get_attribute("name") or "").strip()
                if fname in standard_names or fname.startswith("urls[") or fname.startswith("eeo["):
                    continue

                label_el = q.locator(".application-label, label").first
                raw_label = (await label_el.inner_text(timeout=600) or "").strip() if await label_el.count() > 0 else ""
                label = normalize_label(raw_label)
                if not label:
                    continue
                req = (
                    await q.locator(".required").count() > 0
                    or await first_input.get_attribute("required") is not None
                    or "*" in raw_label
                )

                # File upload in custom card
                if await q.locator('input[type="file"]').count() > 0:
                    if req:
                        await self.mark_for_review(q, report, label, "File upload required — attach manually")
                    continue

                # Native <select>
                sel_el = q.locator("select").first
                if await sel_el.count() > 0 and await sel_el.is_visible():
                    decision = decide_answer(label, profile, job, field_type="select", required=req, name_attr=fname)
                    if isinstance(decision.value, str) and decision.value:
                        if await self.fill_native_select(sel_el, decision.value):
                            report.add_filled(label)
                        elif req:
                            await self.mark_for_review(sel_el, report, label, f"Could not match '{decision.value}'")
                    elif decision.needs_review:
                        await self.mark_for_review(sel_el, report, label, decision.reason or "Select manually")
                    continue

                # Radio group
                radios = q.locator('input[type="radio"]')
                r_count = await radios.count()
                if r_count > 0:
                    opt_labels: list[str] = []
                    already = False
                    for j in range(r_count):
                        r = radios.nth(j)
                        if await r.is_checked():
                            already = True
                            break
                        lbl = await r.evaluate(
                            "el => (el.closest('label')?.innerText || el.parentElement?.innerText || '').trim()"
                        )
                        opt_labels.append(lbl)
                    if already:
                        continue
                    decision = decide_answer(label, profile, job, field_type="radio", required=req, name_attr=fname)
                    if isinstance(decision.value, str) and decision.value:
                        best = match_best_option(decision.value, opt_labels)
                        if best:
                            await radios.nth(opt_labels.index(best)).check(force=True, timeout=2000)
                            report.add_filled(label)
                            continue
                    if decision.needs_review or req:
                        await self.mark_for_review(q, report, label, decision.reason or "Choose option")
                    continue

                # Checkboxes
                checks = q.locator('input[type="checkbox"]')
                c_count = await checks.count()
                if c_count > 0:
                    if c_count == 1:
                        chk = checks.first
                        if not await chk.is_checked():
                            decision = decide_answer(label, profile, job, field_type="checkbox", required=req, name_attr=fname)
                            if decision.value is True:
                                await chk.check(force=True, timeout=2000)
                                report.add_filled(label[:60])
                            elif req:
                                await self.mark_for_review(q, report, label[:70], "Required checkbox — verify manually")
                    else:
                        opt_labels = []
                        for j in range(c_count):
                            c = checks.nth(j)
                            lbl = await c.evaluate(
                                "el => (el.closest('label')?.innerText || el.parentElement?.innerText || '').trim()"
                            )
                            opt_labels.append(lbl)
                        decision = decide_answer(label, profile, job, field_type="checkbox", required=req, name_attr=fname)
                        if isinstance(decision.value, str) and decision.value:
                            best = match_best_option(decision.value, opt_labels)
                            if best:
                                await checks.nth(opt_labels.index(best)).check(force=True, timeout=2000)
                                report.add_filled(label)
                                continue
                        if req:
                            await self.mark_for_review(q, report, label, decision.reason or "Select option(s)")
                    continue

                # Text / textarea
                text_el = q.locator(
                    'textarea, input[type="text"], input[type="url"], input[type="email"], '
                    'input[type="tel"], input[type="number"], input[type="date"], input:not([type])'
                ).first
                if await text_el.count() > 0 and await text_el.is_visible():
                    if (await text_el.input_value() or "").strip():
                        continue
                    tag = await text_el.evaluate("e => e.tagName.toLowerCase()")
                    in_type = (await text_el.get_attribute("type") or "text").lower()
                    ftype = "textarea" if tag == "textarea" else in_type
                    decision = decide_answer(label, profile, job, field_type=ftype, required=req, name_attr=fname)
                    if isinstance(decision.value, str) and decision.value:
                        if await self.fill_text(text_el, decision.value, overwrite=False):
                            report.add_filled(label)
                    elif decision.needs_review:
                        await self.mark_for_review(text_el, report, label, decision.reason or "Fill manually")
            except Exception:
                continue

        # Privacy consent checkboxes at bottom of Lever form (never opt into marketing)
        consent_checks = page.locator('input[type="checkbox"][name*="consent"]')
        cc = await consent_checks.count()
        for i in range(cc):
            chk = consent_checks.nth(i)
            try:
                cname = (await chk.get_attribute("name") or "").lower()
                if "marketing" in cname or await chk.is_checked():
                    continue
                if await chk.get_attribute("required") is not None and profile.accept_privacy_consent:
                    await chk.check(force=True, timeout=2000)
                    report.add_filled("Privacy Consent")
            except Exception:
                continue

    async def _fill_eeo_section(
        self, page: Page, profile: ApplicantProfile, report: FillReport
    ) -> None:
        eeo_map = [
            ('select[name="eeo[gender]"]', "EEO Gender", profile.eeo_gender),
            ('select[name="eeo[race]"]', "EEO Race/Ethnicity", profile.eeo_race),
            ('select[name="eeo[veteran]"]', "EEO Veteran Status", profile.eeo_veteran),
            ('select[name="eeo[disability]"]', "EEO Disability", profile.eeo_disability),
        ]
        for sel, label, desired in eeo_map:
            if not desired:
                continue
            loc = page.locator(sel).first
            try:
                if await loc.count() > 0 and await loc.is_visible():
                    if await self.fill_native_select(loc, desired):
                        report.add_filled(label)
            except Exception:
                continue
