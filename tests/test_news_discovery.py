#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from pathlib import Path

from news_digest.discovery import (
    DEFAULT_QUERY_SPECS,
    DiscoveryConfig,
    NewsDiscovery,
    QuerySpec,
    _classify_freshness,
)


class FakeDiscovery(NewsDiscovery):
    def __init__(self, config, query_specs, responses):
        self.responses = responses
        super().__init__(config, query_specs)

    def _search_query(self, spec):
        value = self.responses[spec.label]
        if isinstance(value, Exception):
            raise value
        return value


class NewsDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp.name) / "news.db")
        self.specs = (
            QuerySpec("world news", "global", "全球", "google news", "en"),
            QuerySpec("China news", "china", "国内", "!360search", "zh-CN", ""),
        )
        self.config = DiscoveryConfig(
            searxng_url="http://127.0.0.1:8080",
            db_path=self.db_path,
            timeout_seconds=2,
            results_per_query=8,
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_default_queries_use_google_news_and_verified_domestic_engines(self):
        self.assertEqual(len(DEFAULT_QUERY_SPECS), 12)
        specs = DEFAULT_QUERY_SPECS
        self.assertEqual(sum(1 for spec in specs if spec.engines == "google news"), 6)
        self.assertEqual(sum(1 for spec in specs if spec.engines == "!360search"), 3)
        self.assertEqual(sum(1 for spec in specs if spec.engines == "!quark"), 3)

    def test_bang_query_pins_domestic_engine_without_engines_parameter(self):
        service = NewsDiscovery(self.config, self.specs)
        response = BytesIO(json.dumps({"results": []}).encode("utf-8"))
        with patch("news_digest.discovery.urllib.request.urlopen", return_value=response) as mocked:
            service._search_query(QuerySpec(
                "China news", "china", "国内360", "!360search", "zh-CN", ""
            ))
        request = mocked.call_args.args[0]
        query = parse_qs(urlsplit(request.full_url).query)
        self.assertEqual(query["q"], ["!360search China news"])
        self.assertNotIn("engines", query)
        self.assertEqual(query["language"], ["zh-CN"])
        self.assertEqual(query["time_range"], ["day"])

    def test_google_news_engine_selector_remains_unchanged(self):
        service = NewsDiscovery(self.config, self.specs)
        response = BytesIO(json.dumps({"results": []}).encode("utf-8"))
        with patch("news_digest.discovery.urllib.request.urlopen", return_value=response) as mocked:
            service._search_query(QuerySpec(
                "world news", "global", "全球", "google news", "en"
            ))
        query = parse_qs(urlsplit(mocked.call_args.args[0].full_url).query)
        self.assertEqual(query["q"], ["world news"])
        self.assertEqual(query["engines"], ["google news"])

    def test_freshness_classification_uses_publication_time_not_discovery_time(self):
        now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(
            _classify_freshness(now - timedelta(hours=23), now), "fresh"
        )
        self.assertEqual(
            _classify_freshness(now - timedelta(hours=25), now), "stale"
        )
        self.assertEqual(_classify_freshness("", now), "unknown")
        self.assertEqual(
            _classify_freshness(now + timedelta(minutes=10), now), "unknown"
        )

    def test_run_skips_stale_and_keeps_undated_as_unknown(self):
        now = datetime.now(timezone.utc)
        fresh = {
            "title": "Fresh story",
            "url": "https://example.com/fresh",
            "publishedDate": (now - timedelta(hours=2)).isoformat(),
        }
        stale = {
            "title": "Old story",
            "url": "https://example.com/old",
            "publishedDate": (now - timedelta(hours=30)).isoformat(),
        }
        unknown = {
            "title": "Undated story",
            "url": "https://example.com/undated",
        }
        service = FakeDiscovery(
            self.config, self.specs,
            {"全球": [fresh, stale, unknown], "国内": []},
        )
        summary = service.run_once()
        self.assertEqual(summary["fresh_result_count"], 1)
        self.assertEqual(summary["stale_result_count"], 1)
        self.assertEqual(summary["unknown_date_result_count"], 1)
        self.assertEqual(summary["observation_count"], 2)
        self.assertEqual(summary["new_candidate_count"], 2)

        db = sqlite3.connect(self.db_path)
        try:
            rows = db.execute(
                "SELECT title, freshness_status FROM news_candidates ORDER BY title"
            ).fetchall()
            self.assertEqual(rows, [
                ("Fresh story", "fresh"),
                ("Undated story", "unknown"),
            ])
        finally:
            db.close()

        latest = service.list_latest(10)
        self.assertEqual(len(latest), 2)
        self.assertEqual(
            {item["freshness_status"] for item in latest}, {"fresh", "unknown"}
        )

    def test_existing_undated_candidate_becomes_stale_when_date_is_later_known(self):
        service = FakeDiscovery(
            self.config, self.specs,
            {
                "全球": [{
                    "title": "Previously undated",
                    "url": "https://example.com/previously-undated",
                }],
                "国内": [],
            },
        )
        first = service.run_once()
        self.assertEqual(first["unknown_date_result_count"], 1)
        self.assertEqual(len(service.list_latest(10)), 1)

        service.responses["全球"] = [{
            "title": "Previously undated",
            "url": "https://example.com/previously-undated",
            "publishedDate": (
                datetime.now(timezone.utc) - timedelta(hours=30)
            ).isoformat(),
        }]
        second = service.run_once()
        self.assertEqual(second["stale_result_count"], 1)
        self.assertEqual(service.list_latest(10), [])

        db = sqlite3.connect(self.db_path)
        try:
            status = db.execute(
                "SELECT freshness_status FROM news_candidates"
            ).fetchone()[0]
            self.assertEqual(status, "stale")
        finally:
            db.close()

    def test_persists_candidates_and_deduplicates_same_url(self):
        now = datetime.now(timezone.utc).isoformat()
        shared = {
            "title": "A major event",
            "url": "https://example.com/story?utm_source=feed",
            "content": "Summary",
            "publishedDate": now,
            "engine": "google news",
        }
        service = FakeDiscovery(
            self.config, self.specs,
            {"全球": [shared], "国内": [{**shared, "url": "https://example.com/story"}]},
        )
        summary = service.run_once()
        self.assertEqual(summary["successful_queries"], 2)
        self.assertEqual(summary["observation_count"], 2)
        self.assertEqual(summary["new_candidate_count"], 1)

        db = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM news_candidates").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM news_observations").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM discovery_runs").fetchone()[0], 1)
        finally:
            db.close()
        latest = service.list_latest(5)
        self.assertEqual(len(latest), 1)
        self.assertEqual(latest[0]["query_hits"], 2)
        self.assertIn("global", latest[0]["regions"])
        self.assertIn("china", latest[0]["regions"])

    def test_existing_database_is_migrated_and_stale_rows_are_hidden(self):
        service = NewsDiscovery(self.config, self.specs)
        db = sqlite3.connect(self.db_path)
        try:
            db.execute(
                """INSERT INTO news_candidates
                   (normalized_url, url, title, snippet, published_at, source_domain,
                    first_seen_at, last_seen_at, freshness_status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                ("https://example.com/old", "https://example.com/old", "Old legacy",
                 "", "2010-12-29T16:42:21Z", "example.com", "2026-12-25",
                 "2026-12-25", "fresh"),
            )
            db.commit()
        finally:
            db.close()

        migrated = NewsDiscovery(self.config, self.specs)
        self.assertEqual(migrated.list_latest(10), [])
        db = sqlite3.connect(self.db_path)
        try:
            status = db.execute(
                "SELECT freshness_status FROM news_candidates WHERE title='Old legacy'"
            ).fetchone()[0]
            self.assertEqual(status, "stale")
        finally:
            db.close()

    def test_one_failed_query_does_not_abort_other_regions(self):
        now = datetime.now(timezone.utc).isoformat()
        service = FakeDiscovery(
            self.config, self.specs,
            {
                "全球": TimeoutError("simulated timeout"),
                "国内": [{
                    "title": "国内新闻",
                    "url": "https://news.example.cn/item/1",
                    "content": "摘要",
                    "publishedDate": now,
                }],
            },
        )
        summary = service.run_once()
        self.assertEqual(summary["successful_queries"], 1)
        self.assertEqual(summary["new_candidate_count"], 1)

    def test_rejects_non_http_urls_and_empty_titles(self):
        service = FakeDiscovery(self.config, self.specs, {"全球": [], "国内": []})
        self.assertIsNone(service._candidate_from_result({
            "title": "bad scheme", "url": "file:///etc/passwd"
        }))
        self.assertIsNone(service._candidate_from_result({
            "title": "", "url": "https://example.com/item"
        }))


if __name__ == "__main__":
    unittest.main()
