#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Mediastack international news API client."""

import json
import os
import urllib.error
import urllib.parse
import urllib.request
import time

API_URL = "https://api.apilayer.net/mediastack/v1/news"
DEFAULT_TIMEOUT = 15

_RECENT_ARTICLES = {}
_RECENT_ARTICLE_TTL = 1800


def _remember_article(url, article):
    now = time.time()
    expired = [
        key for key, value in _RECENT_ARTICLES.items()
        if now - value["saved_at"] > _RECENT_ARTICLE_TTL
    ]
    for key in expired:
        _RECENT_ARTICLES.pop(key, None)
    _RECENT_ARTICLES[url] = {
        "title": article.get("title", ""),
        "source": article.get("source", ""),
        "published": article.get("published_at", ""),
        "saved_at": now,
    }
    while len(_RECENT_ARTICLES) > 100:
        oldest = min(_RECENT_ARTICLES, key=lambda key: _RECENT_ARTICLES[key]["saved_at"])
        _RECENT_ARTICLES.pop(oldest, None)


def get_recent_article(url):
    """Return metadata only for an exact URL returned by a recent Mediastack search."""
    valid_url = _valid_article_url(url)
    if not valid_url:
        return None
    article = _RECENT_ARTICLES.get(valid_url)
    if not article:
        return None
    if time.time() - article["saved_at"] > _RECENT_ARTICLE_TTL:
        _RECENT_ARTICLES.pop(valid_url, None)
        return None
    return {key: value for key, value in article.items() if key != "saved_at"}


def _clean(value, max_length=500):
    return " ".join(str(value or "").split())[:max_length]


def _valid_article_url(value):
    try:
        parsed = urllib.parse.urlsplit(str(value or "").strip())
        if parsed.scheme.lower() in {"http", "https"} and parsed.hostname:
            return value.strip()
    except (TypeError, ValueError):
        pass
    return ""


def _api_error(payload, status=None):
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        code = _clean(error.get("code"), 80)
        message = _clean(error.get("message"), 240)
        known = {
            "invalid_access_key": "API Key 无效，请检查 MEDIASTACK_ACCESS_KEY。",
            "missing_access_key": "未提供 Mediastack API Key。",
            "inactive_user": "Mediastack 账户当前不可用。",
            "function_access_restricted": "当前 Mediastack 套餐不支持此接口或功能。",
            "usage_limit_reached": "Mediastack 本月 API 请求额度已用完。",
            "rate_limit_reached": "Mediastack 请求过于频繁，请稍后再试。",
        }
        if code in known:
            return known[code]
        suffix = f"（{code}）" if code else ""
        return f"Mediastack API 错误{suffix}：{message or '未提供错误说明'}"
    if status:
        return f"Mediastack HTTP {status}，接口未返回可识别的错误信息。"
    return "Mediastack 返回了无法识别的错误。"


def _read_error_body(exc):
    try:
        raw = exc.read().decode("utf-8", errors="replace")
        return json.loads(raw)
    except (AttributeError, UnicodeDecodeError, json.JSONDecodeError):
        return {}


def _format_articles(payload):
    articles = payload.get("data")
    if not isinstance(articles, list):
        raise RuntimeError(_api_error(payload))

    pagination = payload.get("pagination") or {}
    total = pagination.get("total")
    output = ["Mediastack 国际新闻"]
    if isinstance(total, int):
        output.append(f"本次返回 {len(articles)} 条；符合条件的新闻共 {total} 条。")
    if not articles:
        output.append("没有找到符合条件的新闻。")
        return "\n".join(output)

    for index, article in enumerate(articles, 1):
        if not isinstance(article, dict):
            continue
        title = _clean(article.get("title"), 300)
        if not title:
            continue
        source = _clean(article.get("source"), 100) or "未提供"
        published = _clean(article.get("published_at"), 80) or "未提供"
        country = _clean(article.get("country"), 8)
        language = _clean(article.get("language"), 8)
        author = _clean(article.get("author"), 100)
        description = _clean(article.get("description"), 260)
        url = _valid_article_url(article.get("url"))
        if url:
            _remember_article(url, article)

        output.append(f"{index}. {title}")
        output.append(f"   媒体来源：{source}；发布时间：{published}")
        if country or language:
            output.append(
                f"   国家代码：{country or '未提供'}；语言：{language or '未提供'}"
            )
        if author:
            output.append(f"   作者：{author}")
        if description:
            output.append(f"   摘要：{description}")
        if url:
            output.append(f"   原文链接：{url}")

    if len(output) == 1:
        output.append("接口返回了数据，但没有可用的新闻标题。")
    return "\n".join(output)


def fetch_mediastack_news(keywords="", countries="", languages="en",
                          categories="", sources="", limit=5):
    """Fetch and format articles from Mediastack on demand."""
    access_key = (
        os.environ.get("MEDIASTACK_ACCESS_KEY", "").strip()
        or os.environ.get("APILAYER_ACCESS_KEY", "").strip()
    )
    if not access_key:
        raise RuntimeError(
            "未配置 Mediastack API Key。请在 .env 中设置 MEDIASTACK_ACCESS_KEY。"
        )

    params = {
        "access_key": access_key,
        "sort": "published_desc",
        "limit": str(max(1, min(int(limit or 5), 10))),
        "offset": "0",
    }
    filters = {
        "keywords": keywords,
        "countries": countries,
        "languages": languages,
        "categories": categories,
        "sources": sources,
    }
    for name, value in filters.items():
        value = _clean(value, 500)
        if value:
            params[name] = value

    url = f"{API_URL}?{urllib.parse.urlencode(params)}"
    timeout = max(3, min(30, int(os.environ.get("MEDIASTACK_TIMEOUT", DEFAULT_TIMEOUT))))
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "xiaozhi-searxng-mcp/mediastack",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(_api_error(_read_error_body(exc), exc.code)) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"无法连接 Mediastack：{_clean(exc.reason, 180)}") from exc
    except (TimeoutError, OSError) as exc:
        raise RuntimeError(f"Mediastack 请求失败：{_clean(exc, 180)}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError("Mediastack 返回的内容不是合法 JSON。") from exc

    if isinstance(payload, dict) and payload.get("error"):
        raise RuntimeError(_api_error(payload))
    if not isinstance(payload, dict):
        raise RuntimeError("Mediastack 返回结构不正确。")
    return _format_articles(payload)
