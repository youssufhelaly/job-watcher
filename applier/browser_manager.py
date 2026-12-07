"""Persistent visible browser manager for Auto-Fill.

Uses a single persistent Google Chrome (or Chromium fallback) window on your
Mac so every '⚡ Auto-Fill' click opens as a clean tab in one browser window,
never loses session cookies, avoids headless bot-detection flags, and stays
open until you review and click Submit.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Awaitable, Callable

from playwright.async_api import BrowserContext, Page, Playwright, async_playwright

from .ats_detect import normalize_apply_url
from .fillers import FillReport, get_filler
from .fillers.base import watch_for_submission
from .profile import APPLIER_DIR, ApplicantProfile, detect_job_country
from .question_matcher import JobMeta

DEFAULT_USER_DATA_DIR = APPLIER_DIR / "browser_profile"


class BrowserManager:
    def __init__(
        self,
        *,
        user_data_dir: Path | None = None,
        channel: str | None = None,
    ) -> None:
        self._user_data_dir = (user_data_dir or DEFAULT_USER_DATA_DIR).resolve()
        self._channel = (channel if channel is not None else os.environ.get("BROWSER_CHANNEL", "chrome")).strip()
        self._pw: Playwright | None = None
        self._context: BrowserContext | None = None
        self._fill_lock = asyncio.Lock()
        self._watchers: set[asyncio.Task[bool]] = set()

    async def _ensure_context(self) -> BrowserContext:
        if self._context is not None:
            # Verify the user hasn't closed the Chrome window entirely
            try:
                _ = self._context.pages
                return self._context
            except Exception:
                self._context = None

        if self._pw is None:
            self._pw = await async_playwright().start()

        self._user_data_dir.mkdir(parents=True, exist_ok=True)
        launch_kwargs = {
            "user_data_dir": str(self._user_data_dir),
            "headless": False,
            "viewport": None,  # Use natural Chrome window sizing
            "args": [
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
            ],
        }

        if self._channel and self._channel.lower() != "chromium":
            try:
                self._context = await self._pw.chromium.launch_persistent_context(
                    channel=self._channel,
                    **launch_kwargs,
                )
                return self._context
            except Exception as exc:
                print(
                    f"[applier] Could not launch channel={self._channel!r} ({exc}); "
                    "falling back to Playwright bundled Chromium."
                )

        self._context = await self._pw.chromium.launch_persistent_context(**launch_kwargs)
        return self._context

    async def fill_job(
        self,
        url: str,
        profile: ApplicantProfile,
        *,
        company: str = "",
        role: str = "",
        location: str = "",
        tags: list[str] | None = None,
        on_submitted: Callable[[], Awaitable[None]] | None = None,
    ) -> tuple[FillReport, Page | None]:
        """Validate URL, open a fresh visible Chrome tab, fill the ATS form,
        and stop strictly before Submit.
        """
        norm_url, ats = normalize_apply_url(url)
        country = detect_job_country(location=location, title=role, tags=tags)
        job = JobMeta(
            url=norm_url,
            ats=ats,
            company=company,
            role=role,
            location=location,
            country=country,
        )

        # Serialize active typing/filling so simultaneous clicks don't steal focus
        async with self._fill_lock:
            ctx = await self._ensure_context()
            page = await ctx.new_page()
            try:
                await page.bring_to_front()
            except Exception:
                pass

            filler = get_filler(ats)
            report = await filler.fill(page, job, profile)
            try:
                await page.bring_to_front()
            except Exception:
                pass

        if on_submitted and not report.error:
            initial_url = page.url
            task = asyncio.create_task(
                watch_for_submission(page, initial_url, on_submitted)
            )
            self._watchers.add(task)
            task.add_done_callback(self._watchers.discard)

        return report, page

    async def close(self) -> None:
        for task in list(self._watchers):
            task.cancel()
        self._watchers.clear()
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:
                pass
            self._context = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None
