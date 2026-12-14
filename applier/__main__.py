"""CLI entry point for the local job-watcher bot.

Usage:
  python -m applier check                    Verify token, Playwright & Chrome
  python -m applier bot                      Start the local bot (hosts the Tesla poller)
  python -m applier tesla [--seed-only]      Run one Tesla poll now
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from .bot import run_bot
from .tesla_watcher import APPLIER_DIR, get_poll_interval_minutes, is_tesla_watch_enabled, poll_tesla_once


def _cmd_check() -> int:
    load_dotenv(APPLIER_DIR / ".env")
    print("=== job-watcher Local Bot Readiness Check ===\n")
    ok = True

    if os.environ.get("DISCORD_BOT_TOKEN", "").strip():
        print("[OK]   DISCORD_BOT_TOKEN is configured in applier/.env")
    else:
        print(f"[FAIL] DISCORD_BOT_TOKEN not set in {APPLIER_DIR / '.env'}")
        ok = False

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

    if Path("/Applications/Google Chrome.app").exists():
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
        description="Local job-watcher bot: polls Tesla from your Mac's network and posts to Discord.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("check", help="Verify token, Playwright, and browser readiness")
    sub.add_parser("bot", help="Start the local Discord bot (one copy at a time)")

    p_tesla = sub.add_parser("tesla", help="Run a one-shot local Tesla careers poll (headless Chrome)")
    p_tesla.add_argument("--seed-only", action="store_true", help="Seed current Tesla roles silently without posting")
    p_tesla.add_argument("--dry-run", action="store_true", help="Print new roles without writing state or posting")

    args = parser.parse_args(argv)
    if args.command == "check":
        return _cmd_check()
    if args.command == "bot":
        return run_bot()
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
