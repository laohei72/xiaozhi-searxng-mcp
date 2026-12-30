#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import json
import os
import unittest
import urllib.error
import urllib.parse
from io import BytesIO
from unittest.mock import patch

from search_mcp.mediastack_news import fetch_mediastack_news, get_recent_article


class MediastackNewsTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"MEDIASTACK_ACCESS_KEY": "test-key"}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_fetch_formats_articles_and_builds_filters(self):
        payload = {
            "pagination": {"limit": 2, "offset": 0, "count": 1, "total": 9},
            "data": [{
                "title": "Global technology news",
                "description": "A short article summary.",
                "url": "https://example.com/story",
                "source": "Example International",
                "author": "News Desk",
                "country": "gb",
                "language": "en",
                "published_at": "2026-12-30T08:30:00+00:00",
            }],
        }
        response = BytesIO(json.dumps(payload).encode("utf-8"))
        with patch("search_mcp.mediastack_news.urllib.request.urlopen", return_value=response) as mocked:
            output = fetch_mediastack_news(
                keywords="technology",
                countries="gb,fr",
                languages="en,fr",
                categories="technology",
                sources="example-source",
                limit=2,
            )

        request = mocked.call_args.args[0]
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)
        self.assertEqual(query["access_key"], ["test-key"])
        self.assertEqual(query["keywords"], ["technology"])
        self.assertEqual(query["countries"], ["gb,fr"])
        self.assertEqual(query["languages"], ["en,fr"])
        self.assertEqual(query["categories"], ["technology"])
        self.assertEqual(query["sources"], ["example-source"])
        self.assertIn("Global technology news", output)
        self.assertIn("Example International", output)
        self.assertIn("2026-12-30T08:30:00+00:00", output)
        self.assertIn("https://example.com/story", output)

    def test_search_registers_article_for_followup_reading(self):
        payload = {
            "data": [{
                "title": "Specific international report",
                "description": "A short summary.",
                "url": "https://example.com/full-story",
                "source": "Example News",
                "published_at": "2026-12-30T08:30:00+00:00",
            }]
        }
        response = BytesIO(json.dumps(payload).encode("utf-8"))
        with patch("search_mcp.mediastack_news.urllib.request.urlopen", return_value=response):
            output = fetch_mediastack_news()
        self.assertIn("https://example.com/full-story", output)
        self.assertEqual(
            get_recent_article("https://example.com/full-story"),
            {
                "title": "Specific international report",
                "source": "Example News",
                "published": "2026-12-30T08:30:00+00:00",
            },
        )

    def test_missing_api_key_fails_before_network_request(self):
        with patch.dict(os.environ, {}, clear=True):
            with patch("search_mcp.mediastack_news.urllib.request.urlopen") as mocked:
                with self.assertRaisesRegex(RuntimeError, "未配置 Mediastack API Key"):
                    fetch_mediastack_news()
                mocked.assert_not_called()

    def test_free_plan_or_account_errors_are_explained(self):
        body = {"error": {"code": "usage_limit_reached", "message": "Quota reached"}}
        error = urllib.error.HTTPError(
            "https://api.apilayer.net/mediastack/v1/news", 429, "Too Many Requests",
            None, BytesIO(json.dumps(body).encode("utf-8"))
        )
        with patch("search_mcp.mediastack_news.urllib.request.urlopen", side_effect=error):
            with self.assertRaisesRegex(RuntimeError, "本月 API 请求额度已用完"):
                fetch_mediastack_news()

    def test_empty_result_is_reported(self):
        response = BytesIO(json.dumps({"pagination": {"total": 0}, "data": []}).encode("utf-8"))
        with patch("search_mcp.mediastack_news.urllib.request.urlopen", return_value=response):
            output = fetch_mediastack_news()
        self.assertIn("没有找到符合条件的新闻", output)


if __name__ == "__main__":
    unittest.main()
