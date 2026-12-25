#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""On-demand NewsNow hot-list client. No local database or background worker."""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from typing import Any


NEWSNOW_API_BASE = os.environ.get(
    "NEWSNOW_API_BASE", "https://newsnow.busiyi.world/api/s"
).rstrip("?&")

PLATFORMS = {
    "baidu": "百度热搜",
    "weibo": "微博热搜",
    "zhihu": "知乎热榜",
    "douyin": "抖音热点",
    "bilibili-hot-search": "哔哩哔哩热搜",
    "tieba": "百度贴吧热议",
    "toutiao": "今日头条热榜",
    "thepaper": "澎湃新闻热榜",
    "ifeng": "凤凰网热点",
    "cls-hot": "财联社热门",
    "wallstreetcn-hot": "华尔街见闻热榜",
    "36kr-renqi": "36氪人气榜",
    "ithome": "IT之家",
    "juejin": "稀土掘金",
    "sspai": "少数派",
    "hackernews": "Hacker News",
    "producthunt": "Product Hunt",
}

DEFAULT_PLATFORMS = (
    "baidu",
    "weibo",
    "zhihu",
    "douyin",
    "bilibili-hot-search",
    "tieba",
    "toutiao",
    "thepaper",
)

ALIASES = {
    "百度": "baidu", "百度热搜": "baidu",
    "微博": "weibo", "微博热搜": "weibo",
    "知乎": "zhihu", "知乎热榜": "zhihu",
    "抖音": "douyin", "抖音热榜": "douyin",
    "b站": "bilibili-hot-search", "bilibili": "bilibili-hot-search",
    "b站热搜": "bilibili-hot-search", "哔哩哔哩": "bilibili-hot-search",
    "贴吧": "tieba", "百度贴吧": "tieba",
    "头条": "toutiao", "今日头条": "toutiao",
    "澎湃": "thepaper", "澎湃新闻": "thepaper",
    "凤凰": "ifeng", "凤凰网": "ifeng",
    "财联社": "cls-hot", "华尔街见闻": "wallstreetcn-hot",
    "36氪": "36kr-renqi", "IT之家": "ithome",
    "少数派": "sspai", "掘金": "juejin",
    "hacker news": "hackernews", "product hunt": "producthunt",
}


def _clean(value: Any, max_length: int = 500) -> str:
    return " ".join(str(value or "").split())[:max_length]


def _timestamp(value: Any) -> str:
    if value is None or value == "":
        return ""
    try:
        if isinstance(value, str) and not value.strip().isdigit():
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
        number = float(value)
        if number > 1e12:
            number /= 1000.0
        if number < 1e9:
            return ""
        return datetime.fromtimestamp(number, tz=timezone.utc).astimezone(
            timezone(timedelta(hours=8))
        ).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _normalize_platforms(platform: str) -> list[str]:
    requested = _clean(platform, 300).strip()
    if not requested or requested.casefold() in {"all", "全部", "所有", "全部平台", "热搜"}:
        return list(DEFAULT_PLATFORMS)

    parts = [part.strip() for part in re.split(r"[,，、;；和及]+", requested) if part.strip()]
    resolved = []
    for part in parts:
        source_id = ALIASES.get(part.casefold(), ALIASES.get(part, part.casefold()))
        if source_id not in PLATFORMS:
            raise ValueError(
                f"暂不支持平台“{part}”。可用平台："
                + "、".join(PLATFORMS.values())
            )
        if source_id not in resolved:
            resolved.append(source_id)
    return resolved


def _fetch_one(source_id: str, timeout: float) -> dict:
    query = urllib.parse.urlencode({"id": source_id})
    url = f"{NEWSNOW_API_BASE}?{query}"
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; XiaozhiNewsNowMCP/1.0)",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"连接失败：{exc.reason}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError("接口返回的不是合法 JSON") from exc

    if not isinstance(payload, dict):
        raise RuntimeError("接口返回结构不正确")
    status = str(payload.get("status") or "").casefold()
    if status not in {"success", "cache"}:
        raise RuntimeError(_clean(payload.get("message") or payload.get("error") or status or "未知状态"))
    items = payload.get("items")
    if not isinstance(items, list):
        raise RuntimeError("接口缺少 items 列表")
    return {
        "id": source_id,
        "status": status,
        "updated_time": _timestamp(payload.get("updatedTime")),
        "items": items,
    }


def _format_item(item: dict, rank: int) -> str:
    title = _clean(item.get("title"), 300)
    if not title:
        return ""
    lines = [f"{rank}. {title}"]
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    info = _clean(extra.get("info"), 100)
    if info:
        lines.append(f"   热度/附加信息：{info}")
    diff = extra.get("diff")
    if isinstance(diff, (int, float)) and not isinstance(diff, bool) and diff:
        lines.append(f"   排名变化：{diff:+g}")
    published = _timestamp(item.get("pubDate"))
    if published:
        lines.append(f"   条目时间：{published}")
    url = _clean(item.get("url") or item.get("mobileUrl"), 2000)
    try:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme in {"http", "https"} and parsed.hostname:
            lines.append(f"   链接：{url}")
    except ValueError:
        pass
    return "\n".join(lines)


def fetch_hot_news(platform: str = "all", limit: int = 5) -> str:
    """Fetch current hot-list items on demand; nothing is persisted locally."""
    source_ids = _normalize_platforms(platform)
    limit = max(1, min(int(limit or 5), 20))
    timeout = max(3.0, min(30.0, float(os.environ.get("NEWSNOW_TIMEOUT", "12"))))

    results: dict[str, dict] = {}
    failures: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=min(8, len(source_ids))) as pool:
        futures = {pool.submit(_fetch_one, source_id, timeout): source_id for source_id in source_ids}
        for future in as_completed(futures):
            source_id = futures[future]
            try:
                results[source_id] = future.result()
            except Exception as exc:
                failures[source_id] = _clean(str(exc), 160) or type(exc).__name__

    output = ["NewsNow 当前热榜"]
    valid_count = 0
    for source_id in source_ids:
        name = PLATFORMS[source_id]
        if source_id in failures:
            output.append(f"\n【{name}】暂时无法获取：{failures[source_id]}")
            continue
        result = results[source_id]
        updated = result.get("updated_time")
        output.append(f"\n【{name}】" + (f"榜单更新时间：{updated}" if updated else ""))
        items = result["items"][:limit]
        if not items:
            output.append("暂无榜单条目")
            continue
        for rank, item in enumerate(items, 1):
            if isinstance(item, dict):
                formatted = _format_item(item, rank)
                if formatted:
                    output.append(formatted)
                    valid_count += 1

    if valid_count == 0:
        details = "；".join(f"{PLATFORMS[k]}：{v}" for k, v in failures.items())
        raise RuntimeError("没有获取到可用热榜数据" + (f"（{details}）" if details else ""))
    return "\n".join(line for line in output if line).strip()
