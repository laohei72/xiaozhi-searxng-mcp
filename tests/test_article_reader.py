#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import json
import os
import unittest
from unittest.mock import Mock, patch

from search_mcp.firecrawl_article import fetch_firecrawl_article


class FirecrawlArticleTests(unittest.TestCase):
    def setUp(self):
        self.payload = {
            "success": True,
            "data": {
                "markdown": "# International report\n\n" + ("Detailed report text. " * 120),
                "metadata": {
                    "title": "International report",
                    "author": "Example reporter",
                    "publishedTime": "2026-12-30T10:00:00Z",
                    "sourceURL": "https://example.com/story",
                },
            },
        }

    def _response(self, payload):
        response = Mock()
        response.status = 200
        response.read.return_value = json.dumps(payload).encode("utf-8")
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        return response

    @patch.dict(os.environ, {"FIRECRAWL_API_KEY": "test-key"})
    @patch("search_mcp.firecrawl_article._validate_target")
    @patch("search_mcp.firecrawl_article.urllib.request.urlopen")
    def test_extracts_markdown_and_reports_truncation(self, mocked_open, mocked_validate):
        mocked_open.return_value = self._response(self.payload)
        result = fetch_firecrawl_article("https://example.com/story", max_chars=1000)
        self.assertEqual(result["fetch_status"], "success", result)
        self.assertEqual(result["title"], "International report")
        self.assertEqual(result["author"], "Example reporter")
        self.assertLessEqual(len(result["text"]), 1000)
        self.assertTrue(result["truncated"])
        request = mocked_open.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.firecrawl.dev/v2/scrape")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body["formats"], ["markdown"])
        self.assertTrue(body["onlyMainContent"])
        self.assertEqual(body["maxAge"], 0)
        self.assertFalse(body["storeInCache"])
        mocked_validate.assert_called_once_with("https://example.com/story")

    @patch.dict(os.environ, {}, clear=True)
    @patch("search_mcp.firecrawl_article.urllib.request.urlopen")
    def test_requires_api_key_without_network_request(self, mocked_open):
        result = fetch_firecrawl_article("https://example.com/story")
        self.assertEqual(result["fetch_status"], "not_configured")
        mocked_open.assert_not_called()

    @patch.dict(os.environ, {"FIRECRAWL_API_KEY": "test-key"})
    @patch("search_mcp.firecrawl_article._validate_target", side_effect=ValueError("private IP"))
    @patch("search_mcp.firecrawl_article.urllib.request.urlopen")
    def test_rejects_url_that_fails_public_address_preflight(self, mocked_open, _):
        result = fetch_firecrawl_article("https://example.com/story")
        self.assertEqual(result["fetch_status"], "unsafe_url")
        mocked_open.assert_not_called()

    @patch.dict(os.environ, {"FIRECRAWL_API_KEY": "test-key"})
    @patch("search_mcp.firecrawl_article._validate_target")
    @patch("search_mcp.firecrawl_article.urllib.request.urlopen")
    def test_reports_firecrawl_quota_exhaustion(self, mocked_open, _):
        from urllib.error import HTTPError
        mocked_open.side_effect = HTTPError(
            "https://api.firecrawl.dev/v2/scrape", 402, "quota", {}, None
        )
        result = fetch_firecrawl_article("https://example.com/story")
        self.assertEqual(result["fetch_status"], "quota_exceeded")

    @patch.dict(os.environ, {"FIRECRAWL_API_KEY": "test-key"})
    @patch("search_mcp.firecrawl_article._validate_target")
    @patch("search_mcp.firecrawl_article.urllib.request.urlopen")
    def test_does_not_return_access_challenge_as_article(self, mocked_open, _):
        payload = {
            "success": True,
            "data": {
                "markdown": "Verify you are human. Complete the security check.",
                "metadata": {"title": "Security check"},
            },
        }
        mocked_open.return_value = self._response(payload)
        result = fetch_firecrawl_article("https://example.com/story")
        self.assertEqual(result["fetch_status"], "blocked")


if __name__ == "__main__":
    unittest.main()
