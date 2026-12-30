#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import unittest
from unittest.mock import Mock, patch

from search_mcp.page_metadata import fetch_page_article


class ArticleReaderTests(unittest.TestCase):
    def _response(self, status, body=b""):
        response = Mock()
        response.status = status
        response.getheader.side_effect = (
            lambda name: "text/html; charset=utf-8" if name == "Content-Type" else None
        )
        response.read.return_value = body
        return response

    def test_extracts_public_article_body_and_reports_truncation(self):
        paragraph = (
            "The government published a detailed statement describing the latest "
            "developments, the people involved, the official response, and the next "
            "steps expected in the coming days. "
        ) * 18
        html = (
            "<html><head><title>Example international report</title></head>"
            "<body><article><h1>Example international report</h1>"
            f"<p>{paragraph}</p><p>{paragraph}</p>"
            "</article></body></html>"
        ).encode("utf-8")
        response = self._response(200, html)
        connection = Mock()

        with patch(
            "search_mcp.page_metadata._request_once",
            return_value=(response, connection),
        ):
            result = fetch_page_article("https://example.com/story", max_chars=1000)

        self.assertEqual(result["fetch_status"], "success", result)
        self.assertEqual(result["title"], "Example international report")
        self.assertTrue(result["text"])
        self.assertLessEqual(len(result["text"]), 1000)
        self.assertTrue(result["truncated"])
        response.close.assert_called_once()
        connection.close.assert_called_once()

    def test_refuses_http_access_denied(self):
        response = self._response(403, b"<html>Access denied</html>")
        connection = Mock()
        with patch(
            "search_mcp.page_metadata._request_once",
            return_value=(response, connection),
        ):
            result = fetch_page_article("https://example.com/story")

        self.assertEqual(result["fetch_status"], "blocked", result)
        response.close.assert_called_once()
        connection.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
