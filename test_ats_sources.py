#!/usr/bin/env python3
"""Unit tests for ats_sources.py adapters, watchlist integrity, and URL canonicalization."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import ats_sources
import check_jobs
import company_tiers

NOW = datetime(2026, 12, 9, 18, 0, 0, tzinfo=timezone.utc)


def _mock_response(
    *,
    status_code: int = 200,
    text: str = "",
    json_data: object | None = None,
    headers: dict[str, str] | None = None,
) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    if json_data is not None:
        resp.json.return_value = json_data
        resp.text = text or json.dumps(json_data)
    else:
        resp.text = text
    resp.raise_for_status.return_value = None
    return resp


class WatchlistIntegrityTests(unittest.TestCase):
    def test_all_watchlist_entries_load_with_unique_source_ids_and_valid_tiers(self) -> None:
        raw = json.loads(Path(ats_sources.WATCHLIST_FILE).read_text(encoding="utf-8"))
        entries = raw["companies"]
        loaded = ats_sources.load_watchlist()
        self.assertEqual(len(loaded), len(entries))

        sids = [ats_sources.ats_source_id(e) for e in loaded]
        self.assertEqual(len(sids), len(set(sids)), "Duplicate ats_source_id found")

        for entry in loaded:
            self.assertTrue(
                company_tiers.company_meets_bar(entry["company"], "", "B"),
                f"{entry['company']} fails MIN_COMPANY_TIER=B",
            )

    def test_load_watchlist_rejects_invalid_hosts_and_paths(self) -> None:
        bad = [
            {"ats": "jibe", "company": "BadHost", "host": "not a host"},
            {"ats": "radancy", "company": "BadPath", "host": "jobs.intuit.com", "path": "no-leading-slash"},
            {"ats": "avature", "company": "BadChars", "host": "synopsys.avature.net", "path": "/careers?bad=1"},
            {"ats": "unknown_ats", "company": "Foo", "slug": "foo"},
            {"ats": "jibe", "company": "GoodJibe", "host": "careers.amd.com"},
        ]
        with patch.object(Path, "read_text", return_value=json.dumps({"companies": bad})), \
             patch.object(Path, "exists", return_value=True):
            loaded = ats_sources.load_watchlist(Path("/fake/watchlist.json"))
        self.assertEqual([e["company"] for e in loaded], ["GoodJibe"])

    def test_plural_internships_matched(self) -> None:
        self.assertIsNotNone(ats_sources._INTERN_COOP_RE.search("Software Undergrad Engineering Internships"))
        self.assertIsNotNone(check_jobs.INTERN_COOP_RE.search("Software Undergrad Engineering Internships"))
        self.assertIsNone(ats_sources._INTERN_COOP_RE.search("International Sales Manager"))


class NewAtsAdapterTests(unittest.TestCase):
    def test_jibe_adapter(self) -> None:
        payload = {
            "jobs": [
                {
                    "data": {
                        "req_id": "104838",
                        "slug": "104838",
                        "title": "Physical AI Research Intern",
                        "full_location": "Santa Clara, CA",
                        "posted_date": "2026-12-09T12:00:00+0000",
                        "categories": [{"name": "Engineering"}],
                    }
                },
                {
                    "data": {
                        "req_id": "104839",
                        "slug": "104839",
                        "title": "Human Resources Intern",
                        "full_location": "Austin, TX",
                        "posted_date": "2026-12-09T12:00:00+0000",
                        "categories": [{"name": "HR"}],
                    }
                },
            ]
        }
        sess = MagicMock()
        sess.get.return_value = _mock_response(json_data=payload)
        rows = ats_sources._fetch_jibe(sess, {"company": "AMD", "host": "careers.amd.com"}, NOW)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["cells"], ["AMD", "Physical AI Research Intern", "Santa Clara, CA", "6h"])
        self.assertEqual(rows[0]["link"], "https://careers.amd.com/jobs/104838")

    def test_radancy_adapter(self) -> None:
        html = """
        <section id="search-results-list"><ul>
          <li data-category="Software Engineering">
            <a data-job-id="1001" href="/job/mountain-view/summer-2027-swe-intern/27595/1001">
              <h2>Summer 2027 Software Engineer Intern</h2>
              <span class="job-location">Mountain View, CA</span>
            </a>
          </li>
          <li data-category="Marketing">
            <a data-job-id="1002" href="/job/mountain-view/brand-marketing-intern/27595/1002">
              <h2>Brand Marketing Intern</h2>
              <span class="job-location">Mountain View, CA</span>
            </a>
          </li>
        </ul></section>
        """
        sess = MagicMock()
        sess.get.return_value = _mock_response(text=html)
        rows = ats_sources._fetch_radancy(
            sess, {"company": "Intuit", "host": "jobs.intuit.com", "path": "/search-jobs/intern"}, NOW
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["cells"][1], "Summer 2027 Software Engineer Intern")
        self.assertEqual(rows[0]["cells"][2], "Mountain View, CA")
        self.assertEqual(
            rows[0]["link"],
            "https://jobs.intuit.com/job/mountain-view/summer-2027-swe-intern/27595/1001",
        )

    def test_avature_adapter(self) -> None:
        html = """
        <article class="article article--result">
          <h3><a href="https://synopsys.avature.net/careers/JobDetail/Software-Intern-19750/19750">
            Software Engineering Intern
          </a></h3>
          <div class="article__header__text__subtitle">
            <span class="list-item-jobId">Job ID 19750</span>
            <span class="list-item-location">Sunnyvale, CA</span>
            <span class="list-item-posted">Posted 08-Dec-2026</span>
          </div>
        </article>
        """
        sess = MagicMock()
        sess.get.return_value = _mock_response(text=html)
        rows = ats_sources._fetch_avature(
            sess, {"company": "Synopsys", "host": "synopsys.avature.net"}, NOW
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["cells"], ["Synopsys", "Software Engineering Intern", "Sunnyvale, CA", "1d"])

    def test_attrax_adapter_sap_and_adp(self) -> None:
        html = """
        <article class="card-job" data-id="7440001">
          <h2><a href="/en/jobs/7440001/ml-intern/">Machine Learning Scientist Intern</a></h2>
          <ul>
            <li>Teams : AI Research</li>
            <li>Locations : Palo Alto, CA</li>
          </ul>
          <time datetime="2026-12-08T18:00:00Z">12/08/2026</time>
        </article>
        """
        sess = MagicMock()
        sess.get.return_value = _mock_response(text=html)
        rows = ats_sources._fetch_attrax(sess, {"company": "SAP", "host": "jobs.sap.com"}, NOW)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["cells"], ["SAP", "Machine Learning Scientist Intern", "Palo Alto, CA", "24h"])
        self.assertEqual(rows[0]["link"], "https://jobs.sap.com/en/jobs/7440001/ml-intern/")

    def test_successfactors_rss_adapter_and_xxe_guard(self) -> None:
        rss = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>Generative AI &amp; ML Engineering Intern (Summer 2027) (Bloomington, MN, US)</title>
            <link>https://seagatecareers.com/job/Bloomington-GenAI-Intern/1449487200/?feedId=null&amp;utm_source=J2WRSS</link>
            <pubDate>Wed, 09 Dec 2026 08:00:00 GMT</pubDate>
          </item>
          <item>
            <title>Occupational Health Intern (Samut Prakan, TH)</title>
            <link>https://seagatecareers.com/job/Health-Intern/1449266100/</link>
            <pubDate>Wed, 09 Dec 2026 08:00:00 GMT</pubDate>
          </item>
        </channel></rss>
        """
        sess = MagicMock()
        sess.get.return_value = _mock_response(text=rss)
        rows = ats_sources._fetch_successfactors_rss(
            sess, {"company": "Seagate Technology", "host": "seagatecareers.com"}, NOW
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0]["cells"],
            ["Seagate Technology", "Generative AI & ML Engineering Intern (Summer 2027)", "Bloomington, MN, US", "10h"],
        )
        self.assertEqual(rows[0]["link"], "https://seagatecareers.com/job/Bloomington-GenAI-Intern/1449487200/")

        # Reject DOCTYPE / ENTITY payloads
        sess.get.return_value = _mock_response(text='<!DOCTYPE foo [<!ENTITY xxe "bad">]><rss/>')
        with self.assertRaises(ValueError):
            ats_sources._fetch_successfactors_rss(
                sess, {"company": "Seagate Technology", "host": "seagatecareers.com"}, NOW
            )

    def test_apple_adapter(self) -> None:
        sess = MagicMock()
        sess.get.return_value = _mock_response(headers={"x-apple-csrf-token": "tok123"})
        sess.post.return_value = _mock_response(
            json_data={
                "res": {
                    "totalRecords": 1,
                    "searchResults": [
                        {
                            "positionId": "200664320",
                            "postingTitle": "Software Undergrad Engineering Internships",
                            "team": {"teamName": "Students"},
                            "locations": [{"city": "Cupertino", "stateProvince": "CA", "countryName": "United States"}],
                            "postDateInGMT": "2026-12-09T12:00:00Z",
                        }
                    ],
                }
            }
        )
        rows = ats_sources._fetch_apple(sess, {"company": "Apple"}, NOW)
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0]["cells"],
            ["Apple", "Software Undergrad Engineering Internships", "Cupertino, CA, United States", "6h"],
        )
        self.assertEqual(rows[0]["link"], "https://jobs.apple.com/en-us/details/200664320")

    def test_meta_adapter_self_healing_doc_id(self) -> None:
        html = (
            '{"LSD",[],{"token":"lsd_tok"}} '
            '"https://static.xx.fbcdn.net/rsrc.php/v3/abc/r/bundle.js"'
        )
        js_bundle = 'params:{id:"99999999999999999",name:"CareersJobSearchResultsDataQuery"}'
        sess = MagicMock()
        sess.get.side_effect = [
            _mock_response(text=html),
            _mock_response(text=js_bundle),
        ]
        sess.post.side_effect = [
            _mock_response(json_data={"errors": [{"message": "rotated"}]}),
            _mock_response(
                json_data={
                    "data": {
                        "job_search_with_featured_jobs_v2": {
                            "all_jobs": [
                                {
                                    "id": "1952991802037374",
                                    "title": "Software Engineering Intern",
                                    "locations": ["Bellevue, WA", "Menlo Park, CA"],
                                    "teams": ["Software Engineering"],
                                    "sub_teams": [],
                                }
                            ]
                        }
                    }
                }
            ),
        ]
        rows = ats_sources._fetch_meta(sess, {"company": "Meta"}, NOW)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["cells"], ["Meta", "Software Engineering Intern", "Bellevue, WA | Menlo Park, CA", ""])
        self.assertEqual(rows[0]["link"], "https://www.metacareers.com/jobs/1952991802037374")

    def test_ibm_and_shopify_adapters(self) -> None:
        sess = MagicMock()
        sess.post.return_value = _mock_response(
            json_data={
                "hits": {
                    "hits": [
                        {
                            "_source": {
                                "title": "Software Developer Intern 2027",
                                "url": "https://careers.ibm.com/careers/JobDetail?jobId=141113",
                                "field_keyword_08": "Software Engineering",
                                "field_keyword_19": "Markham, CA",
                            }
                        }
                    ]
                }
            }
        )
        ibm_rows = ats_sources._fetch_ibm(sess, {"company": "IBM"}, NOW)
        self.assertEqual(len(ibm_rows), 1)
        self.assertEqual(ibm_rows[0]["cells"], ["IBM", "Software Developer Intern 2027", "Markham, CA", ""])

        shopify_html = """
        <a href="/careers/can-software-engineering-internships-summer-2027_7ebb28da-0f4a-40ae-b41f-f5de60f12345">
          <h3>Software Engineering Internships - Summer 2027</h3>
          <span>Remote - Americas</span>
        </a>
        """
        sess.get.return_value = _mock_response(text=shopify_html)
        shop_rows = ats_sources._fetch_shopify(sess, {"company": "Shopify"}, NOW)
        self.assertEqual(len(shop_rows), 1)
        self.assertEqual(
            shop_rows[0]["cells"],
            ["Shopify", "Software Engineering Internships - Summer 2027", "Remote - Americas", ""],
        )

    def test_tesla_adapter(self) -> None:
        payload = {
            "lookup": {
                "locations": {
                    "401022": "Palo Alto, California",
                    "500100": "Toronto, Ontario",
                    "600200": "Grünheide (mark), Brandenburg",
                },
                "departments": {
                    "10": "Vehicle Software",
                    "20": "People",
                    "30": "Engineering & Information Technology",
                },
                "sites": {"US": "United States", "CA": "Canada", "DE": "Germany"},
            },
            "geo": [
                {
                    "id": "5",
                    "sites": [
                        {
                            "id": "US",
                            "states": [{"id": "CA", "cities": {"Palo Alto": ["401022"]}}],
                        },
                        {
                            "id": "CA",
                            "states": [{"id": "ON", "cities": {"Toronto": ["500100"]}}],
                        },
                    ],
                },
                {
                    "id": "3",
                    "sites": [
                        {"id": "DE", "cities": {"Grünheide": ["600200"]}},
                    ],
                },
            ],
            "listings": [
                {
                    "id": "292511",
                    "t": "Internship, Software Engineer, Automated Diagnostics Intern (Summer 2027)",
                    "dp": "10",
                    "l": "401022",
                    "y": 3,
                },
                {
                    "id": "292512",
                    "t": "Firmware Co-op, Powertrain (Winter 2027)",
                    "dp": "30",
                    "l": "500100",
                    "y": 3,
                },
                {
                    "id": "277617",
                    "t": "Technical Recruiter, North America Internship Team",
                    "dp": "20",
                    "l": "401022",
                    "y": 1,
                },
                {
                    "id": "287928",
                    "t": "Engineering Technician Program Trainee",
                    "dp": "30",
                    "l": "401022",
                    "y": 3,
                },
                {
                    "id": "281033",
                    "t": "Data Engineering Internship (m/w/d)",
                    "dp": "30",
                    "l": "600200",
                    "y": 3,
                },
            ],
        }
        with patch.object(ats_sources, "_tesla_get_json", return_value=payload):
            rows = ats_sources._fetch_tesla(MagicMock(), {"company": "Tesla"}, NOW)
        self.assertEqual(len(rows), 3)
        self.assertEqual(
            rows[0]["cells"],
            [
                "Tesla",
                "Internship, Software Engineer, Automated Diagnostics Intern (Summer 2027)",
                "Palo Alto, California, USA",
                "",
            ],
        )
        self.assertEqual(
            rows[0]["link"],
            "https://www.tesla.com/careers/search/job/internship-software-engineer-automated-diagnostics-intern-summer-2027-292511",
        )
        self.assertEqual(rows[1]["cells"][2], "Toronto, Ontario, Canada")
        self.assertEqual(rows[2]["cells"][2], "Grünheide (mark), Brandenburg, Germany")
        self.assertEqual(
            check_jobs.normalize_url(rows[0]["link"]),
            "tesla.com/careers/search/job/292511",
        )

    def test_tesla_get_json_waf_raises_rate_limit(self) -> None:
        import sys
        fake_cffi = MagicMock()
        fake_cffi.requests.get.return_value = _mock_response(
            status_code=403, text="<html><title>Access Denied</title></html>"
        )
        with patch.dict(sys.modules, {"curl_cffi": fake_cffi, "curl_cffi.requests": fake_cffi.requests}):
            with self.assertRaises(ats_sources.RateLimitError):
                ats_sources._tesla_get_json(ats_sources._TESLA_STATE_URL)

        fake_cffi.requests.get.return_value = _mock_response(
            status_code=200, text="<html><title>Access Denied</title></html>"
        )
        fake_cffi.requests.get.return_value.json.side_effect = ValueError("not json")
        with patch.dict(sys.modules, {"curl_cffi": fake_cffi, "curl_cffi.requests": fake_cffi.requests}):
            with self.assertRaises(ats_sources.RateLimitError):
                ats_sources._tesla_get_json(ats_sources._TESLA_STATE_URL)

    def test_tesla_proxy_config_and_redaction(self) -> None:
        import os
        import sys
        fake_cffi = MagicMock()
        fake_cffi.requests.get.return_value = _mock_response(json_data={"listings": []})
        with patch.dict(os.environ, {"TESLA_PROXY_URL": "http://user:secretpass@proxy.example:8080"}, clear=False):
            with patch.dict(sys.modules, {"curl_cffi": fake_cffi, "curl_cffi.requests": fake_cffi.requests}):
                ats_sources._tesla_get_json(ats_sources._TESLA_STATE_URL)
        _, kwargs = fake_cffi.requests.get.call_args
        self.assertEqual(
            kwargs["proxies"],
            {
                "http": "http://user:secretpass@proxy.example:8080",
                "https": "http://user:secretpass@proxy.example:8080",
            },
        )

        # Credentials must never leak in error messages when proxy request fails
        fake_cffi.requests.get.side_effect = RuntimeError("proxy http://user:secretpass@proxy.example:8080 failed")
        with patch.dict(os.environ, {"TESLA_PROXY_URL": "http://user:secretpass@proxy.example:8080"}, clear=False):
            with patch.dict(sys.modules, {"curl_cffi": fake_cffi, "curl_cffi.requests": fake_cffi.requests}):
                with patch("ats_sources.time.sleep"):
                    with self.assertRaises(RuntimeError) as ctx:
                        ats_sources._tesla_get_json(ats_sources._TESLA_STATE_URL)
        self.assertNotIn("secretpass", str(ctx.exception))

        # Invalid scheme rejected
        with patch.dict(os.environ, {"TESLA_PROXY_URL": "ftp://bad.example"}, clear=False):
            with self.assertRaises(ValueError):
                ats_sources._tesla_proxy_config()


class CanonicalUrlTests(unittest.TestCase):
    def test_new_provider_canonicalization(self) -> None:
        self.assertEqual(
            check_jobs.normalize_url("https://careers.se.com/jobs/136319"),
            check_jobs.normalize_url("https://se.jibeapply.com/jobs/136319?icims=1&utm_source=Simplify"),
        )
        self.assertEqual(
            check_jobs.normalize_url("https://synopsys.avature.net/careers/JobDetail/Intern-19750/19750?businessTitle=SWE"),
            check_jobs.normalize_url("https://synopsys.avature.net/careers/JobDetail/19750?utm_source=Simplify"),
        )
        self.assertEqual(
            check_jobs.normalize_url("https://jobs.intuit.com/job/mountain-view/swe-intern/27595/100620927536?utm_source=Simplify"),
            "jobs.intuit.com/job/100620927536",
        )
        self.assertEqual(
            check_jobs.normalize_url("https://careers.arm.com/en/job/austin/swe-intern/33099/104335376944"),
            "careers.arm.com/job/104335376944",
        )
        self.assertEqual(
            check_jobs.normalize_url("https://www.metacareers.com/profile/job_details/1952991802037374"),
            check_jobs.normalize_url("https://www.metacareers.com/jobs/1952991802037374"),
        )
        self.assertEqual(
            check_jobs.normalize_url("https://www.shopify.com/careers/can-swe-intern_7ebb28da-0f4a-40ae-b41f-f5de60f12345"),
            "shopify.com/careers/7ebb28da-0f4a-40ae-b41f-f5de60f12345",
        )
        self.assertEqual(
            check_jobs.normalize_url("https://www.tesla.com/careers/search/job/swe-intern-281097?ref=Simplify"),
            check_jobs.normalize_url("https://www.tesla.com/careers/search/job/281097"),
        )
        self.assertEqual(
            check_jobs.normalize_url("https://seagatecareers.com/job/Bloomington-GenAI/1449487200/?feedId=null"),
            "seagatecareers.com/job/1449487200",
        )
        self.assertEqual(
            check_jobs.normalize_url("https://jobs.sap.com/en/jobs/744000166225259/sap-ixp-intern/"),
            "jobs.sap.com/jobs/744000166225259",
        )


if __name__ == "__main__":
    unittest.main()
