"""Greenhouse ATS form filler.

Supports:
  - Modern Greenhouse React Remix UI (job-boards.greenhouse.io / job-boards.eu.greenhouse.io)
  - Legacy Greenhouse UI (boards.greenhouse.io)
  - Custom company career pages embedding a Greenhouse iframe (?gh_jid=...)
"""

from __future__ import annotations

import asyncio
import re

from playwright.async_api import Frame, Locator, Page

from ..ats_detect import is_direct_greenhouse_host
from ..profile import ApplicantProfile, detect_job_country
from ..question_matcher import JobMeta, decide_answer, match_best_option, normalize_label
from .base import BaseFiller, FillReport, Scope

_STANDARD_IDS = frozenset({
    "first_name", "last_name", "preferred_name", "email", "phone",
    "candidate-location", "resume", "cover_letter", "country",
})

_CLOSED_RE = re.compile(
    r"(job\s+(post\s+)?not\s+found|no\s+longer\s+(open|accepting)|position\s+has\s+been\s+filled|"
    r"this\s+job\s+is\s+no\s+longer\s+available|sorry,\s+we\s+couldn't\s+find)",
    re.IGNORECASE,
)


class GreenhouseFiller(BaseFiller):
    ats_name = "greenhouse"

    async def fill(self, page: Page, job: JobMeta, profile: ApplicantProfile) -> FillReport:
        report = FillReport(url=job.url, ats="greenhouse", company=job.company, role=job.role)

        try:
            await page.goto(job.url, wait_until="domcontentloaded", timeout=30000)
        except Exception as e:
            report.error = f"Could not load Greenhouse page: {e}"
            return report

        await asyncio.sleep(1.2)

        # Locate the Greenhouse form scope (direct page or embedded greenhouse.io iframe)
        scope = await self._resolve_form_scope(page)
        if scope is None:
            # Check if the posting is closed
            try:
                body_txt = await page.evaluate("() => (document.body?.innerText || '').slice(0, 2000)")
            except Exception:
                body_txt = ""
            if _CLOSED_RE.search(body_txt):
                report.error = "This Greenhouse job posting appears to be closed or removed."
            else:
                report.error = (
                    "Could not locate a Greenhouse application form on this page. "
                    "The page is open in Chrome if you want to click Apply manually."
                )
            await self.finalize_overlay(page, report, first_review_scroll=False)
            return report

        # Enrich job metadata (title / location / country) from the live page if missing
        await self._enrich_job_meta(scope, page, job, report)

        # 1. Upload Resume FIRST so Greenhouse's auto-parser finishes before we write clean fields
        if profile.resume_path:
            uploaded = await self._upload_resume(scope, profile)
            report.resume_uploaded = uploaded
            if uploaded:
                # Give Greenhouse's client-side resume parser a moment to settle
                await asyncio.sleep(2.0)
            else:
                report.add_review("Resume", "Could not auto-attach Resume.pdf — upload manually")
        else:
            report.add_review("Resume", "resume_pdf not configured or file missing in applier/profile.yaml")

        # 2. Fill core standard fields (always overwriting any messy resume-parser output)
        await self._fill_standard_fields(scope, profile, report)

        # 3. Fill structured education section if Greenhouse Remix renders it (#school--0 etc.)
        await self._fill_education_block(scope, profile, report)

        # 4. Walk remaining custom questions & EEO controls
        await self._fill_remaining_fields(scope, job, profile, report)

        # 5. Detect CAPTCHA
        report.has_captcha = await self.detect_captcha(scope) or await self.detect_captcha(page)

        # 6. Inject in-page Review & Submit banner (passing iframe scope when embedded)
        await self.finalize_overlay(page, report, scope=scope)
        return report

    async def _resolve_form_scope(self, page: Page) -> Scope | None:
        """Find the Greenhouse form on the page, inside an iframe, or after clicking Apply."""
        # Wait briefly for dynamic React hydration or iframe mount
        for attempt in range(4):
            found = await self._find_existing_scope(page)
            if found is not None:
                return found

            # On custom career sites (?gh_jid=...) or overview pages, try clicking an Apply button once
            if attempt == 1:
                for sel in (
                    'button:has-text("Apply for this job")',
                    'a:has-text("Apply for this job")',
                    'button:has-text("Apply Now")',
                    'a:has-text("Apply Now")',
                    'button:has-text("Apply")',
                ):
                    try:
                        btn = page.locator(sel).first
                        if await btn.count() > 0 and await btn.is_visible():
                            await btn.click(timeout=2000)
                            await asyncio.sleep(1.2)
                            break
                    except Exception:
                        continue
            else:
                await asyncio.sleep(0.8)

        return await self._find_existing_scope(page)

    async def _find_existing_scope(self, page: Page) -> Scope | None:
        # 1. Check embedded Greenhouse iframes first (safe allowlisted host check)
        for frame in page.frames:
            if frame == page.main_frame:
                continue
            if is_direct_greenhouse_host(frame.url):
                try:
                    if await frame.locator("#first_name, #application-form, #application_form").count() > 0:
                        return frame
                except Exception:
                    continue

        # 2. Check main page if it's greenhouse.io OR explicitly has a Greenhouse form signature
        try:
            has_core = (
                await page.locator("#first_name").count() > 0
                and await page.locator("#last_name").count() > 0
                and await page.locator("#email").count() > 0
            )
            if is_direct_greenhouse_host(page.url) and (
                has_core or await page.locator("#application-form, #application_form").count() > 0
            ):
                return page
            if has_core and await page.locator("#application-form, #application_form, .application--form, #grnhse_app").count() > 0:
                return page
        except Exception:
            pass
        return None

    async def _enrich_job_meta(self, scope: Scope, page: Page, job: JobMeta, report: FillReport) -> None:
        try:
            if not job.role:
                h1 = scope.locator("h1").first
                if await h1.count() > 0:
                    job.role = (await h1.inner_text(timeout=1000) or "").strip()
                    report.role = job.role
            if not job.country:
                header_text = await scope.evaluate(
                    "() => (document.querySelector('.job__header, .app-title, header, h1')?.parentElement?.innerText || document.body?.innerText || '').slice(0, 1500)"
                )
                job.country = detect_job_country(location=job.location or header_text, title=job.role)
        except Exception:
            pass

    async def _upload_resume(self, scope: Scope, profile: ApplicantProfile) -> bool:
        assert profile.resume_path is not None
        selectors = [
            'input[type="file"]#resume',
            'input[type="file"][name*="resume" i]',
            'input[type="file"][aria-label*="resume" i]',
            'div[data-field="resume"] input[type="file"]',
            'input[type="file"]',
        ]
        for sel in selectors:
            try:
                loc = scope.locator(sel)
                if await loc.count() > 0:
                    if await self.upload_file(loc.first, profile.resume_path):
                        return True
            except Exception:
                continue
        return False

    async def _fill_standard_fields(
        self, scope: Scope, profile: ApplicantProfile, report: FillReport
    ) -> None:
        pairs = [
            ("#first_name", "First Name", profile.first_name, True),
            ("#last_name", "Last Name", profile.last_name, True),
            ("#preferred_name", "Preferred Name", profile.preferred_name, False),
            ("#email", "Email", profile.email, True),
        ]
        for sel, label, val, req in pairs:
            loc = scope.locator(sel).first
            try:
                if await loc.count() == 0 or not await loc.is_visible():
                    continue
            except Exception:
                continue
            if val and await self.fill_text(loc, val, overwrite=True):
                report.add_filled(label)
            elif req:
                await self.mark_for_review(loc, report, label, f"Missing {label} in applier/profile.yaml")

        # Phone field
        phone_loc = scope.locator("#phone").first
        try:
            if await phone_loc.count() > 0 and await phone_loc.is_visible():
                if profile.phone and "555-000" not in profile.phone:
                    if await self.fill_text(phone_loc, profile.phone, overwrite=True):
                        report.add_filled("Phone")
                else:
                    is_req = await self._is_required(phone_loc)
                    if is_req:
                        await self.mark_for_review(
                            phone_loc, report, "Phone", "Add personal.phone in applier/profile.yaml"
                        )
        except Exception:
            pass

        # Location combobox (#candidate-location in Remix UI)
        loc_input = scope.locator("#candidate-location").first
        try:
            if await loc_input.count() > 0 and await loc_input.is_visible() and profile.full_location:
                role = (await loc_input.get_attribute("role") or "").lower()
                if role == "combobox":
                    ok = await self.fill_react_select(scope, loc_input, profile.full_location, type_to_search=True)
                    if not ok and profile.city:
                        ok = await self.fill_react_select(scope, loc_input, profile.city, type_to_search=True)
                else:
                    ok = await self.fill_text(loc_input, profile.full_location, overwrite=True)
                if ok:
                    report.add_filled("Location")
                elif await self._is_required(loc_input):
                    await self.mark_for_review(loc_input, report, "Location", "Select location from dropdown")
        except Exception:
            pass

    async def _fill_education_block(
        self, scope: Scope, profile: ApplicantProfile, report: FillReport
    ) -> None:
        """Handle Greenhouse Remix's structured education inputs (#school--0, #degree--0, etc.)."""
        edu_comboboxes = [
            ("#school--0", "School", profile.school, True),
            ("#degree--0", "Degree", profile.degree, False),
            ("#discipline--0", "Discipline", profile.major, False),
            ("#start-month--0", "Start Month", profile.start_month, False),
            ("#end-month--0", "End Month", profile.graduation_month, False),
        ]
        for sel, label, val, searchable in edu_comboboxes:
            if not val:
                continue
            loc = scope.locator(sel).first
            try:
                if await loc.count() == 0 or not await loc.is_visible():
                    continue
                ok = await self.fill_react_select(scope, loc, val, type_to_search=searchable)
                if not ok and sel == "#discipline--0" and "software engineering" in val.lower():
                    ok = await self.fill_react_select(scope, loc, "Computer Science", type_to_search=True)
                if ok:
                    report.add_filled(label)
            except Exception:
                continue

        edu_texts = [
            ("#start-year--0", "Start Year", profile.start_year),
            ("#end-year--0", "End Year", profile.graduation_year),
        ]
        for sel, label, val in edu_texts:
            if not val:
                continue
            loc = scope.locator(sel).first
            try:
                if await loc.count() > 0 and await loc.is_visible():
                    if await self.fill_text(loc, val, overwrite=True):
                        report.add_filled(label)
            except Exception:
                continue

    async def _fill_remaining_fields(
        self, scope: Scope, job: JobMeta, profile: ApplicantProfile, report: FillReport
    ) -> None:
        form = scope.locator("#application-form, #application_form, form").first
        root = form if await form.count() > 0 else scope

        handled_ids = set(_STANDARD_IDS) | {
            "school--0", "degree--0", "discipline--0",
            "start-month--0", "start-year--0", "end-month--0", "end-year--0",
        }

        # A. Text inputs & textareas
        text_inputs = root.locator(
            'input[type="text"], input[type="url"], input[type="email"], '
            'input[type="tel"], input[type="number"], input[type="date"], '
            'input:not([type]), textarea'
        )
        count = await text_inputs.count()
        for i in range(count):
            el = text_inputs.nth(i)
            try:
                if not await el.is_visible():
                    continue
                role = (await el.get_attribute("role") or "").lower()
                if role == "combobox":
                    continue  # Handled in React-Select pass below
                el_id = (await el.get_attribute("id") or "").strip()
                if el_id in handled_ids:
                    continue
                # Skip internal React-Select search/dummy inputs inside a select wrapper
                cls = (await el.get_attribute("class") or "").lower()
                if "select__input" in cls:
                    continue
                in_select_shell = await el.evaluate(
                    "e => Boolean(e.closest('.select__control, .select-shell, [class*=\"select__control\"]'))"
                )
                if in_select_shell:
                    continue

                cur_val = (await el.input_value() or "").strip()
                if cur_val:
                    continue

                label = await self._extract_label(scope, el)
                if not label:
                    continue
                req = await self._is_required(el, label)
                in_type = (await el.get_attribute("type") or "text").lower()
                tag = await el.evaluate("e => e.tagName.toLowerCase()")
                ftype = "textarea" if tag == "textarea" else in_type
                name_attr = (await el.get_attribute("name") or "").strip()

                decision = decide_answer(
                    label, profile, job, field_type=ftype, required=req, name_attr=name_attr
                )
                if isinstance(decision.value, str) and decision.value:
                    if await self.fill_text(el, decision.value, overwrite=False):
                        report.add_filled(label)
                elif decision.needs_review:
                    await self.mark_for_review(el, report, label, decision.reason or "Fill manually")
            except Exception:
                continue

        # B. React-Select / ARIA combobox dropdowns (custom questions + Remix EEO)
        comboboxes = root.locator('input[role="combobox"]')
        cb_count = await comboboxes.count()
        for i in range(cb_count):
            cb = comboboxes.nth(i)
            try:
                if not await cb.is_visible():
                    continue
                el_id = (await cb.get_attribute("id") or "").strip()
                if el_id in handled_ids:
                    continue

                # Skip if a value is already selected in this React-Select control
                already_selected = await cb.evaluate(
                    """el => {
                        const ctrl = el.closest('.select__control, [class*="select__control"], [class*="select-shell"]');
                        if (!ctrl) return false;
                        const single = ctrl.querySelector('.select__single-value, [class*="singleValue"]');
                        const multi = ctrl.querySelector('.select__multi-value, [class*="multiValue"]');
                        return Boolean((single && single.textContent.trim()) || multi);
                    }"""
                )
                if already_selected:
                    continue

                label = await self._extract_label(scope, cb)
                if not label:
                    continue
                # Don't touch phone country-code dropdown
                if label.lower().strip() in ("country", "country code") and el_id == "country":
                    continue

                req = await self._is_required(cb, label)
                name_attr = (await cb.get_attribute("name") or el_id).strip()
                decision = decide_answer(
                    label, profile, job, field_type="combobox", required=req, name_attr=name_attr
                )

                if isinstance(decision.value, str) and decision.value:
                    searchable = decision.kind in ("school", "location", "major")
                    ok = await self.fill_react_select(scope, cb, decision.value, type_to_search=searchable)
                    if not ok and decision.kind == "major" and "software engineering" in decision.value.lower():
                        ok = await self.fill_react_select(scope, cb, "Computer Science", type_to_search=True)
                    if ok:
                        report.add_filled(label)
                    elif req:
                        await self.mark_for_review(cb, report, label, f"Could not match '{decision.value}' — pick manually")
                elif decision.needs_review:
                    await self.mark_for_review(cb, report, label, decision.reason or "Select manually")
            except Exception:
                continue

        # C. Native <select> dropdowns (legacy Greenhouse & some EEO blocks)
        selects = root.locator("select")
        sel_count = await selects.count()
        for i in range(sel_count):
            sel_el = selects.nth(i)
            try:
                if not await sel_el.is_visible():
                    continue
                el_id = (await sel_el.get_attribute("id") or "").strip()
                if el_id in handled_ids:
                    continue
                cur = (await sel_el.input_value() or "").strip()
                if cur:
                    continue
                label = await self._extract_label(scope, sel_el)
                if not label:
                    continue
                req = await self._is_required(sel_el, label)
                name_attr = (await sel_el.get_attribute("name") or el_id).strip()
                decision = decide_answer(
                    label, profile, job, field_type="select", required=req, name_attr=name_attr
                )
                if isinstance(decision.value, str) and decision.value:
                    if await self.fill_native_select(sel_el, decision.value):
                        report.add_filled(label)
                    elif req:
                        await self.mark_for_review(sel_el, report, label, f"Could not match '{decision.value}'")
                elif decision.needs_review:
                    await self.mark_for_review(sel_el, report, label, decision.reason or "Select manually")
            except Exception:
                continue

        # D. Checkboxes (privacy/consent or required checkbox groups)
        checkboxes = root.locator('input[type="checkbox"]')
        chk_count = await checkboxes.count()
        for i in range(chk_count):
            chk = checkboxes.nth(i)
            try:
                if not await chk.is_visible() or await chk.is_checked():
                    continue
                label = await self._extract_label(scope, chk)
                if not label:
                    continue
                req = await self._is_required(chk, label)
                decision = decide_answer(label, profile, job, field_type="checkbox", required=req)
                if decision.value is True:
                    await chk.check(timeout=2000)
                    report.add_filled(label[:60])
                elif req:
                    await self.mark_for_review(chk, report, label[:70], "Required checkbox — verify manually")
            except Exception:
                continue

        # E. Radio groups inside fieldsets
        fieldsets = root.locator("fieldset")
        fs_count = await fieldsets.count()
        for i in range(fs_count):
            fs = fieldsets.nth(i)
            try:
                radios = fs.locator('input[type="radio"]')
                r_count = await radios.count()
                if r_count == 0:
                    continue
                # Skip if already answered
                any_checked = False
                opt_labels: list[str] = []
                for j in range(r_count):
                    r = radios.nth(j)
                    if await r.is_checked():
                        any_checked = True
                        break
                    opt_labels.append(await self._extract_label(scope, r))
                if any_checked:
                    continue

                legend = fs.locator("legend").first
                q_label = (await legend.inner_text(timeout=500) or "").strip() if await legend.count() > 0 else ""
                if not q_label:
                    continue
                req = "*" in q_label or await radios.first.get_attribute("required") is not None
                decision = decide_answer(q_label, profile, job, field_type="radio", required=req)
                if isinstance(decision.value, str) and decision.value:
                    best = match_best_option(decision.value, opt_labels)
                    if best:
                        idx = opt_labels.index(best)
                        await radios.nth(idx).check(timeout=2000)
                        report.add_filled(normalize_label(q_label))
                        continue
                if decision.needs_review or req:
                    await self.mark_for_review(fs, report, normalize_label(q_label), decision.reason or "Choose option")
            except Exception:
                continue

    async def _extract_label(self, scope: Scope, el: Locator) -> str:
        try:
            text = await el.evaluate(
                """el => {
                    const id = el.getAttribute('id');
                    if (id) {
                        const lbl = document.querySelector(`label[for="${CSS.escape(id)}"]`);
                        if (lbl && lbl.innerText.trim()) return lbl.innerText.trim();
                    }
                    const ariaLabel = el.getAttribute('aria-label');
                    if (ariaLabel && ariaLabel.trim()) return ariaLabel.trim();
                    const labelledBy = el.getAttribute('aria-labelledby');
                    if (labelledBy) {
                        const parts = labelledBy.split(/\\s+/).map(rid => {
                            const node = document.getElementById(rid);
                            return node ? node.innerText.trim() : '';
                        }).filter(Boolean);
                        if (parts.length) return parts.join(' ');
                    }
                    const wrapLbl = el.closest('label');
                    if (wrapLbl && wrapLbl.innerText.trim()) return wrapLbl.innerText.trim();
                    const field = el.closest('.field, .input-wrapper, .select, .checkbox, [class*="field"]');
                    if (field) {
                        const l = field.querySelector('label, legend');
                        if (l && l.innerText.trim()) return l.innerText.trim();
                    }
                    return el.getAttribute('placeholder') || '';
                }"""
            )
            return normalize_label(text or "")
        except Exception:
            return ""

    async def _is_required(self, el: Locator, raw_label: str = "") -> bool:
        try:
            if await el.get_attribute("required") is not None:
                return True
            if (await el.get_attribute("aria-required") or "").lower() == "true":
                return True
            has_star = await el.evaluate(
                """el => {
                    const id = el.getAttribute('id');
                    const lbl = id ? document.querySelector(`label[for="${CSS.escape(id)}"]`) : null;
                    if (lbl && (lbl.innerText.includes('*') || lbl.querySelector('.asterisk, .required'))) return true;
                    const field = el.closest('.field, .input-wrapper, .select, [class*="field"]');
                    if (field) {
                        const l = field.querySelector('label, legend');
                        if (l && (l.innerText.includes('*') || l.querySelector('.asterisk, .required'))) return true;
                    }
                    return false;
                }"""
            )
            return bool(has_star or "*" in raw_label)
        except Exception:
            return "*" in raw_label
