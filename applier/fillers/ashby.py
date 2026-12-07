"""Ashby ATS form filler (jobs.ashbyhq.com/<company>/<job-id>/application).

Handles Ashby's system fields (_systemfield_name, _systemfield_email,
_systemfield_phone, _systemfield_location, _systemfield_resume), dual resume
file inputs (Autofill dropzone vs Resume upload), Yes/No toggle button pairs,
comboboxes, radios, checkboxes, and custom questions.
"""

from __future__ import annotations

import asyncio
import re

from playwright.async_api import Locator, Page

from ..profile import ApplicantProfile, detect_job_country
from ..question_matcher import JobMeta, decide_answer, match_best_option, normalize_label
from .base import BaseFiller, FillReport

_CLOSED_RE = re.compile(
    r"(job\s+not\s+found|no\s+longer\s+accepting|this\s+job\s+posting\s+has\s+closed|404)",
    re.IGNORECASE,
)


class AshbyFiller(BaseFiller):
    ats_name = "ashby"

    async def fill(self, page: Page, job: JobMeta, profile: ApplicantProfile) -> FillReport:
        report = FillReport(url=job.url, ats="ashby", company=job.company, role=job.role)

        try:
            await page.goto(job.url, wait_until="domcontentloaded", timeout=30000)
        except Exception as e:
            report.error = f"Could not load Ashby page: {e}"
            return report

        # Wait for Ashby SPA shell to hydrate before checking tabs/inputs
        try:
            await page.wait_for_selector(
                "#_systemfield_name, #_systemfield_email, a[href$='/application'], button:has-text('Apply'), h1, form input",
                timeout=15000,
            )
        except Exception:
            pass

        # Ensure we are on the Application tab (not Overview)
        await self._ensure_application_tab(page)

        # Wait for Ashby React form inputs to mount
        try:
            await page.wait_for_selector(
                "#_systemfield_name, #_systemfield_email, form input, [class*='applicationForm']",
                timeout=15000,
            )
        except Exception:
            body_txt = await self._body_preview(page)
            if _CLOSED_RE.search(body_txt):
                report.error = "This Ashby job posting appears to be closed or removed."
            else:
                report.error = "Could not detect the Ashby application form on this page."
            await self.finalize_overlay(page, report, first_review_scroll=False)
            return report

        # Enrich job metadata (title / location / country)
        await self._enrich_job_meta(page, job, report)

        # 1. Upload Resume.pdf FIRST (target the actual Resume field, not the optional Autofill dropzone)
        if profile.resume_path:
            uploaded = await self._upload_resume(page, profile)
            report.resume_uploaded = uploaded
            if uploaded:
                await asyncio.sleep(1.5)
            else:
                report.add_review("Resume", "Could not auto-attach Resume.pdf — upload manually")
        else:
            report.add_review("Resume", "resume_pdf not configured or file missing in applier/profile.yaml")

        # 2. Fill Ashby's core system fields
        await self._fill_system_fields(page, profile, report)

        # 3. Walk every Ashby field entry container for custom questions
        await self._fill_field_entries(page, job, profile, report)

        # 4. Detect CAPTCHA (Cloudflare Turnstile / hCaptcha)
        report.has_captcha = await self.detect_captcha(page)

        # 5. Inject in-page Review & Submit HUD
        await self.finalize_overlay(page, report)
        return report

    async def _ensure_application_tab(self, page: Page) -> None:
        if await page.locator("#_systemfield_name, #_systemfield_email").count() > 0:
            return
        for sel in (
            'a[href$="/application"]',
            'button:has-text("Apply for this Job")',
            'button:has-text("Application")',
            'a:has-text("Apply for this Job")',
        ):
            try:
                loc = page.locator(sel).first
                if await loc.count() > 0 and await loc.is_visible():
                    await loc.click(timeout=2500)
                    await asyncio.sleep(1.0)
                    return
            except Exception:
                continue

    async def _body_preview(self, page: Page) -> str:
        try:
            return await page.evaluate("() => (document.body?.innerText || '').slice(0, 2000)")
        except Exception:
            return ""

    async def _enrich_job_meta(self, page: Page, job: JobMeta, report: FillReport) -> None:
        try:
            if not job.role:
                h1 = page.locator("h1").first
                if await h1.count() > 0:
                    job.role = (await h1.inner_text(timeout=1000) or "").strip()
                    report.role = job.role
            if not job.country:
                txt = await self._body_preview(page)
                job.country = detect_job_country(location=job.location or txt[:1200], title=job.role)
        except Exception:
            pass

    async def _upload_resume(self, page: Page, profile: ApplicantProfile) -> bool:
        assert profile.resume_path is not None

        # Primary: Ashby's dedicated system Resume input
        sys_resume = page.locator('#_systemfield_resume, input[type="file"][id*="resume" i]').first
        try:
            if await sys_resume.count() > 0:
                if await self.upload_file(sys_resume, profile.resume_path):
                    return True
        except Exception:
            pass

        # Secondary: find the file input inside the field entry labeled "Resume" (not "Autofill")
        file_inputs = page.locator('input[type="file"]')
        count = await file_inputs.count()
        fallback_idx: int | None = None
        for i in range(count):
            fi = file_inputs.nth(i)
            try:
                ctx_text = await fi.evaluate(
                    """el => {
                        const entry = el.closest('[class*="fieldEntry"], [class*="field-entry"], [class*="ashby-application-form-field"], section, div');
                        return (entry ? entry.innerText : '').slice(0, 200).toLowerCase();
                    }"""
                )
                if "autofill" in ctx_text:
                    continue
                if "resume" in ctx_text or "cv" in ctx_text:
                    if await self.upload_file(fi, profile.resume_path):
                        return True
                fallback_idx = i
            except Exception:
                continue

        if fallback_idx is not None:
            return await self.upload_file(file_inputs.nth(fallback_idx), profile.resume_path)
        return False

    async def _fill_system_fields(
        self, page: Page, profile: ApplicantProfile, report: FillReport
    ) -> None:
        sys_text = [
            ("#_systemfield_name", "Name", profile.full_name, True),
            ("#_systemfield_email", "Email", profile.email, True),
        ]
        for sel, label, val, req in sys_text:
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
        phone_loc = page.locator("#_systemfield_phone").first
        try:
            if await phone_loc.count() > 0 and await phone_loc.is_visible():
                if profile.phone and "555-000" not in profile.phone:
                    if await self.fill_text(phone_loc, profile.phone, overwrite=True):
                        report.add_filled("Phone")
                elif await self._element_required(phone_loc):
                    await self.mark_for_review(
                        phone_loc, report, "Phone", "Add personal.phone in applier/profile.yaml"
                    )
        except Exception:
            pass

        # Location autocomplete
        loc_input = page.locator("#_systemfield_location").first
        try:
            if await loc_input.count() > 0 and await loc_input.is_visible() and profile.full_location:
                ok = await self.fill_react_select(page, loc_input, profile.full_location, type_to_search=True)
                if not ok:
                    ok = await self.fill_text(loc_input, profile.full_location, overwrite=True)
                if ok:
                    report.add_filled("Location")
                elif await self._element_required(loc_input):
                    await self.mark_for_review(loc_input, report, "Location", "Select location from suggestions")
        except Exception:
            pass

    async def _fill_field_entries(
        self, page: Page, job: JobMeta, profile: ApplicantProfile, report: FillReport
    ) -> None:
        entries = page.locator(
            '[class*="ashby-application-form-field-entry"], [class*="_fieldEntry_"]'
        )
        count = await entries.count()
        if count == 0:
            # Fallback selector for newer/custom Ashby class names
            entries = page.locator("form > div div:has(> label)")
            count = await entries.count()

        system_ids = {
            "_systemfield_name", "_systemfield_email", "_systemfield_phone",
            "_systemfield_location", "_systemfield_resume",
        }

        for i in range(count):
            entry = entries.nth(i)
            try:
                if not await entry.is_visible():
                    continue
                # Skip system fields already filled above
                has_sys = await entry.evaluate(
                    """(el, sysIds) => {
                        for (const id of sysIds) {
                            if (el.querySelector('#' + CSS.escape(id))) return true;
                        }
                        return false;
                    }""",
                    list(system_ids),
                )
                if has_sys:
                    continue

                label, req = await self._entry_label_and_required(entry)
                if not label:
                    continue
                low_label = label.lower()

                # Skip Resume file upload entry (handled above); flag required Cover Letter upload
                if await entry.locator('input[type="file"]').count() > 0:
                    if "resume" in low_label or "autofill" in low_label:
                        continue
                    if req:
                        await self.mark_for_review(entry, report, label, "File upload required — attach manually")
                    continue

                # 1. Ashby Yes/No toggle buttons (two sibling buttons: Yes / No)
                if await self._try_yesno_buttons(entry, label, req, job, profile, report):
                    continue

                # 2. Radio group
                radios = entry.locator('input[type="radio"]')
                if await radios.count() > 0:
                    await self._handle_radios(entry, radios, label, req, job, profile, report)
                    continue

                # 3. Combobox / searchable select
                combo = entry.locator('input[role="combobox"], input[aria-autocomplete]').first
                if await combo.count() > 0 and await combo.is_visible():
                    await self._handle_combobox(page, combo, label, req, job, profile, report)
                    continue

                # 4. Native <select>
                sel_el = entry.locator("select").first
                if await sel_el.count() > 0 and await sel_el.is_visible():
                    decision = decide_answer(label, profile, job, field_type="select", required=req)
                    if isinstance(decision.value, str) and decision.value:
                        if await self.fill_native_select(sel_el, decision.value):
                            report.add_filled(label)
                        elif req:
                            await self.mark_for_review(sel_el, report, label, f"Could not match '{decision.value}'")
                    elif decision.needs_review:
                        await self.mark_for_review(sel_el, report, label, decision.reason or "Select manually")
                    continue

                # 5. Checkbox(es)
                checks = entry.locator('input[type="checkbox"]')
                chk_count = await checks.count()
                if chk_count > 0:
                    await self._handle_checkboxes(entry, checks, chk_count, label, req, job, profile, report)
                    continue

                # 6. Textarea or text/url/email/tel/number/date input
                text_el = entry.locator(
                    'textarea, input[type="text"], input[type="url"], input[type="email"], '
                    'input[type="tel"], input[type="number"], input[type="date"], input:not([type])'
                ).first
                if await text_el.count() > 0 and await text_el.is_visible():
                    cur = (await text_el.input_value() or "").strip()
                    if cur:
                        continue
                    tag = await text_el.evaluate("e => e.tagName.toLowerCase()")
                    in_type = (await text_el.get_attribute("type") or "text").lower()
                    ftype = "textarea" if tag == "textarea" else in_type
                    decision = decide_answer(label, profile, job, field_type=ftype, required=req)
                    if isinstance(decision.value, str) and decision.value:
                        if await self.fill_text(text_el, decision.value, overwrite=False):
                            report.add_filled(label)
                    elif decision.needs_review:
                        await self.mark_for_review(text_el, report, label, decision.reason or "Fill manually")
            except Exception:
                continue

    async def _try_yesno_buttons(
        self,
        entry: Locator,
        label: str,
        req: bool,
        job: JobMeta,
        profile: ApplicantProfile,
        report: FillReport,
    ) -> bool:
        """Handle Ashby's iconic Yes / No button pair widget."""
        btns = entry.locator("button")
        b_count = await btns.count()
        if b_count != 2:
            return False
        try:
            t0 = (await btns.nth(0).inner_text(timeout=500) or "").strip().lower()
            t1 = (await btns.nth(1).inner_text(timeout=500) or "").strip().lower()
        except Exception:
            return False
        if {t0, t1} != {"yes", "no"}:
            return False

        # Skip if already selected (aria-pressed="true" or active class)
        for idx in (0, 1):
            pressed = (await btns.nth(idx).get_attribute("aria-pressed") or "").lower()
            if pressed == "true":
                return True

        decision = decide_answer(label, profile, job, field_type="boolean", required=req)
        if isinstance(decision.value, str) and decision.value.lower() in ("yes", "no"):
            want = decision.value.lower()
            target_idx = 0 if t0 == want else 1
            await btns.nth(target_idx).click(timeout=2000)
            report.add_filled(label)
        elif decision.needs_review or req:
            await self.mark_for_review(entry, report, label, decision.reason or "Select Yes / No")
        return True

    async def _handle_radios(
        self,
        entry: Locator,
        radios: Locator,
        label: str,
        req: bool,
        job: JobMeta,
        profile: ApplicantProfile,
        report: FillReport,
    ) -> None:
        r_count = await radios.count()
        opt_labels: list[str] = []
        for j in range(r_count):
            r = radios.nth(j)
            if await r.is_checked():
                return
            opt_txt = await r.evaluate(
                """el => {
                    const id = el.id;
                    const l = id ? document.querySelector(`label[for="${CSS.escape(id)}"]`) : el.closest('label');
                    return (l ? l.innerText : (el.parentElement ? el.parentElement.innerText : '')).trim();
                }"""
            )
            opt_labels.append(opt_txt)

        decision = decide_answer(label, profile, job, field_type="radio", required=req)
        if isinstance(decision.value, str) and decision.value:
            best = match_best_option(decision.value, opt_labels)
            if best:
                idx = opt_labels.index(best)
                await radios.nth(idx).click(force=True, timeout=2000)
                report.add_filled(label)
                return
        if decision.needs_review or req:
            await self.mark_for_review(entry, report, label, decision.reason or "Choose an option")

    async def _handle_combobox(
        self,
        page: Page,
        combo: Locator,
        label: str,
        req: bool,
        job: JobMeta,
        profile: ApplicantProfile,
        report: FillReport,
    ) -> None:
        cur = (await combo.input_value() or "").strip()
        if cur:
            return
        decision = decide_answer(label, profile, job, field_type="combobox", required=req)
        if isinstance(decision.value, str) and decision.value:
            searchable = decision.kind in ("school", "location", "major")
            ok = await self.fill_react_select(page, combo, decision.value, type_to_search=searchable)
            if ok:
                report.add_filled(label)
            elif req:
                await self.mark_for_review(combo, report, label, f"Could not match '{decision.value}' — pick manually")
        elif decision.needs_review:
            await self.mark_for_review(combo, report, label, decision.reason or "Select manually")

    async def _handle_checkboxes(
        self,
        entry: Locator,
        checks: Locator,
        chk_count: int,
        label: str,
        req: bool,
        job: JobMeta,
        profile: ApplicantProfile,
        report: FillReport,
    ) -> None:
        if chk_count == 1:
            chk = checks.first
            if await chk.is_checked():
                return
            decision = decide_answer(label, profile, job, field_type="checkbox", required=req)
            if decision.value is True:
                await chk.check(force=True, timeout=2000)
                report.add_filled(label[:60])
            elif req:
                await self.mark_for_review(entry, report, label[:70], "Required checkbox — verify manually")
            return

        # Multi-checkbox group: try matching one option if we have a clear answer
        opt_labels: list[str] = []
        for j in range(chk_count):
            c = checks.nth(j)
            if await c.is_checked():
                return
            txt = await c.evaluate(
                """el => {
                    const l = el.closest('label') || (el.id && document.querySelector(`label[for="${CSS.escape(el.id)}"]`));
                    return (l ? l.innerText : '').trim();
                }"""
            )
            opt_labels.append(txt)

        decision = decide_answer(label, profile, job, field_type="checkbox", required=req)
        if isinstance(decision.value, str) and decision.value:
            best = match_best_option(decision.value, opt_labels)
            if best:
                await checks.nth(opt_labels.index(best)).check(force=True, timeout=2000)
                report.add_filled(label)
                return
        if req:
            await self.mark_for_review(entry, report, label, decision.reason or "Select checkbox option(s)")

    async def _entry_label_and_required(self, entry: Locator) -> tuple[str, bool]:
        try:
            data = await entry.evaluate(
                """el => {
                    const lbl = el.querySelector('label, legend, [class*="_label_"], [class*="question-title"]');
                    const text = lbl ? (lbl.innerText || '').trim() : '';
                    const hasReqClass = Boolean(el.querySelector('[class*="_required_"], [class*="required"]'));
                    const hasReqAttr = Boolean(el.querySelector('[required], [aria-required="true"]'));
                    const hasStar = text.includes('*');
                    return { text, req: hasReqClass || hasReqAttr || hasStar };
                }"""
            )
            return normalize_label(data.get("text") or ""), bool(data.get("req"))
        except Exception:
            return "", False

    async def _element_required(self, el: Locator) -> bool:
        try:
            if await el.get_attribute("required") is not None:
                return True
            if (await el.get_attribute("aria-required") or "").lower() == "true":
                return True
            entry = el.locator("xpath=ancestor::*[contains(@class,'fieldEntry') or contains(@class,'field-entry')][1]")
            if await entry.count() > 0:
                _, req = await self._entry_label_and_required(entry.first)
                return req
        except Exception:
            pass
        return False
