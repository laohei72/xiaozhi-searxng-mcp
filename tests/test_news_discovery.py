#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import sqlite3
import tempfile
import unittest
from pathlib import Path

from news_digest.discovery import DiscoveryConfig, NewsDiscovery, QuerySpec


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
            QuerySpec("China news", "china", "国内", "baidu,sogou wechat", "zh-CN", ""),
        )
        self.config = DiscoveryConfig(
            searxng_url="http://127.0.0.1:8080",
            db_path=self.db_path,
            timeout_seconds=2,
            results_per_query=8,
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_persists_candidates_and_deduplicates_same_url(self):
        shared = {
            "title": "A major event",
            "url": "https://example.com/story?utm_source=feed",
            "content": "Summary",
            "publishedDate": "2026-12-25",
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

    def test_one_failed_query_does_not_abort_other_regions(self):
        service = FakeDiscovery(
            self.config, self.specs,
            {
                "全球": TimeoutError("simulated timeout"),
                "国内": [{
                    "title": "国内新闻",
                    "url": "https://news.example.cn/item/1",
                    "content": "摘要",
                    "publishedDate": "2026-12-25",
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
