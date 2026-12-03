#!/usr/bin/env python3
"""
daily_digest.py

Reads state/new_jobs_log.jsonl (written by check_jobs.py) and sends ONE
summary notification covering everything delivered since the previous
digest. Run this from a separate, once-a-day GitHub Actions workflow if
you'd rather get a morning rundown instead of (or in addition to) the
instant per-posting pushes from check_jobs.py.

"Since the previous digest" rather than "the last 24 hours": scheduled
runs drift and occasionally get dropped, and a fixed window then repeats
some postings and misses others. The last covered timestamp is kept in
state/digest_watermark.txt, which the workflow commits.
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from check_jobs import (
    SOURCES,
    DRY_RUN,
    _atomic_write,
    _clean_display_company,
    _post_discord,
    company_tier_for_row,
    keep_row,
    source_id,
)

LOG_FILE = Path("state/new_jobs_log.jsonl")
WATERMARK_FILE = Path("state/digest_watermark.txt")

# Map both new owner-qualified labels and legacy short labels to their filter mode.
_SOURCE_MODES = {}
for _repo, _path, _mode in SOURCES:
    _SOURCE_MODES[source_id(_repo, _path)] = _mode
    _stem = _path.rsplit(".", 1)[0]
    _short = _repo.split("/")[-1]
    _legacy = _short if _stem.upper() == "README" else f"{_short}/{_stem}"
    _SOURCE_MODES.setdefault(_legacy, _mode)


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def send_notification(title: str, message: str, color: int = 0x5865F2) -> bool:
    """True once Discord has the message (bot or webhook, or dry run)."""
    embed = {
        "title": _clip(title, 256),
        "description": _clip(message, 4096),
        "color": color,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    return _post_discord({"embeds": [embed]}) is not None


def load_watermark() -> datetime:
    try:
        return datetime.fromisoformat(WATERMARK_FILE.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return datetime.now(timezone.utc) - timedelta(hours=24)


def read_entries(since: datetime) -> list[dict]:
    if not LOG_FILE.exists():
        return []
    entries = []
    with open(LOG_FILE, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            # One bad line (a botched merge, a truncated write) must not
            # cost the whole digest.
            try:
                entry = json.loads(line)
                seen_at = datetime.fromisoformat(entry["seen_at"])
            except (ValueError, KeyError, TypeError) as e:
                print(f"Skipping unreadable log line {n}: {e}")
                continue
            if seen_at <= since:
                continue
            # Entries logged before a filter change (international, grad-
            # level, new-grad) would otherwise resurface here.
            src = entry.get("source") or ""
            mode = _SOURCE_MODES.get(src, "intern_coop" if "NEW_GRAD" in src.upper() else "all")
            row = {"cells": entry.get("cells") or [], "link": entry.get("link")}
            if not keep_row(row, mode, src):
                continue
            entry["_seen_at"] = seen_at
            entries.append(entry)
    return entries


def main() -> int:
    since = load_watermark()
    recent = read_entries(since)

    digest_color = 0x5865F2
    if not recent:
        message = "No new postings since the last rundown."
    else:
        sections = [
            ("S", "\U0001F451 S-TIER · ELITE"),
            ("A", "\U0001F48E A-TIER · GREAT"),
            ("B", "\U0001F539 B-TIER · AUTODESK LEVEL"),
            ("E", "\u26A1 ARGUABLE · HIGH PAY / NOTABLE"),
            (None, "OTHER"),
        ]
        grouped: dict[str | None, list[dict]] = {k: [] for k, _ in sections}
        best_tier = None
        for e in recent:
            row = {"cells": e.get("cells") or [], "link": e.get("link")}
            ti = company_tier_for_row(row)
            grouped[ti.tier].append(e)
            if ti.tier is not None and (best_tier is None or ti.sort_key < best_tier.sort_key):
                best_tier = ti
        if best_tier is not None:
            digest_color = best_tier.color

        parts = [f"**{len(recent)} new Autodesk+ posting(s)** since the last rundown:"]
        shown = 0
        max_total = 35
        for key, heading in sections:
            items = grouped[key]
            if not items:
                continue
            parts.append(f"\n**{heading} ({len(items)})**")
            for e in items:
                if shown >= max_total:
                    break
                cells = e.get("cells") or []
                co = _clean_display_company(cells[0] if cells else "")
                role = cells[1] if len(cells) >= 2 else "New posting"
                loc = f" · {cells[2]}" if len(cells) >= 3 and cells[2] else ""
                parts.append(f"• **{co}** — {role}{loc}")
                shown += 1
            if shown >= max_total:
                break
        if len(recent) > shown:
            parts.append(f"\n…and {len(recent) - shown} more.")
        message = "\n".join(parts)

    if not send_notification("Daily internship rundown", message, color=digest_color):
        # Watermark untouched, so the next digest covers these too.
        print("::error::Digest could not be delivered to Discord.")
        return 1

    if recent and not DRY_RUN:
        newest = max(e["_seen_at"] for e in recent)
        WATERMARK_FILE.parent.mkdir(exist_ok=True)
        _atomic_write(WATERMARK_FILE, newest.isoformat() + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
