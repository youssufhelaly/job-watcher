"""Unit tests for the local bot, the Tesla sidecar, and shared watcher filters."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

# Allow importing both `check_jobs` and `applier` from repo root
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import ats_sources  # noqa: E402
import check_jobs  # noqa: E402
from applier.bot import acquire_single_instance_lock  # noqa: E402
from applier.tesla_watcher import next_poll_delay_minutes  # noqa: E402


class TestSingleInstanceLock(unittest.TestCase):
    def test_second_lock_is_refused_until_first_is_released(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "bot.lock"
            first = acquire_single_instance_lock(lock_path)
            self.assertIsNotNone(first)
            self.assertIsNone(acquire_single_instance_lock(lock_path))
            first.close()
            again = acquire_single_instance_lock(lock_path)
            self.assertIsNotNone(again)
            again.close()


class TestTeslaBackoff(unittest.TestCase):
    def test_doubles_per_failure_and_caps(self):
        self.assertEqual(next_poll_delay_minutes(15, 0), 15)
        self.assertEqual(next_poll_delay_minutes(15, 1), 30)
        self.assertEqual(next_poll_delay_minutes(15, 2), 60)
        self.assertEqual(next_poll_delay_minutes(15, 3), 120)
        self.assertEqual(next_poll_delay_minutes(15, 10), 120)
        # An interval already above the cap is never shortened by backoff.
        self.assertEqual(next_poll_delay_minutes(180, 2), 180)


class TestApplyButton(unittest.TestCase):
    def test_cards_carry_only_the_apply_link_button(self):
        row = {"cells": ["Anthropic", "SWE Intern", "SF", ""],
               "link": "https://job-boards.greenhouse.io/anthropic/jobs/999999"}
        rows = check_jobs.build_apply_button(row)
        self.assertEqual(len(rows), 1)
        buttons = rows[0]["components"]
        self.assertEqual([b["label"] for b in buttons], ["Apply"])
        self.assertEqual(buttons[0]["style"], check_jobs.BUTTON_STYLE_LINK)
        self.assertIsNone(check_jobs.build_apply_button({"cells": ["X", "Y", "", ""], "link": ""}))


class TestWatcherCanonicalizationAndRoleFilter(unittest.TestCase):
    def test_custom_domain_icims_urls_deduplicate(self):
        self.assertEqual(
            check_jobs.normalize_url("https://careers.viasat.com/jobs/10907?lang=en-us"),
            check_jobs.normalize_url("https://careers-viasat.icims.com/jobs/10907/job"),
        )
        self.assertEqual(
            check_jobs.normalize_url("https://careers.viasat.com/jobs/10907?lang=en-us"),
            "viasat.icims.com/jobs/10907",
        )
        self.assertEqual(
            check_jobs.normalize_url("https://careers.keysight.com/jobs/58523"),
            check_jobs.normalize_url("https://careers-keysight.icims.com/jobs/58523/job"),
        )
        self.assertEqual(
            check_jobs.normalize_url("https://careers.ice.com/jobs/12830?iis=LinkedIn&lang=en-us&mode=apply"),
            "ice.icims.com/jobs/12830",
        )
        self.assertEqual(
            check_jobs.normalize_url("https://careers.kpmg.ca/jobs/33301?icims=1"),
            "kpmg.icims.com/jobs/33301",
        )
        self.assertEqual(
            check_jobs.normalize_url("https://careers.na.panasonic.com/jobs/51629?icims=1"),
            "panasonic.icims.com/jobs/51629",
        )
        # Greenhouse custom domains and non-iCIMS slugs must remain intact
        self.assertEqual(
            check_jobs.normalize_url("https://careers.duolingo.com/jobs/8805925002?gh_jid=8805925002"),
            "greenhouse.io/jobs/8805925002",
        )
        self.assertEqual(
            check_jobs.normalize_url("https://careers.appian.com/jobs/8041237-software-engineering-intern"),
            "careers.appian.com/jobs/8041237-software-engineering-intern",
        )

    def test_ats_tech_intern_role_filter_drops_non_swe_industrial_roles(self):
        should_drop = [
            # Mechanical / industrial / hardware / electrical / silicon
            "Internship - Mechanical Engineer",
            "Internship - Process Engineer",
            "Internship - Factory Quality Engineer",
            "Internship - Thermal design",
            "Internship-Field Service Engineer",
            "Internship - G2M & Mechanical Competency Engineer",
            "Internship - Optical Alignment & Metrology Competency Engineer",
            "Quality Engineering Co-op 2027",
            "Intern: Quality Engineering (Summer 2027)",
            "Manufacturing Engineering Intern",
            "Mechanical Design Engineering Intern",
            "Mechanical Lab Engineering Intern (May/June - December 2027)",
            "Intern, Supplier Industrialization Engineer, Summer 2027",
            "OEM Solutions Sales Engineering Undergraduate Intern",
            "Design Assurance Engineer Intern",
            "Universal Creative, Placemaking Design Internship – Summer 2027",
            "Hardware Engineer II (Co-op) - United States",
            "PCB Design Co-Op (Jan-June)",
            "Electrical Engineer Intern",
            "Internship: Electrical Assembler (4 to 8-Month) - Milton, ON",
            "Silicon Technology Research and Development Hardware Engineering Intern 2027",
            "Research Intern 2027 - Superconducting Circuit Design for Quantum Computing",
            "SI/PI Intern",
            "Audio Electronic Design Engineer Intern",
            "Compute Electrical Engineer Co-op",
            # UX / Design / PM / TPM / Support / Business / IT Admin
            "Product Design INTERN",
            "UX Research INTERN",
            "Product Management Intern - AI Experiences Team",
            "Internship, Software Firmware Technical Program Manager (Winter/Spring 2027)",
            "Business Analyst Intern, BS - Summer 2027",
            "Marketing Data Analytics and Automation - Marketing Intern 2027",
            "Product Support Engineer Intern - Service Engineering",
            "Intern, IT Salesforce Engineering, Summer 2027",
            "Robotics - System Admin Engineer Intern 2027",
            "Test Engineering Intern",
            "Internship – Production Data Analyst",
            "Data Collection Engineer Intern",
            "AI Program Intern",
            "AI Analyst / AI Automation Specialist Intern",
            "2027 - AI and People Transformation Intern, NYC",
            "AI Governance & Policy Intern",
            "Summer Intern - AI for Drug Discovery",
            "Data Analyst Intern - LIVE",
        ]
        for title in should_drop:
            with self.subTest(drop=title):
                self.assertFalse(ats_sources.is_tech_intern_role(title))

        should_keep = [
            "Software Engineer Intern",
            "Software Engineer Intern, AI Enablement (USA)",
            "Software Engineering Intern - UI/UX",
            "Backend Software Engineer Intern - Digital Content Center",
            "ML Ops & Automation Intern",
            "Embedded SW Engineering Intern",
            "Research Scientist Intern - AI Alignment",
            "Systems Research Engineer Intern - GPU Programming",
            "Security Research Intern",
            "Data Pipeline Engineer Intern",
            "AI Performance Engineer Intern",
            "Internship-Firmware Engineer",
            "Internship/Co-op: Data Engineer",
            "Software Quality Assurance Engineer",
            "Software Engineering - Mechanical Engineering internship: automated simulation reporting",
            "Data Science - Supply Chain Management internship",
            "AI for Embedded System Intern",
            "GPU Compiler Engineering Intern",
            "Software Engineer Intern - Sales Platform",
            "Agentic AI Engineer Intern - Summer 2027",
            "Machine Learning Engineer - Internship",
            "Internship, RL Engineer, Tesla SI (Fall 2026/Winter 2027)",
            "Large Model Algorithm Researcher Intern",
            "2027 Summer Intern - AI Acceleration Engineering",
            "Platform Infrastructure Intern",
            "AI and GPU Research Undergraduate Intern",
            "Information Security Engineering Intern, Detection and Response",
            "Cybersecurity Software Engineer Intern",
            "Research Intern 2027 – GPU Acceleration for Quantum Computing Applications",
            "Scalable Firmware Update Systems Intern",
            "Firmware/Software Engineer Intern",
            "Reinforcement Learning Engineer Intern",
            "Perception Engineer Intern",
        ]
        for title in should_keep:
            with self.subTest(keep=title):
                self.assertTrue(ats_sources.is_tech_intern_role(title))

    def test_check_jobs_keep_row_enforces_software_only(self):
        non_sw_row = {
            "cells": ["Tesla", "Audio Electronic Design Engineer Intern", "Palo Alto, CA", "0d"],
            "link": "https://www.tesla.com/careers/search/job/audio-291000",
        }
        self.assertFalse(check_jobs.keep_row(non_sw_row, "all", "SimplifyJobs"))

        sw_row = {
            "cells": ["Tesla", "Software Engineer Intern, Autopilot (Summer 2027)", "Palo Alto, CA", "0d"],
            "link": "https://www.tesla.com/careers/search/job/swe-291001",
        }
        self.assertTrue(check_jobs.keep_row(sw_row, "all", "SimplifyJobs"))


class TestTeslaSidecarWatcher(unittest.TestCase):
    def test_seed_then_notify_with_cross_source_dedup(self):
        from applier.tesla_watcher import poll_tesla_once

        base_payload = {
            "lookup": {
                "locations": {
                    "401022": "Palo Alto, California",
                    "600200": "Grünheide (mark), Brandenburg",
                },
                "departments": {"10": "Vehicle Software"},
                "sites": {"US": "United States", "DE": "Germany"},
            },
            "geo": [
                {"id": "5", "sites": [{"id": "US", "states": [{"id": "CA", "cities": {"Palo Alto": ["401022"]}}]}]},
                {"id": "3", "sites": [{"id": "DE", "cities": {"Grünheide": ["600200"]}}]},
            ],
            "listings": [
                {
                    "id": "292511",
                    "t": "Internship, Software Engineer, Vehicle Software (Summer 2027)",
                    "dp": "10",
                    "l": "401022",
                    "y": 3,
                },
                {
                    "id": "281033",
                    "t": "Software Engineering Internship (m/w/d)",
                    "dp": "10",
                    "l": "600200",
                    "y": 3,
                },
            ],
        }

        sent_messages: list[dict] = []

        class FakeMsg:
            def __init__(self):
                self.reactions: list[str] = []

            async def add_reaction(self, emoji: str) -> None:
                self.reactions.append(emoji)

        class FakeChannel:
            def __init__(self, history_msgs=None):
                self._history = history_msgs or []

            async def history(self, limit: int = 30):
                for m in self._history[:limit]:
                    yield m

            async def send(self, content=None, embed=None, view=None):
                m = FakeMsg()
                sent_messages.append({"content": content, "embed": embed, "view": view, "msg": m})
                return m

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                seen_file = Path(tmp) / "tesla_seen.json"
                ledger_file = Path(tmp) / "notified.json"
                # Repo ledger already has job 300001 (e.g. SimplifyJobs beat us to it)
                ledger_file.write_text(json.dumps({"tesla.com/careers/search/job/300001": "2026-12-09"}), encoding="utf-8")

                # Channel history already has job 300002 (e.g. Vansh posted while Mac slept)
                hist_msg = SimpleNamespace(
                    embeds=[SimpleNamespace(url="https://www.tesla.com/careers/search/job/swe-300002?ref=Vansh")],
                    components=[],
                )
                channel = FakeChannel(history_msgs=[hist_msg])

                # 1. First run: seeds silently (DE job filtered out, only US job seeded)
                async def fetch_initial():
                    return base_payload

                s1 = await poll_tesla_once(
                    channel=channel,
                    seen_file=seen_file,
                    repo_ledger_file=ledger_file,
                    fetch_fn=fetch_initial,
                )
                self.assertEqual(s1, {"total": 1, "new": 0, "sent": 0, "seeded": 1})
                self.assertEqual(len(sent_messages), 0)

                # 2. Second run: 3 new US roles appear (300001 in repo ledger, 300002 in channel history,
                #    300003 genuinely brand new, plus a PhD-only role that must be filtered out)
                second_payload = json.loads(json.dumps(base_payload))
                second_payload["listings"].extend([
                    {"id": "300001", "t": "Software Engineer Intern (Summer 2027)", "dp": "10", "l": "401022", "y": 3},
                    {"id": "300002", "t": "Firmware Engineer Intern (Summer 2027)", "dp": "10", "l": "401022", "y": 3},
                    {"id": "300003", "t": "Internship, Autopilot AI Software Engineer (Summer 2027)", "dp": "10", "l": "401022", "y": 3},
                    {"id": "300004", "t": "PhD Research Intern, Vision (Summer 2027)", "dp": "10", "l": "401022", "y": 3},
                ])

                async def fetch_second():
                    return second_payload

                s2 = await poll_tesla_once(
                    channel=channel,
                    seen_file=seen_file,
                    repo_ledger_file=ledger_file,
                    fetch_fn=fetch_second,
                )
                self.assertEqual(s2, {"total": 4, "new": 1, "sent": 1, "seeded": 0})
                self.assertEqual(len(sent_messages), 1)
                self.assertIn("Tesla", sent_messages[0]["content"])
                self.assertIn("Autopilot AI Software Engineer", sent_messages[0]["content"])
                self.assertEqual(len(sent_messages[0]["msg"].reactions), 3)

                # 3. Third run with same payload: zero duplicates!
                s3 = await poll_tesla_once(
                    channel=channel,
                    seen_file=seen_file,
                    repo_ledger_file=ledger_file,
                    fetch_fn=fetch_second,
                )
                self.assertEqual(s3, {"total": 4, "new": 0, "sent": 0, "seeded": 0})
                self.assertEqual(len(sent_messages), 1)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
