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


def _normalize_title(title: str) -> str:
    """Normalize punctuation/spacing only; do not merge semantically similar headlines."""
    return re.sub(r"[\\W_]+", "", _clean(title, 300).casefold())


def _item_url(item: dict) -> str:
    url = _clean(item.get("url") or item.get("mobileUrl"), 2000)
    try:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme in {"http", "https"} and parsed.hostname:
            return url
    except ValueError:
        pass
    return ""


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
    url = _item_url(item)
    if url:
        lines.append(f"   链接：{url}")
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

    # Build a stable, source-ordered snapshot before formatting.
    source_items: dict[str, list[dict]] = {}
    title_groups: dict[str, list[tuple[str, int, dict]]] = {}
    for source_id in source_ids:
        if source_id not in results:
            continue
        selected = []
        seen_in_source = set()
        for rank, item in enumerate(results[source_id]["items"][:limit], 1):
            if not isinstance(item, dict):
                continue
            title = _clean(item.get("title"), 300)
            key = _normalize_title(title)
            if not title or not key or key in seen_in_source:
                continue
            seen_in_source.add(key)
            selected.append({"rank": rank, "item": item, "key": key})
            title_groups.setdefault(key, []).append((source_id, rank, item))
        source_items[source_id] = selected

    # Only exact normalized headline matches are grouped across different platforms.
    shared = {
        key: entries for key, entries in title_groups.items()
        if len({entry[0] for entry in entries}) > 1
    }
    output = ["NewsNow 当前热榜"]
    valid_count = sum(len(items) for items in source_items.values())

    def shared_priority(entries):
        # Compare platform coverage first, then ordinal rank positions only.
        # Heat values from different platforms are intentionally never compared.
        ranks = [rank for _, rank, _ in entries]
        source_positions = [source_ids.index(source_id) for source_id, _, _ in entries]
        return (
            -len({source_id for source_id, _, _ in entries}),
            min(ranks),
            sum(ranks) / len(ranks),
            min(source_positions),
            _normalize_title(_clean(entries[0][2].get("title"), 300)),
        )

    if shared:
        output.append("\n【多平台共同热点】（按覆盖平台数、榜单名次排序；相同标题只展示一次）")
        ordered_shared = sorted(shared.values(), key=shared_priority)
        for index, entries in enumerate(ordered_shared, 1):
            source_labels = []
            for source_id, rank, item in entries:
                label = f"{PLATFORMS[source_id]}第{rank}名"
                if results[source_id].get("status") == "cache":
                    label += "（缓存数据）"
                extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
                details = []
                info = _clean(extra.get("info"), 80)
                if info:
                    details.append(info)
                diff = extra.get("diff")
                if isinstance(diff, (int, float)) and not isinstance(diff, bool) and diff:
                    details.append(f"排名变化{diff:+g}")
                published = _timestamp(item.get("pubDate"))
                if published:
                    details.append(f"条目时间{published}")
                if details:
                    label += "（" + "；".join(details) + "）"
                if label not in source_labels:
                    source_labels.append(label)
            title = _clean(entries[0][2].get("title"), 300)
            platform_count = len({entry[0] for entry in entries})
            output.append(
                f"{index}. {title} —— 覆盖{platform_count}个平台：" + "、".join(source_labels)
            )
            url = next((_item_url(entry[2]) for entry in entries if _item_url(entry[2])), "")
            if url:
                output.append(f"   链接：{url}")

    unique_total = sum(
        1 for source_id in source_ids
        for entry in source_items.get(source_id, [])
        if entry["key"] not in shared
    )
    if unique_total and len(source_ids) > 1:
        output.append("\n【各平台独有热点】（按平台分组，平台内沿用原榜单排名）")
    elif unique_total:
        output.append("\n【热榜内容】")

    for source_id in source_ids:
        name = PLATFORMS[source_id]
        if source_id in failures:
            output.append(f"\n【{name}】暂时无法获取：{failures[source_id]}")
            continue
        result = results[source_id]
        items = [
            entry for entry in source_items.get(source_id, [])
            if entry["key"] not in shared
        ]
        if not items:
            continue
        updated = result.get("updated_time")
        status_label = "（接口缓存结果）" if result.get("status") == "cache" else ""
        header = f"\n【{name}】{status_label}"
        if updated:
            header += f"榜单更新时间：{updated}"
        output.append(header)
        for entry in items:
            formatted = _format_item(entry["item"], entry["rank"])
            if formatted:
                output.append(formatted)

    if valid_count == 0:
        details = "；".join(f"{PLATFORMS[k]}：{v}" for k, v in failures.items())
        raise RuntimeError("没有获取到可用热榜数据" + (f"（{details}）" if details else ""))
    return "\n".join(line for line in output if line).strip()

