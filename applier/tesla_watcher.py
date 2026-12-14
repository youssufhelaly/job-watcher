"""Local Mac sidecar poller for Tesla internships.

Why this exists:
  Tesla's Akamai Bot Manager blocks cloud datacenter IPs (Microsoft Azure /
  GitHub Actions and Cloudflare Workers return HTTP 403), whereas a normal
  non-datacenter Mac connection receives the entire live Tesla job catalogue
  from https://www.tesla.com/cua-api/apps/careers/state in ~3 seconds.

How it works:
  - Runs as a lightweight background task inside `applier bot` (default every
    15 minutes) or on demand via `python -m applier tesla`.
  - Uses an ephemeral headless Chrome context (never touches `browser_profile/`
    or pops a visible window) with dynamic Chrome User-Agent matching so it
    keeps working across Chrome auto-updates.
  - Reuses `ats_sources.parse_tesla_state` and `check_jobs` filtering, card
    building, and URL canonicalization so Tesla cards match GitHub Actions
    exactly and deduplicate against SimplifyJobs / Vansh.
  - First run seeds `applier/state/tesla_seen.json` silently so startup never
    floods Discord.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import discord
from playwright.async_api import async_playwright

APPLIER_DIR = Path(__file__).resolve().parent
REPO_ROOT = APPLIER_DIR.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import ats_sources  # noqa: E402
import check_jobs  # noqa: E402

TESLA_CAREERS_URL = "https://www.tesla.com/careers/search/"
TESLA_STATE_PATH = "/cua-api/apps/careers/state"
TESLA_LABEL = "Direct ATS · Tesla (Mac)"
TESLA_SEEN_FILE = APPLIER_DIR / "state" / "tesla_seen.json"
REPO_LEDGER_FILE = REPO_ROOT / "state" / "notified.json"

DEFAULT_POLL_INTERVAL_MINUTES = 15
# Retrying a blocked client on a fixed timer tends to keep it blocked, so
# each consecutive failure doubles the wait, up to this cap.
MAX_BACKOFF_MINUTES = 120


def get_poll_interval_minutes() -> int:
    raw = os.environ.get("TESLA_POLL_INTERVAL_MINUTES", str(DEFAULT_POLL_INTERVAL_MINUTES)).strip()
    try:
        val = int(raw)
    except ValueError:
        val = DEFAULT_POLL_INTERVAL_MINUTES
    return max(5, min(180, val))


def next_poll_delay_minutes(interval_min: int, consecutive_failures: int) -> int:
    """The normal interval after a success; doubling per failure after that, capped."""
    if consecutive_failures <= 0:
        return interval_min
    return min(interval_min * 2 ** consecutive_failures, max(interval_min, MAX_BACKOFF_MINUTES))


def is_tesla_watch_enabled() -> bool:
    return os.environ.get("TESLA_WATCH_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def load_seen_keys(path: Path = TESLA_SEEN_FILE) -> dict[str, str] | None:
    """Return seen-key map, or None when the state file does not exist yet (first-run seed)."""
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    except (OSError, ValueError):
        pass
    return None


def load_repo_ledger_keys(path: Path = REPO_LEDGER_FILE) -> set[str]:
    """Read-only lookup of canonical keys already posted by GitHub Actions."""
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k) for k in data.keys()}
    except (OSError, ValueError):
        pass
    return set()


async def fetch_tesla_state_playwright(timeout_ms: int = 30_000) -> dict[str, Any]:
    """Fetch Tesla's careers state JSON via an ephemeral headless Chrome session."""
    preferred_channel = os.environ.get("BROWSER_CHANNEL", "chrome").strip() or "chrome"
    launch_args = ["--disable-blink-features=AutomationControlled"]

    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(
                headless=True,
                channel=preferred_channel,
                ignore_default_args=["--enable-automation"],
                args=launch_args,
            )
        except Exception:
            browser = await p.chromium.launch(
                headless=True,
                ignore_default_args=["--enable-automation"],
                args=launch_args,
            )
        try:
            # Dynamically derive the exact Chrome version from the installed
            # browser so User-Agent matches Sec-Ch-Ua across auto-updates.
            probe_ctx = await browser.new_context(no_viewport=True)
            probe_page = await probe_ctx.new_page()
            raw_ua = await probe_page.evaluate("() => navigator.userAgent")
            await probe_ctx.close()
            clean_ua = str(raw_ua).replace("HeadlessChrome/", "Chrome/")

            # Deliberately omit `locale` so Chromium sends its natural
            # Accept-Language ("en-US,en;q=0.9") rather than bare "en-US".
            ctx = await browser.new_context(user_agent=clean_ua, no_viewport=True)
            page = await ctx.new_page()
            resp = await page.goto(
                TESLA_CAREERS_URL,
                wait_until="domcontentloaded",
                timeout=timeout_ms,
            )
            status = resp.status if resp is not None else 0
            if status != 200:
                raise RuntimeError(f"Tesla landing returned HTTP {status}")

            result = await page.evaluate(
                """async (statePath) => {
                    const r = await fetch(statePath, {
                        headers: { Accept: "application/json, text/plain, */*" },
                    });
                    const ct = r.headers.get("content-type") || "";
                    const text = await r.text();
                    return { status: r.status, ct, text };
                }""",
                TESLA_STATE_PATH,
            )
            await ctx.close()
        finally:
            await browser.close()

    if not isinstance(result, dict) or result.get("status") != 200:
        st = result.get("status") if isinstance(result, dict) else "unknown"
        raise RuntimeError(f"Tesla state API returned HTTP {st}")
    try:
        data = json.loads(result.get("text") or "")
    except ValueError as exc:
        raise RuntimeError("Tesla state API returned non-JSON payload") from exc
    if not isinstance(data, dict) or not isinstance(data.get("listings"), list):
        raise RuntimeError("Unexpected Tesla state API payload")
    return data


def filter_tesla_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse Tesla state JSON and apply check_jobs' exact undergrad/region/tier filters."""
    raw_rows = ats_sources.parse_tesla_state("Tesla", data)
    kept: list[dict[str, Any]] = []
    for raw in raw_rows:
        row = {
            "cells": raw["cells"],
            "link": raw["link"],
            "key": check_jobs._row_identity(raw["cells"], raw["link"]),
        }
        row["sig"] = check_jobs.role_signature(row)
        if check_jobs.keep_row(row, "all", TESLA_LABEL):
            kept.append(row)
    return kept


def _extract_tesla_keys_from_message(message: discord.Message) -> set[str]:
    """Extract normalized Tesla canonical keys from a previously posted Discord card."""
    urls: list[str] = []
    for emb in message.embeds:
        if emb.url:
            urls.append(str(emb.url))
    for row in message.components:
        for child in getattr(row, "children", []) or []:
            u = getattr(child, "url", None)
            if isinstance(u, str):
                urls.append(u)
    keys: set[str] = set()
    for u in urls:
        if "tesla.com" in u.lower():
            keys.add(check_jobs.normalize_url(u))
    return keys


async def _recent_channel_tesla_keys(channel: discord.abc.Messageable, limit: int = 30) -> set[str]:
    """Best-effort scan of recent channel messages to avoid double-posting Simplify/Vansh hits."""
    keys: set[str] = set()
    history = getattr(channel, "history", None)
    if history is None:
        return keys
    try:
        async for msg in history(limit=limit):
            keys.update(_extract_tesla_keys_from_message(msg))
    except Exception:
        pass
    return keys


async def resolve_target_channel(client: discord.Client) -> discord.abc.Messageable | None:
    """Resolve DISCORD_CHANNEL_ID from env, or fall back to the bot's #jobs text channel."""
    raw_id = os.environ.get("DISCORD_CHANNEL_ID", "").strip()
    if raw_id.isdigit():
        cid = int(raw_id)
        ch = client.get_channel(cid)
        if ch is not None:
            return ch  # type: ignore[return-value]
        try:
            fetched = await client.fetch_channel(cid)
            return fetched  # type: ignore[return-value]
        except Exception as exc:
            print(f"[tesla-watcher] Could not access DISCORD_CHANNEL_ID={cid}: {exc}")
            return None

    # Fallback: look for a text channel named "jobs" the bot can see.
    for guild in client.guilds:
        for ch in guild.text_channels:
            if ch.name.strip().lower() == "jobs":
                return ch
    return None


async def _send_tesla_card(channel: discord.abc.Messageable, row: dict[str, Any]) -> bool:
    """Send a single Tesla job card matching check_jobs.py's exact Discord format."""
    item = {"repo": ats_sources.ATS_REPO_ID, "row": row, "label": TESLA_LABEL}
    embed_dict = check_jobs.build_job_embed(
        ats_sources.ATS_REPO_ID,
        row,
        label=TESLA_LABEL,
        apply_field=False,
    )
    embed = discord.Embed.from_dict(embed_dict)
    content = check_jobs.push_line(item)

    view: discord.ui.View | None = None
    link = check_jobs.safe_link(row)
    if link:
        view = discord.ui.View(timeout=None)
        view.add_item(discord.ui.Button(style=discord.ButtonStyle.link, label="Apply", url=link))

    try:
        msg = await channel.send(content=content, embed=embed, view=view)
    except Exception as exc:
        print(f"[tesla-watcher] Failed to send card for {row['cells'][1]}: {exc}")
        return False

    for emoji in check_jobs.TRIAGE_EMOJI:
        try:
            await msg.add_reaction(emoji)
            await asyncio.sleep(0.3)
        except Exception:
            pass
    return True


async def poll_tesla_once(
    *,
    channel: discord.abc.Messageable | None = None,
    seen_file: Path = TESLA_SEEN_FILE,
    repo_ledger_file: Path = REPO_LEDGER_FILE,
    seed_only: bool = False,
    dry_run: bool = False,
    fetch_fn: Any = fetch_tesla_state_playwright,
) -> dict[str, int]:
    """Run one Tesla poll cycle: fetch, filter, diff, optionally post to Discord, and save state."""
    data = await fetch_fn()
    rows = filter_tesla_rows(data)
    now_iso = datetime.now(timezone.utc).isoformat()

    seen = load_seen_keys(seen_file)
    repo_keys = load_repo_ledger_keys(repo_ledger_file)

    # First run (or explicit --seed-only): seed silently without flooding Discord.
    if seen is None or seed_only:
        merged = dict(seen or {})
        for row in rows:
            key = check_jobs.ledger_key(ats_sources.ATS_REPO_ID, row)
            merged.setdefault(key, now_iso)
        if not dry_run:
            _atomic_write_json(seen_file, merged)
        print(f"[tesla-watcher] Seeded {len(rows)} existing Tesla NA tech internship(s) silently.")
        return {"total": len(rows), "new": 0, "sent": 0, "seeded": len(rows)}

    recent_keys = await _recent_channel_tesla_keys(channel) if channel is not None else set()
    known = set(seen.keys()) | repo_keys | recent_keys

    new_rows: list[tuple[str, dict[str, Any]]] = []
    for row in rows:
        key = check_jobs.ledger_key(ats_sources.ATS_REPO_ID, row)
        if key not in known:
            new_rows.append((key, row))
            known.add(key)

    if not new_rows:
        return {"total": len(rows), "new": 0, "sent": 0, "seeded": 0}

    sent = 0
    for i, (key, row) in enumerate(new_rows):
        title = row["cells"][1]
        loc = row["cells"][2]
        if dry_run or channel is None:
            print(f"[tesla-watcher] NEW (dry-run): Tesla — {title} ({loc}) | {row['link']}")
            continue
        ok = await _send_tesla_card(channel, row)
        if ok:
            sent += 1
            seen[key] = now_iso
            _atomic_write_json(seen_file, seen)
            print(f"[tesla-watcher] Posted to Discord: Tesla — {title} ({loc})")
        if i + 1 < len(new_rows):
            await asyncio.sleep(1.2)

    return {"total": len(rows), "new": len(new_rows), "sent": sent, "seeded": 0}


async def run_tesla_watcher_loop(client: discord.Client) -> None:
    """Background asyncio task run inside JobsBotClient."""
    await client.wait_until_ready()
    interval_min = get_poll_interval_minutes()
    channel = await resolve_target_channel(client)
    if channel is None:
        print(
            "[tesla-watcher] Disabled: could not find Discord channel. "
            "Set DISCORD_CHANNEL_ID in applier/.env to enable local Tesla alerts."
        )
        return

    ch_name = getattr(channel, "name", str(getattr(channel, "id", "channel")))
    print(f"[tesla-watcher] Active — polling Tesla every {interval_min} min -> #{ch_name}")

    failures = 0
    while not client.is_closed():
        try:
            stats = await poll_tesla_once(channel=channel)
            if failures:
                print(f"[tesla-watcher] Recovered after {failures} failed poll(s).")
            failures = 0
            if stats["seeded"]:
                pass  # Already logged inside poll_tesla_once
            elif stats["sent"]:
                print(
                    f"[tesla-watcher] Cycle complete: {stats['total']} live NA tech interns, "
                    f"{stats['sent']} new posted."
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failures += 1
            delay = next_poll_delay_minutes(interval_min, failures)
            print(f"[tesla-watcher] Poll error #{failures} in a row (will retry in {delay}m): {exc}")
        await asyncio.sleep(next_poll_delay_minutes(interval_min, failures) * 60)
