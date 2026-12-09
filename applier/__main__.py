"""CLI entry point for the job-watcher Auto-Fill assistant.

Usage:
  python -m applier check                    Verify profile, Resume.pdf, token & Chrome
  python -m applier bot                      Start the local Discord button listener
  python -m applier fill <url> [options]     Auto-fill a single Greenhouse/Ashby/Lever URL
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from .ats_detect import detect_ats, normalize_apply_url
from .bot import run_bot
from .browser_manager import BrowserManager
from .profile import APPLIER_DIR, load_profile, resolve_profile_path
from .tesla_watcher import get_poll_interval_minutes, is_tesla_watch_enabled, poll_tesla_once


def _cmd_check(profile_arg: str | None) -> int:
    load_dotenv(APPLIER_DIR / ".env")
    print("=== job-watcher Auto-Fill Readiness Check ===\n")
    ok = True

    p_path = resolve_profile_path(profile_arg)
    try:
        profile = load_profile(p_path)
        print(f"[OK]   Profile loaded: {p_path}")
        if profile.resume_path and profile.resume_path.is_file():
            print(f"[OK]   Resume PDF: {profile.resume_path}")
        else:
            print(f"[WARN] Resume PDF missing: {profile.resume_raw or '(unset)'}")
        for w in profile.warnings():
            print(f"[WARN] {w}")
    except Exception as exc:
        print(f"[FAIL] Profile: {exc}")
        ok = False

    token_set = bool(os.environ.get("DISCORD_BOT_TOKEN", "").strip())
    if token_set:
        print("[OK]   DISCORD_BOT_TOKEN is configured in applier/.env")
    else:
        print(f"[WARN] DISCORD_BOT_TOKEN not set yet in {APPLIER_DIR / '.env'} (needed for `bot`, optional for `fill`)")

    users_set = bool(os.environ.get("ALLOWED_DISCORD_USER_IDS", "").strip())
    if users_set:
        print("[OK]   ALLOWED_DISCORD_USER_IDS allowlist is set")
    else:
        print("[INFO] ALLOWED_DISCORD_USER_IDS not set (recommended to lock clicks to your Discord ID)")

    try:
        import playwright  # noqa: F401
        print("[OK]   Playwright installed")
    except ImportError:
        print("[FAIL] Playwright not installed (run pip install -r applier/requirements.txt)")
        ok = False

    try:
        import discord  # noqa: F401
        print("[OK]   discord.py installed")
    except ImportError:
        print("[FAIL] discord.py not installed")
        ok = False

    chrome_app = Path("/Applications/Google Chrome.app")
    if chrome_app.exists():
        print("[OK]   Google Chrome detected (/Applications/Google Chrome.app)")
    else:
        print("[INFO] Google Chrome not in /Applications; will fall back to Playwright Chromium")

    if is_tesla_watch_enabled():
        ch_id = os.environ.get("DISCORD_CHANNEL_ID", "").strip()
        ch_desc = f"channel {ch_id}" if ch_id else "auto-detect #jobs"
        print(f"[OK]   Local Tesla sidecar enabled (every {get_poll_interval_minutes()}m -> {ch_desc})")
    else:
        print("[INFO] Local Tesla sidecar disabled (TESLA_WATCH_ENABLED=0)")

    print("\nReady!" if ok else "\nFix [FAIL] items above before running.")
    return 0 if ok else 1


async def _cmd_fill_async(args: argparse.Namespace) -> int:
    load_dotenv(APPLIER_DIR / ".env")
    ats = detect_ats(args.url)
    if not ats:
        print(
            "Error: URL is not a supported Greenhouse, Ashby, or Lever single-job posting.\n"
            f"Received: {args.url}"
        )
        return 1

    profile = load_profile(args.profile)
    norm_url, ats = normalize_apply_url(args.url)
    print(f"[applier] Opening {ats.title()} form in Chrome: {norm_url}")

    mgr = BrowserManager()
    try:
        report, page = await mgr.fill_job(
            norm_url,
            profile,
            company=args.company or "",
            role=args.role or "",
            location=args.location or "",
        )
        print("\n" + report.discord_summary() + "\n")
        if args.no_wait:
            return 0 if not report.error else 1

        print("Chrome is open for you to review & click Submit.")
        print("Close the tab or press Ctrl+C here when done...")
        while page is not None and not page.is_closed():
            await asyncio.sleep(1.0)
        return 0 if not report.error else 1
    except KeyboardInterrupt:
        return 0
    finally:
        await mgr.close()


def main(argv: list[str] | None = None) -> int:
    # Flush logs line-by-line even when stdout/stderr is redirected to bot.log.
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(line_buffering=True)
            except Exception:
                pass

    parser = argparse.ArgumentParser(
        prog="python -m applier",
        description="Local Auto-Fill assistant for job-watcher Discord cards (Greenhouse, Ashby, Lever).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="Verify profile, Resume.pdf, token, and browser readiness")
    p_check.add_argument("--profile", default=None, help="Path to profile.yaml")

    p_bot = sub.add_parser("bot", help="Start the local Discord Gateway listener for '⚡ Auto-Fill' clicks")
    p_bot.add_argument("--profile", default=None, help="Path to profile.yaml")

    p_fill = sub.add_parser("fill", help="Open Chrome and auto-fill a single Greenhouse/Ashby/Lever URL")
    p_fill.add_argument("url", help="Application URL (Greenhouse, Ashby, or Lever)")
    p_fill.add_argument("--company", default="", help="Company name (used for prior-employment checks)")
    p_fill.add_argument("--role", default="", help="Role title")
    p_fill.add_argument("--location", default="", help="Job location (used for US vs Canada work-auth)")
    p_fill.add_argument("--profile", default=None, help="Path to profile.yaml")
    p_fill.add_argument("--no-wait", action="store_true", help="Exit immediately after filling (for automated tests)")

    p_tesla = sub.add_parser("tesla", help="Run a one-shot local Tesla careers poll (headless Chrome)")
    p_tesla.add_argument("--seed-only", action="store_true", help="Seed current Tesla roles silently without posting")
    p_tesla.add_argument("--dry-run", action="store_true", help="Print new roles without writing state or posting")

    args = parser.parse_args(argv)
    if args.command == "check":
        return _cmd_check(args.profile)
    if args.command == "bot":
        return run_bot(Path(args.profile) if args.profile else None)
    if args.command == "fill":
        return asyncio.run(_cmd_fill_async(args))
    if args.command == "tesla":
        load_dotenv(APPLIER_DIR / ".env")
        stats = asyncio.run(poll_tesla_once(seed_only=args.seed_only, dry_run=args.dry_run))
        print(
            f"[tesla-watcher] Done: total={stats['total']}, new={stats['new']}, "
            f"seeded={stats['seeded']}, sent={stats['sent']}"
        )
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
