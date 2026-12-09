"""Local Discord Gateway listener for '⚡ Auto-Fill' button clicks.

Connects outbound over the Discord Gateway using the same DISCORD_BOT_TOKEN
already used by check_jobs.py (no public endpoint, no server, no privileged
intents needed).

Supports:
  1. Clicking the green '⚡ Auto-Fill' button on any new supported job card.
  2. Right-clicking ANY older job card -> Apps -> '⚡ Auto-Fill Job'.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import discord
from discord import app_commands
from dotenv import load_dotenv

from .ats_detect import detect_ats
from .browser_manager import BrowserManager
from .profile import APPLIER_DIR, load_profile
from .tesla_watcher import is_tesla_watch_enabled, run_tesla_watcher_loop

STATE_DIR = APPLIER_DIR / "state"
APPLIED_LOG = STATE_DIR / "applied.jsonl"

_URL_RE = re.compile(r"https?://[^\s)\]>\"']+")


def _parse_id_allowlist(env_name: str) -> set[str]:
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return set()
    return {tok.strip() for tok in raw.split(",") if tok.strip().isdigit()}


def _clean_company_prefix(text: str) -> str:
    return re.sub(r"^[^A-Za-z0-9]+", "", (text or "").strip()).strip()


def extract_job_from_message(message: discord.Message) -> dict[str, Any]:
    """Extract job URL, company, role, location, and tags from a Discord job card."""
    url = ""

    # 1. Preferred: sibling Link button on the card's Action Row
    for row in message.components:
        children = getattr(row, "children", []) or []
        for comp in children:
            comp_url = getattr(comp, "url", None)
            if isinstance(comp_url, str) and comp_url.startswith(("http://", "https://")):
                url = comp_url.strip()
                break
        if url:
            break

    company = ""
    role = ""
    location = ""
    tags: list[str] = []

    # 2. Embed title, URL fallback, and fields
    if message.embeds:
        emb = message.embeds[0]
        if not url and emb.url:
            url = str(emb.url).strip()
        if emb.title:
            title_clean = _clean_company_prefix(str(emb.title))
            if "—" in title_clean:
                c_part, r_part = title_clean.split("—", 1)
                company = c_part.strip()
                role = r_part.strip()
            elif " - " in title_clean:
                c_part, r_part = title_clean.split(" - ", 1)
                company = c_part.strip()
                role = r_part.strip()
            else:
                role = title_clean

        for fld in emb.fields:
            fname = (fld.name or "").strip().lower()
            fval = (fld.value or "").strip()
            if fname == "location":
                location = fval
            elif fname == "tags":
                tags = [t.strip() for t in fval.split("·") if t.strip()]
            elif fname == "apply" and not url:
                m = _URL_RE.search(fval)
                if m:
                    url = m.group(0)

    # 3. Last-resort URL scan on message content
    if not url and message.content:
        m = _URL_RE.search(message.content)
        if m:
            url = m.group(0)

    return {
        "url": url,
        "company": company,
        "role": role,
        "location": location,
        "tags": tags,
    }


def _record_applied(meta: dict[str, Any], message_id: int, channel_id: int) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    entry = {
        "company": meta.get("company", ""),
        "role": meta.get("role", ""),
        "location": meta.get("location", ""),
        "url": meta.get("url", ""),
        "ats": detect_ats(meta.get("url", "")) or "",
        "discord_message_id": str(message_id),
        "discord_channel_id": str(channel_id),
        "submitted_at": datetime.now(timezone.utc).isoformat(),
    }
    with open(APPLIED_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


class AutoFillClient(discord.Client):
    def __init__(self, *, profile_path: Path | None = None) -> None:
        # Default intents only -- no privileged intents (Message Content / Members) needed!
        intents = discord.Intents.default()
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.profile_path = profile_path
        self.browser = BrowserManager()
        self.allowed_users = _parse_id_allowlist("ALLOWED_DISCORD_USER_IDS")
        self.allowed_channels = _parse_id_allowlist("ALLOWED_DISCORD_CHANNEL_IDS")
        self._synced = False
        self._tesla_task: asyncio.Task[None] | None = None

        @self.tree.context_menu(name="⚡ Auto-Fill Job")
        async def autofill_context_menu(
            interaction: discord.Interaction,
            message: discord.Message,
        ) -> None:
            await self.handle_autofill_request(interaction, message)

    async def setup_hook(self) -> None:
        if not self._synced:
            try:
                await self.tree.sync()
                self._synced = True
            except Exception as exc:
                print(f"[applier] Warning: could not sync context menu command: {exc}")
        if is_tesla_watch_enabled() and (self._tesla_task is None or self._tesla_task.done()):
            self._tesla_task = asyncio.create_task(run_tesla_watcher_loop(self))

    async def on_ready(self) -> None:
        user_str = str(self.user) if self.user else "bot"
        print(f"[applier] Connected to Discord Gateway as {user_str}")
        if self.allowed_users:
            print(f"[applier] Restricted to {len(self.allowed_users)} allowed Discord user(s).")
        else:
            print(
                "[applier] Tip: set ALLOWED_DISCORD_USER_IDS in applier/.env to lock "
                "button clicks exclusively to your own Discord account."
            )
        print("[applier] Waiting for '⚡ Auto-Fill' button clicks (Ctrl+C to stop)...")

    def _is_authorized(self, interaction: discord.Interaction) -> tuple[bool, str]:
        user_id = str(interaction.user.id) if interaction.user else ""
        channel_id = str(interaction.channel_id) if interaction.channel_id else ""
        if self.allowed_users and user_id not in self.allowed_users:
            return False, "You are not authorized to trigger Auto-Fill on this machine."
        if self.allowed_channels and channel_id not in self.allowed_channels:
            return False, "Auto-Fill is not enabled in this channel."
        return True, ""

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        if interaction.type != discord.InteractionType.component:
            return
        data = interaction.data or {}
        custom_id = data.get("custom_id") if isinstance(data, dict) else ""
        if not isinstance(custom_id, str) or not custom_id.startswith("autofill:"):
            return
        if interaction.message is None:
            return
        await self.handle_autofill_request(interaction, interaction.message)

    async def handle_autofill_request(
        self,
        interaction: discord.Interaction,
        message: discord.Message,
    ) -> None:
        ok, reason = self._is_authorized(interaction)
        if not ok:
            await interaction.response.send_message(f"⛔ {reason}", ephemeral=True)
            return

        meta = extract_job_from_message(message)
        url = meta["url"]
        ats = detect_ats(url)
        if not ats:
            await interaction.response.send_message(
                "⚠️ This posting is not on a supported ATS yet (currently supported: **Greenhouse**, **Ashby**, **Lever**).",
                ephemeral=True,
            )
            return

        # Acknowledge immediately (<3s Discord requirement); buys up to 15 min for follow-up
        await interaction.response.defer(ephemeral=True, thinking=True)

        try:
            # Reload profile on every click so edits to profile.yaml take effect immediately
            profile = load_profile(self.profile_path)
        except Exception as exc:
            await interaction.followup.send(f"❌ Profile error: {exc}", ephemeral=True)
            return

        label_desc = f"{meta['company']} — {meta['role']}" if meta["company"] else ats
        print(f"[applier] Auto-filling ({ats}): {label_desc}")

        async def _on_submitted() -> None:
            _record_applied(meta, message.id, message.channel.id)
            print(f"[applier] Submission detected for {label_desc} — logged & reacting ✅")
            try:
                await message.add_reaction("✅")
            except Exception:
                pass

        try:
            report, _page = await self.browser.fill_job(
                url,
                profile,
                company=meta["company"],
                role=meta["role"],
                location=meta["location"],
                tags=meta["tags"],
                on_submitted=_on_submitted,
            )
            summary = report.discord_summary()
            if len(summary) > 1950:
                summary = summary[:1947] + "..."
            await interaction.followup.send(summary, ephemeral=True)
            print(
                f"[applier] Ready for review ({ats}): {label_desc} "
                f"[filled={report.filled_count}, resume={report.resume_uploaded}, "
                f"review={len(report.needs_review)}, captcha={report.has_captcha}]"
            )
        except Exception as exc:
            print(f"[applier] Error auto-filling {label_desc}: {exc}")
            await interaction.followup.send(
                f"❌ Auto-Fill failed while opening the form: `{exc}`",
                ephemeral=True,
            )

    async def close(self) -> None:
        if self._tesla_task is not None and not self._tesla_task.done():
            self._tesla_task.cancel()
            try:
                await self._tesla_task
            except asyncio.CancelledError:
                pass
        await self.browser.close()
        await super().close()


def run_bot(profile_path: Path | None = None) -> int:
    load_dotenv(APPLIER_DIR / ".env")
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        print(
            "[applier] DISCORD_BOT_TOKEN is not set.\n"
            f"Create {APPLIER_DIR / '.env'} (copy from .env.example) and set DISCORD_BOT_TOKEN."
        )
        return 1

    # Sanity-check profile before connecting
    try:
        profile = load_profile(profile_path)
        for w in profile.warnings():
            print(f"[applier] Warning: {w}")
    except Exception as exc:
        print(f"[applier] Profile check failed: {exc}")
        return 1

    client = AutoFillClient(profile_path=profile_path)
    try:
        client.run(token, log_handler=None)
    except KeyboardInterrupt:
        pass
    return 0
