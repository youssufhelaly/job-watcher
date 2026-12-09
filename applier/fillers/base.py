"""Shared Playwright filling primitives, report types, and submission watcher."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from playwright.async_api import Frame, Locator, Page

from ..ats_detect import is_direct_greenhouse_host
from ..overlay import inject_review_overlay
from ..profile import ApplicantProfile
from ..question_matcher import JobMeta, match_best_option

Scope = Page | Frame

_CONFIRMATION_RE = re.compile(
    r"(thank\s+you\s+for\s+applying|application\s+(has\s+been\s+)?(submitted|received)|"
    r"we\s+(have\s+)?received\s+your\s+application|thanks\s+for\s+applying|"
    r"your\s+application\s+was\s+submitted|successfully\s+submitted)",
    re.IGNORECASE,
)

_CONFIRMATION_URL_TOKENS = ("confirmation", "thank-you", "thanks", "submitted", "success")
_ATS_FRAME_HOSTS = ("jobs.ashbyhq.com", "jobs.lever.co", "jobs.eu.lever.co")


def _is_ats_frame_url(url: str) -> bool:
    if not url:
        return False
    if is_direct_greenhouse_host(url):
        return True
    low = url.lower()
    return any(f"://{host}/" in low or low.endswith(f"://{host}") for host in _ATS_FRAME_HOSTS)


def _has_confirmation_url(cur_url: str, initial_urls: set[str]) -> bool:
    if not cur_url or cur_url in initial_urls:
        return False
    url_lower = cur_url.lower()
    return any(tok in url_lower for tok in _CONFIRMATION_URL_TOKENS)


async def _scope_has_visible_submit(scope: Scope) -> bool:
    try:
        return await scope.locator(
            'button[type="submit"]:visible, input[type="submit"]:visible'
        ).count() > 0
    except Exception:
        return False


async def _scope_has_confirmation(scope: Scope) -> bool:
    try:
        body_text = await scope.evaluate(
            "() => (document.body && document.body.innerText ? document.body.innerText.slice(0, 4000) : '')"
        )
        if not _CONFIRMATION_RE.search(body_text or ""):
            return False
        # Avoid false positives on pages that still show a visible submit button
        return not await _scope_has_visible_submit(scope)
    except Exception:
        return False


@dataclass
class FieldResult:
    label: str
    status: str  # "filled" | "review" | "skipped" | "error"
    reason: str = ""
    review_id: str = ""


@dataclass
class FillReport:
    url: str
    ats: str
    company: str = ""
    role: str = ""
    resume_uploaded: bool = False
    has_captcha: bool = False
    fields: list[FieldResult] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    error: str = ""

    @property
    def filled_count(self) -> int:
        return sum(1 for f in self.fields if f.status == "filled")

    @property
    def needs_review(self) -> list[FieldResult]:
        return [f for f in self.fields if f.status == "review"]

    def add_filled(self, label: str, reason: str = "") -> None:
        low = label.strip().lower()
        # Clear any stale review entry if a later pass successfully filled the same field
        self.fields = [
            f for f in self.fields
            if not (f.status == "review" and f.label.strip().lower() == low)
        ]
        self.fields.append(FieldResult(label=label, status="filled", reason=reason))

    def add_review(self, label: str, reason: str, review_id: str = "") -> None:
        # Avoid duplicate entries for the same field label
        low = label.strip().lower()
        for existing in self.fields:
            if existing.status == "review" and existing.label.strip().lower() == low:
                return
        self.fields.append(FieldResult(label=label, status="review", reason=reason, review_id=review_id))

    def discord_summary(self) -> str:
        title = f"**{self.company}** — {self.role}" if self.company and self.role else (self.company or self.role or self.ats.title())
        lines = [f"⚡ **Auto-Fill Ready** ({self.ats.title()}) — {title}"]
        if self.error:
            lines.append(f"❌ {self.error}")
            return "\n".join(lines)

        resume_badge = "📄 Resume uploaded" if self.resume_uploaded else "⚠️ Resume NOT uploaded"
        lines.append(f"• Filled **{self.filled_count}** field(s) · {resume_badge}")

        if self.has_captcha:
            lines.append("• 🧩 **CAPTCHA detected** — solve it in Chrome before submitting")

        reviews = self.needs_review
        if reviews:
            lines.append(f"• ⚠️ **Needs your review ({len(reviews)}):**")
            for item in reviews[:8]:
                suffix = f" — _{item.reason}_" if item.reason else ""
                lines.append(f"  - `{item.label[:70]}`{suffix}")
            if len(reviews) > 8:
                lines.append(f"  - _...and {len(reviews) - 8} more (highlighted in orange on the page)_")
        else:
            lines.append("• ✅ All detected required fields filled!")

        for note in self.notes[:3]:
            lines.append(f"• ℹ️ {note}")

        lines.append("\n👉 **Chrome tab is open** — give it a quick scan and click **Submit** when ready.")
        return "\n".join(lines)


class BaseFiller:
    """Base class with resilient Playwright helpers shared by all ATS fillers."""

    ats_name: str = ""

    def __init__(self) -> None:
        self._review_counter = 0

    async def fill(self, page: Page, job: JobMeta, profile: ApplicantProfile) -> FillReport:
        raise NotImplementedError

    def _next_review_id(self) -> str:
        self._review_counter += 1
        return f"jw-rev-{self._review_counter}"

    async def mark_for_review(self, locator: Locator, report: FillReport, label: str, reason: str) -> None:
        """Visually outline a field in amber and record it in the report."""
        rid = self._next_review_id()
        try:
            await locator.evaluate(
                """(el, id) => {
                    el.setAttribute('data-jw-review', '1');
                    el.setAttribute('data-jw-review-id', id);
                }""",
                rid,
            )
        except Exception:
            rid = ""
        report.add_review(label=label, reason=reason, review_id=rid)

    async def fill_text(self, locator: Locator, value: str, *, overwrite: bool = True) -> bool:
        """Fill a text/email/tel/url/textarea input safely."""
        if not value:
            return False
        try:
            if not await locator.is_visible():
                return False
            if not await locator.is_editable():
                return False
            if not overwrite:
                cur = (await locator.input_value() or "").strip()
                if cur:
                    return True
            await locator.click(timeout=2000)
            await locator.fill(str(value), timeout=3000)
            return True
        except Exception:
            return False

    async def upload_file(self, locator: Locator, file_path: Path) -> bool:
        """Upload a local PDF to a file input (even if visually hidden behind a custom dropzone)."""
        try:
            await locator.set_input_files(str(file_path), timeout=5000)
            return True
        except Exception:
            return False

    async def fill_native_select(self, select_loc: Locator, desired: str) -> bool:
        """Match and select an option in a standard HTML <select> element."""
        if not desired:
            return False
        try:
            if not await select_loc.is_visible():
                return False
            options_data: list[dict[str, str]] = await select_loc.evaluate(
                """el => Array.from(el.options).map(o => ({
                    text: (o.textContent || '').trim(),
                    value: o.value || ''
                }))"""
            )
            labels = [o["text"] for o in options_data if o["text"]]
            best = match_best_option(desired, labels)
            if not best:
                return False
            await select_loc.select_option(label=best, timeout=3000)
            return True
        except Exception:
            return False

    async def fill_react_select(
        self,
        scope: Scope,
        input_loc: Locator,
        desired: str,
        *,
        type_to_search: bool = False,
    ) -> bool:
        """Select an option from a React-Select / ARIA combobox widget.

        Works for Greenhouse Remix (`.select__control` / `role="combobox"`)
        and Ashby searchable dropdowns. Explicitly ignores hidden phone-code
        (`.iti__country`) options and scopes to the active visible listbox.
        Always presses Escape if no option matches so menus never stay open.
        """
        if not desired:
            return False
        try:
            if not await input_loc.is_visible():
                return False
            await input_loc.scroll_into_view_if_needed(timeout=2000)

            # Click the enclosing React-Select control when available (the
            # inner <input class="select__input"> is often only ~7px wide).
            ctrl = input_loc.locator("xpath=ancestor::*[contains(@class,'select__control')][1]")
            if await ctrl.count() > 0:
                await ctrl.first.click(timeout=2500)
            else:
                await input_loc.click(timeout=2500)
            await asyncio.sleep(0.25)

            async def _get_visible_options() -> tuple[Locator, list[str]]:
                # Prefer the exact listbox referenced by aria-controls if mounted
                ctrl_id = (await input_loc.get_attribute("aria-controls") or "").strip()
                if ctrl_id:
                    exact = scope.locator(f'[id="{ctrl_id}"] [role="option"]:visible')
                    if await exact.count() > 0:
                        cnt = min(await exact.count(), 80)
                        txts = [
                            (await exact.nth(idx).inner_text(timeout=400) or "").strip()
                            for idx in range(cnt)
                        ]
                        return exact, txts

                loc = scope.locator(
                    '.select__option:visible, '
                    '[role="listbox"]:visible [role="option"]:visible:not(.iti__country), '
                    '[role="option"]:visible:not(.iti__country)'
                )
                cnt = min(await loc.count(), 80)
                txts: list[str] = []
                for idx in range(cnt):
                    try:
                        txts.append((await loc.nth(idx).inner_text(timeout=400) or "").strip())
                    except Exception:
                        txts.append("")
                return loc, txts

            if type_to_search:
                await input_loc.fill("", timeout=1500)
                await input_loc.type(desired, delay=25, timeout=4000)
                await asyncio.sleep(0.9)

            option_loc, texts = await _get_visible_options()

            # If clicking didn't open the menu, try ArrowDown or typing
            if not texts:
                await input_loc.press("ArrowDown")
                await asyncio.sleep(0.3)
                option_loc, texts = await _get_visible_options()

            if not texts and not type_to_search:
                await input_loc.type(desired[:24], delay=25, timeout=3000)
                await asyncio.sleep(0.8)
                option_loc, texts = await _get_visible_options()

            if not texts:
                await input_loc.press("Escape")
                return False

            best = match_best_option(desired, texts)
            if not best and not type_to_search:
                # Retry by filtering the combobox via typing (great for long lists!)
                await input_loc.fill("", timeout=1500)
                await input_loc.type(desired, delay=25, timeout=4000)
                await asyncio.sleep(0.8)
                option_loc, texts = await _get_visible_options()
                best = match_best_option(desired, texts)

            if best:
                best_idx = texts.index(best)
                await option_loc.nth(best_idx).click(timeout=2500)
                await asyncio.sleep(0.2)
                return True

            await input_loc.press("Escape")
            return False
        except Exception:
            try:
                await input_loc.press("Escape")
            except Exception:
                pass
            return False

    async def detect_captcha(self, scope: Scope) -> bool:
        """Detect common CAPTCHA widgets (Turnstile, hCaptcha, reCAPTCHA)."""
        selectors = [
            'iframe[src*="challenges.cloudflare.com"]',
            'iframe[src*="hcaptcha.com"]',
            'iframe[src*="recaptcha"]',
            '.cf-turnstile',
            '.h-captcha',
            '.g-recaptcha',
            '[data-sitekey]',
        ]
        for sel in selectors:
            try:
                if await scope.locator(sel).count() > 0:
                    return True
            except Exception:
                continue
        return False

    async def finalize_overlay(
        self,
        page: Page,
        report: FillReport,
        first_review_scroll: bool = True,
        *,
        scope: Scope | None = None,
    ) -> None:
        """Inject the in-page Review & Submit HUD and scroll to the first item needing input."""
        subtitle = " — ".join(p for p in (report.company, report.role) if p)
        review_payload = [
            {"label": r.label, "reason": r.reason, "reviewId": r.review_id}
            for r in report.needs_review
        ]
        await inject_review_overlay(
            page,
            subtitle=subtitle,
            filled_count=report.filled_count,
            resume_uploaded=report.resume_uploaded,
            has_captcha=report.has_captcha,
            needs_review=review_payload,
            scope=scope,
        )
        if first_review_scroll:
            try:
                first_rid = next((r.review_id for r in report.needs_review if r.review_id), "")
                if first_rid:
                    search_scopes: list[Scope] = []
                    if scope is not None:
                        search_scopes.append(scope)
                    if page not in search_scopes:
                        search_scopes.append(page)
                    for sc in search_scopes:
                        target = sc.locator(f'[data-jw-review-id="{first_rid}"]')
                        if await target.count() > 0:
                            if sc is not page and sc != getattr(page, "main_frame", None):
                                try:
                                    frame_el = await sc.frame_element()
                                    await frame_el.scroll_into_view_if_needed(timeout=2000)
                                except Exception:
                                    pass
                            await target.first.scroll_into_view_if_needed(timeout=2000)
                            break
            except Exception:
                pass


async def watch_for_submission(
    page: Page,
    initial_url: str,
    on_submitted: Callable[[], Awaitable[None]],
    timeout_seconds: int = 1200,
    poll_interval: float = 2.5,
) -> bool:
    """Passively observe a filled tab until the user submits the form or closes the tab.

    NEVER clicks Submit or mutates the page. Polls both the top-level page and
    any embedded ATS iframes (e.g. `?gh_jid=...` Greenhouse embeds) for
    standard confirmation URL / text patterns so we can log the application
    and react ✅ on Discord automatically once YOU submit.
    """
    tracked_frames: dict[Any, str] = {}

    def _sync_ats_frames() -> None:
        try:
            frames = list(page.frames)
        except Exception:
            return
        main_frame = getattr(page, "main_frame", None)
        live = set()
        for f in frames:
            if f == main_frame:
                continue
            try:
                if f.is_detached():
                    continue
                live.add(f)
                if f not in tracked_frames and _is_ats_frame_url(f.url or ""):
                    tracked_frames[f] = f.url or ""
            except Exception:
                continue
        for f in list(tracked_frames):
            if f not in live:
                tracked_frames.pop(f, None)

    _sync_ats_frames()

    elapsed = 0.0
    while elapsed < timeout_seconds:
        await asyncio.sleep(poll_interval)
        elapsed += poll_interval
        if page.is_closed():
            return False
        try:
            _sync_ats_frames()

            # 1. Check top-level page URL & confirmation body
            if _has_confirmation_url(page.url or "", {initial_url}):
                await on_submitted()
                return True

            if await _scope_has_confirmation(page):
                # Also make sure no active embedded ATS iframe still shows a Submit button
                iframe_still_open = False
                for frame in list(tracked_frames):
                    if await _scope_has_visible_submit(frame):
                        iframe_still_open = True
                        break
                if not iframe_still_open:
                    await on_submitted()
                    return True

            # 2. Check embedded ATS iframes (e.g. cross-origin Greenhouse ?gh_jid= embeds)
            for frame, init_frame_url in list(tracked_frames.items()):
                try:
                    if frame.is_detached():
                        continue
                    if _has_confirmation_url(frame.url or "", {init_frame_url}):
                        await on_submitted()
                        return True
                    if await _scope_has_confirmation(frame):
                        await on_submitted()
                        return True
                except Exception:
                    continue
        except Exception:
            if page.is_closed():
                return False
    return False
