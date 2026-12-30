#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import json
import unittest
from io import BytesIO
from unittest.mock import patch

from search_mcp.newsnow_hotlist import (
    PLATFORMS,
    _normalize_platforms,
    _timestamp,
    _fetch_one,
    fetch_hot_news,
)


class NewsNowHotlistTests(unittest.TestCase):
    def test_chinese_alias_and_multiple_platforms(self):
        self.assertEqual(_normalize_platforms("微博、百度"), ["weibo", "baidu"])
        self.assertEqual(_normalize_platforms("全部"), [
            "baidu", "weibo", "zhihu", "douyin",
            "bilibili-hot-search", "tieba", "toutiao", "thepaper",
        ])

    def test_unknown_platform_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "暂不支持平台"):
            _normalize_platforms("不存在的平台")

    def test_timestamp_accepts_milliseconds_and_iso(self):
        self.assertEqual(_timestamp(1798185600000), "2026-12-25 16:00")
        self.assertEqual(_timestamp("2026-12-25T08:00:00Z"), "2026-12-25 16:00")
        self.assertEqual(_timestamp("not-a-date"), "")

    def test_fetch_one_parses_newsnow_items_response(self):
        payload = {
            "status": "success",
            "id": "baidu",
            "updatedTime": 1798185600000,
            "items": [{"title": "测试热搜", "url": "https://example.com/a"}],
        }
        response = BytesIO(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        with patch("search_mcp.newsnow_hotlist.urllib.request.urlopen", return_value=response):
            result = _fetch_one("baidu", 3)
        self.assertEqual(result["id"], "baidu")
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["items"][0]["title"], "测试热搜")

    def test_fetch_hot_news_formats_title_link_and_extra(self):
        payload = {
            "status": "cache",
            "id": "weibo",
            "updatedTime": 1798185600000,
            "items": [{
                "title": "测试热搜",
                "url": "https://example.com/a",
                "extra": {"info": "热度 12345", "diff": 2},
            }],
        }
        response = BytesIO(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        with patch("search_mcp.newsnow_hotlist.urllib.request.urlopen", return_value=response):
            output = fetch_hot_news("微博", 5)
        self.assertIn("【微博热搜】", output)
        self.assertIn("测试热搜", output)
        self.assertIn("热度 12345", output)
        self.assertIn("排名变化：+2", output)
        self.assertIn("https://example.com/a", output)

    def test_partial_platform_failure_does_not_discard_success(self):
        def fake_fetch(source_id, timeout):
            if source_id == "weibo":
                raise RuntimeError("暂时不可用")
            return {
                "id": source_id,
                "status": "success",
                "updated_time": "",
                "items": [{"title": f"{PLATFORMS[source_id]}测试", "url": "https://example.com/"}],
            }
        with patch("search_mcp.newsnow_hotlist._fetch_one", side_effect=fake_fetch):
            output = fetch_hot_news("微博、百度", 2)
        self.assertIn("微博热搜】暂时无法获取", output)
        self.assertIn("百度热搜测试", output)


    def test_exact_cross_platform_titles_are_grouped_once(self):
        def fake_fetch(source_id, timeout):
            title = "同一条热点新闻！" if source_id in {"weibo", "baidu"} else "另一条新闻"
            return {
                "id": source_id,
                "status": "success",
                "updated_time": "",
                "items": [
                    {"title": title, "url": "https://example.com/shared",
                     "extra": {"info": "热度 12345", "diff": 2}},
                    {"title": f"{PLATFORMS[source_id]}独有新闻", "url": "https://example.com/unique"},
                ],
            }
        with patch("search_mcp.newsnow_hotlist._fetch_one", side_effect=fake_fetch):
            output = fetch_hot_news("微博、百度", 2)
        self.assertIn("【多平台共同热点】", output)
        self.assertIn("同一条热点新闻！", output)
        self.assertIn("微博热搜第1名", output)
        self.assertIn("百度热搜第1名", output)
        self.assertIn("热度 12345", output)
        self.assertIn("排名变化+2", output)
        self.assertEqual(output.count("同一条热点新闻！"), 1)
        self.assertIn("微博热搜独有新闻", output)
        self.assertIn("百度热搜独有新闻", output)

    def test_single_platform_does_not_claim_platform_unique_topics(self):
        def fake_fetch(source_id, timeout):
            return {
                "id": source_id,
                "status": "success",
                "updated_time": "",
                "items": [{"title": "单平台热榜新闻"}],
            }
        with patch("search_mcp.newsnow_hotlist._fetch_one", side_effect=fake_fetch):
            output = fetch_hot_news("百度", 5)
        self.assertIn("【热榜内容】", output)
        self.assertNotIn("【各平台独有热点】", output)
        self.assertIn("单平台热榜新闻", output)

    def test_shared_topics_are_ranked_by_platform_coverage_then_rank(self):
        def fake_fetch(source_id, timeout):
            if source_id == "weibo":
                items = [
                    {"title": "两平台共同新闻", "extra": {"info": "热度 9000"}},
                    {"title": "三平台共同新闻"},
                    {"title": "微博独有新闻"},
                ]
            elif source_id == "baidu":
                items = [
                    {"title": "百度独有新闻"},
                    {"title": "两平台共同新闻", "extra": {"info": "热度 8000"}},
                    {"title": "三平台共同新闻"},
                ]
            else:
                items = [
                    {"title": "三平台共同新闻"},
                    {"title": "知乎独有新闻"},
                ]
            return {"id": source_id, "status": "success", "updated_time": "", "items": items}

        with patch("search_mcp.newsnow_hotlist._fetch_one", side_effect=fake_fetch):
            output = fetch_hot_news("微博、百度、知乎", 5)

        shared_section = output.split("【各平台独有热点】", 1)[0]
        self.assertLess(shared_section.index("三平台共同新闻"), shared_section.index("两平台共同新闻"))
        self.assertIn("覆盖3个平台", shared_section)
        self.assertIn("覆盖2个平台", shared_section)
        self.assertLess(shared_section.index("覆盖3个平台"), shared_section.index("覆盖2个平台"))
        # Heat metadata is retained but is not part of the cross-platform priority calculation.
        self.assertIn("热度 9000", shared_section)
        self.assertIn("热度 8000", shared_section)
        self.assertIn("\n【各平台独有热点】", output)

    def test_cache_status_is_disclosed(self):
        payload = {
            "status": "cache",
            "id": "weibo",
            "updatedTime": 1798185600000,
            "items": [{"title": "缓存榜单测试", "url": "https://example.com/a"}],
        }
        response = BytesIO(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        with patch("search_mcp.newsnow_hotlist.urllib.request.urlopen", return_value=response):
            output = fetch_hot_news("微博", 5)
        self.assertIn("接口缓存结果", output)

    def test_no_successful_platform_returns_clear_error(self):
        with patch("search_mcp.newsnow_hotlist._fetch_one", side_effect=RuntimeError("offline")):
            with self.assertRaisesRegex(RuntimeError, "没有获取到可用热榜数据"):
                fetch_hot_news("微博", 3)


if __name__ == "__main__":
    unittest.main()
