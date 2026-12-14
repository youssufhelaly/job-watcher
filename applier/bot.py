"""Local Discord bot that hosts the Tesla sidecar poller.

Connects outbound over the Discord Gateway using the same DISCORD_BOT_TOKEN
already used by check_jobs.py (no public endpoint, no server, no privileged
intents needed).
"""

from __future__ import annotations

import asyncio
import fcntl
import os
from pathlib import Path
from typing import IO

import discord
from discord import app_commands
from dotenv import load_dotenv

from .tesla_watcher import APPLIER_DIR, is_tesla_watch_enabled, run_tesla_watcher_loop

STATE_DIR = APPLIER_DIR / "state"
LOCK_FILE = STATE_DIR / "bot.lock"
PID_FILE = STATE_DIR / "bot.pid"


def acquire_single_instance_lock(lock_path: Path = LOCK_FILE) -> IO[str] | None:
    """Take an exclusive lock for the life of the process, or return None if held.

    Every running copy receives the same Discord events and runs its own
    Tesla poller, so a second copy only produces duplicate posts. The OS
    releases the lock when the process exits, even on a crash or kill -9,
    so a stale lock file never blocks a restart.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    handle.seek(0)
    handle.truncate()
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return handle


class JobsBotClient(discord.Client):
    def __init__(self) -> None:
        super().__init__(intents=discord.Intents.default())
        # Kept empty on purpose: syncing it unregisters application commands
        # earlier versions added (the "⚡ Auto-Fill Job" context menu).
        self.tree = app_commands.CommandTree(self)
        self._tesla_task: asyncio.Task[None] | None = None

    async def setup_hook(self) -> None:
        try:
            await self.tree.sync()
        except Exception as exc:
            print(f"[applier] Warning: could not sync application commands: {exc}")
        if is_tesla_watch_enabled() and (self._tesla_task is None or self._tesla_task.done()):
            self._tesla_task = asyncio.create_task(run_tesla_watcher_loop(self))

    async def on_ready(self) -> None:
        print(f"[applier] Connected to Discord Gateway as {self.user or 'bot'}")
        if not is_tesla_watch_enabled():
            print("[applier] TESLA_WATCH_ENABLED=0, so this bot has nothing to do.")

    async def close(self) -> None:
        if self._tesla_task is not None and not self._tesla_task.done():
            self._tesla_task.cancel()
            try:
                await self._tesla_task
            except asyncio.CancelledError:
                pass
        await super().close()


def run_bot() -> int:
    load_dotenv(APPLIER_DIR / ".env")
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        print(
            "[applier] DISCORD_BOT_TOKEN is not set.\n"
            f"Create {APPLIER_DIR / '.env'} (copy from .env.example) and set DISCORD_BOT_TOKEN."
        )
        return 1

    lock = acquire_single_instance_lock()
    if lock is None:
        held_by = LOCK_FILE.read_text(encoding="utf-8").strip() if LOCK_FILE.exists() else "?"
        print(f"[applier] Another bot is already running (PID {held_by}). Exiting.")
        return 1
    PID_FILE.write_text(f"{os.getpid()}\n", encoding="utf-8")

    client = JobsBotClient()
    try:
        client.run(token, log_handler=None)
    except KeyboardInterrupt:
        pass
    finally:
        lock.close()
    return 0
