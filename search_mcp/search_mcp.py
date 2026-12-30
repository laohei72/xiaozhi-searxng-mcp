#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SearXNG -> 小智（xiaozhi）MCP 搜索服务
============================================================
把你的自建 SearXNG 变成 AI 助手可调用的联网搜索工具。

支持三种传输方式：
    stdio   —— 由 MCP 客户端（或小智 bridge）拉起子进程，最常用
    http    —— Streamable HTTP，监听端口，可被远程客户端直连
    sse     —— 旧版 SSE 传输（部分老客户端仍需要）

用法：
    python search_mcp.py                      # 默认 stdio
    python search_mcp.py --transport http --port 8765
    python search_mcp.py --transport sse  --port 8765
    python search_mcp.py --test "关键词"       # 自测：直接搜一次并打印

对外暴露 MCP 工具：
    web_search(query, limit, time_range, categories)  联网搜索
    search_news(topic, limit)                          新闻搜索
    get_hot_news(platform, limit)                       平台实时热榜
    search_international_news(...)                       国际媒体新闻

依赖环境变量：
    SEARXNG_URL        你的 SearXNG 地址，如 http://192.168.1.10:8080
    SEARXNG_FORMAT     json（默认）| csv | rss —— 必须与 SearXNG 侧 formats 开启项一致
    SEARXNG_ENGINES    兼容旧配置；MCP 搜索工具现在按 Google 主力/国内备用路由显式选引擎
    SEARXNG_LANGUAGE   旧版默认语言；主力与备用分别由下列语言变量控制
    SEARXNG_PRIMARY_ENGINE      普通搜索主力引擎，默认 google
    SEARXNG_NEWS_ENGINE         新闻搜索主力引擎，默认 google news
    SEARXNG_FALLBACK_ENGINES    普通搜索国内备用引擎列表
    SEARXNG_NEWS_FALLBACK_ENGINES 新闻搜索国内备用引擎列表
    SEARXNG_PRIMARY_LANGUAGE    Google 搜索语言，默认 en
    SEARXNG_FALLBACK_LANGUAGE  国内备用搜索语言，默认 zh-CN
    SEARXNG_TIMEOUT    请求超时秒，默认 12
    SEARXNG_MAX_RESULTS 单次最多返回条数上限，默认 8（省 token）
    SEARXNG_TOKEN      可选，若 SearXNG 前面挂了鉴权网关，填 Bearer token
    MCP_TRANSPORT      可选，stdio（默认）| http | sse，等价于 --transport
    MCP_HOST           可选，http/sse 监听地址，默认 0.0.0.0
    MCP_PORT           可选，http/sse 监听端口，默认 8765
"""

import os
import sys
import json
import argparse
import urllib.parse
import urllib.request
import urllib.error
from datetime import date as _date

from page_metadata import enrich_results
from firecrawl_article import fetch_firecrawl_article as _fetch_firecrawl_article
from newsnow_hotlist import fetch_hot_news as _fetch_newsnow_hot_news
from mediastack_news import (
    fetch_mediastack_news as _fetch_mediastack_news,
    get_recent_article as _get_recent_mediastack_article,
)

# ---- 兼容 mcp 1.x / 2.x ----
# 1.x: from mcp.server.fastmcp import FastMCP
# 2.x: FastMCP 改名为 MCPServer（from mcp.server.mcpserver import MCPServer）
try:
    from mcp.server.fastmcp import FastMCP as _FastMCP  # type: ignore
except ImportError:  # mcp >= 2.0
    from mcp.server.mcpserver import MCPServer as _FastMCP  # type: ignore

# ---------------- 配置 ----------------
SEARXNG_URL = os.environ.get("SEARXNG_URL", "").rstrip("/")
SEARXNG_FORMAT = os.environ.get("SEARXNG_FORMAT", "json").lower()
SEARXNG_ENGINES = os.environ.get("SEARXNG_ENGINES", "").strip()
SEARXNG_LANGUAGE = os.environ.get("SEARXNG_LANGUAGE", "").strip()
SEARXNG_TIMEOUT = float(os.environ.get("SEARXNG_TIMEOUT", "12"))
SEARXNG_MAX_RESULTS = int(os.environ.get("SEARXNG_MAX_RESULTS", "8"))
SEARXNG_TOKEN = os.environ.get("SEARXNG_TOKEN", "").strip()
GOOGLE_PRIMARY_ENGINE = os.environ.get("SEARXNG_PRIMARY_ENGINE", "google").strip() or "google"
GOOGLE_NEWS_ENGINE = os.environ.get("SEARXNG_NEWS_ENGINE", "google news").strip() or "google news"
DOMESTIC_FALLBACK_ENGINES = os.environ.get(
    "SEARXNG_FALLBACK_ENGINES", "baidu,360search,sogou,quark"
).strip()
DOMESTIC_NEWS_FALLBACK_ENGINES = os.environ.get(
    "SEARXNG_NEWS_FALLBACK_ENGINES", "baidu,sogou wechat"
).strip()
GOOGLE_LANGUAGE = os.environ.get("SEARXNG_PRIMARY_LANGUAGE", "en").strip() or "en"
FALLBACK_LANGUAGE = os.environ.get("SEARXNG_FALLBACK_LANGUAGE", "zh-CN").strip() or "zh-CN"

if not SEARXNG_URL:
    # 不直接退出，方便 --help / 导入时不崩；真正调用时才报错
    print("[warn] SEARXNG_URL 未设置，调用搜索时会失败", file=sys.stderr)

mcp = _FastMCP("searxng-search")


def _log(msg: str):
    print(f"[searxng-mcp] {msg}", file=sys.stderr, flush=True)


# ---------------- 核心：调用 SearXNG ----------------
def searxng_query(query: str, limit: int, time_range: str = "",
                  categories: str = "", engines: str = "",
                  language: str = "") -> dict:
    """请求 SearXNG，返回解析后的 JSON（或对 rss/csv 做降级处理）。"""
    if not SEARXNG_URL:
        raise RuntimeError("SEARXNG_URL 未配置")

    params = {
        "q": query,
        "format": SEARXNG_FORMAT,
        "safesearch": "0",
    }
    if limit:
        # SearXNG 的 limit 只对部分引擎生效；真正的截断由我们自己再做一次
        params["limit"] = str(limit)
    if time_range:
        params["time_range"] = time_range          # day / week / month / year
    if categories:
        params["categories"] = categories          # general, news, it, science...
    eng = engines or SEARXNG_ENGINES
    if eng:
        params["engines"] = eng
    selected_language = language or SEARXNG_LANGUAGE
    if selected_language:
        params["language"] = selected_language

    url = f"{SEARXNG_URL}/search?{urllib.parse.urlencode(params)}"
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; xiaozhi-searxng-mcp/1.0)",
        "Accept": "application/json, text/plain, */*",
    }
    if SEARXNG_TOKEN:
        headers["Authorization"] = f"Bearer {SEARXNG_TOKEN}"

    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=SEARXNG_TIMEOUT) as r:
            raw = r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", errors="replace")[:300]
        except Exception:  # noqa: BLE001
            pass
        if e.code == 403:
            raise RuntimeError(
                "SearXNG 返回 403 —— 实例未开启 JSON 输出。"
                "请在 settings.yml 的 search.formats 里加入 json 后重启 SearXNG。"
            ) from e
        raise RuntimeError(f"SearXNG HTTP {e.code}: {body}") from e
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"无法连接 SearXNG({SEARXNG_URL}): {e!r}") from e

    if SEARXNG_FORMAT == "json":
        try:
            return json.loads(raw)
        except json.JSONDecodeError as e:
            raise RuntimeError("SearXNG 返回内容不是合法 JSON，请确认 format=json 已开启") from e
    # csv / rss 降级：直接原样返回，由上层包裹
    return {"results": [], "_raw": raw}


def _engine_is_unresponsive(data: dict, engine_name: str) -> bool:
    """Return whether SearXNG explicitly reports the selected engine as unavailable."""
    target = (engine_name or "").strip().casefold()
    for item in data.get("unresponsive_engines") or []:
        if not item:
            continue
        reported = str(item[0]).strip().casefold()
        if reported == target:
            return True
    return False


def _engine_display_names(engine_list: str) -> str:
    names = {
        "baidu": "百度",
        "360search": "360搜索",
        "sogou": "搜狗",
        "quark": "夸克",
        "sogou wechat": "搜狗微信",
        "bing": "必应",
        "bing news": "必应新闻",
    }
    engines = [item.strip() for item in (engine_list or "").split(",") if item.strip()]
    return "、".join(names.get(item.casefold(), item) for item in engines) or "国内备用搜索"


def searxng_query_with_fallback(query: str, limit: int, time_range: str = "",
                                categories: str = "") -> dict:
    """Use Google first; switch to Chinese engines only when Google fails or returns no usable results."""
    is_news = categories == "news"
    primary_engine = GOOGLE_NEWS_ENGINE if is_news else GOOGLE_PRIMARY_ENGINE
    fallback_engines = (
        DOMESTIC_NEWS_FALLBACK_ENGINES if is_news else DOMESTIC_FALLBACK_ENGINES
    )
    primary_data = None
    primary_failure = ""

    try:
        primary_data = searxng_query(
            query, limit=limit, time_range=time_range, categories=categories,
            engines=primary_engine, language=GOOGLE_LANGUAGE,
        )
        primary_results = primary_data.get("results") or []
        if primary_results and not _engine_is_unresponsive(primary_data, primary_engine):
            primary_data["_search_route"] = {
                "mode": "primary",
                "engine": primary_engine,
                "label": "Google News" if is_news else "Google",
            }
            _log(f"  -> primary {primary_engine}: success results={len(primary_results)}")
            return primary_data
        primary_failure = (
            "Google 引擎报告无响应"
            if _engine_is_unresponsive(primary_data, primary_engine)
            else "Google 未返回可用结果"
        )
    except Exception as exc:  # noqa: BLE001
        primary_failure = f"Google 请求失败（{type(exc).__name__}）"

    _log(f"  -> {primary_failure}; switching to domestic fallback")
    if not fallback_engines:
        if primary_data and primary_data.get("results"):
            primary_data["_search_route"] = {
                "mode": "primary_partial",
                "engine": primary_engine,
                "label": "Google（部分结果）",
                "reason": primary_failure,
            }
            return primary_data
        raise RuntimeError(f"{primary_failure}，且未配置国内备用搜索引擎")

    try:
        # Sogou WeChat is a news-category engine; Baidu is general.
        # Do not constrain the fallback to the news category or Baidu may be filtered out.
        fallback_data = searxng_query(
            query, limit=limit, time_range=time_range,
            categories="" if is_news else categories,
            engines=fallback_engines, language=FALLBACK_LANGUAGE,
        )
    except Exception as fallback_exc:  # noqa: BLE001
        if primary_data and primary_data.get("results"):
            primary_data["_search_route"] = {
                "mode": "primary_partial",
                "engine": primary_engine,
                "label": "Google（部分结果）",
                "reason": primary_failure,
            }
            _log("  -> domestic fallback failed; returning partial Google results")
            return primary_data
        raise RuntimeError(
            f"{primary_failure}；国内备用搜索也失败（{type(fallback_exc).__name__}）"
        ) from fallback_exc

    fallback_data["_search_route"] = {
        "mode": "fallback",
        "engine": fallback_engines,
        "label": _engine_display_names(fallback_engines),
        "reason": primary_failure,
    }
    _log(
        f"  -> fallback {fallback_engines}: "
        f"results={len(fallback_data.get('results') or [])}"
    )
    return fallback_data


def _format_source_label(url: str) -> str:
    """只标注可从结果 URL 确认的页面网站；不猜测原始媒体。"""
    try:
        domain = (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        domain = ""
    if domain.startswith("www."):
        domain = domain[4:]
    if not domain:
        return "页面网站：无法识别；原始媒体：未确认"

    aggregators = {
        "msn.com",
        "news.yahoo.com",
        "news.google.com",
        "apple.news",
    }
    if any(domain == item or domain.endswith("." + item) for item in aggregators):
        return f"页面平台：{domain}（新闻聚合/分发平台）；原始媒体：未确认"
    return f"页面网站：{domain}；原始媒体：未单独核实"


_MEDIA_ALIASES = (
    ("路透社", ("路透社", "Reuters")),
    ("美联社", ("美联社", "Associated Press", "AP News")),
    ("法新社", ("法新社", "Agence France-Presse", "AFP")),
    ("彭博社", ("彭博社", "Bloomberg")),
    ("新华社", ("新华社", "Xinhua")),
    ("BBC", ("BBC",)),
    ("CNN", ("CNN",)),
    ("卫报", ("卫报", "The Guardian")),
    ("纽约时报", ("纽约时报", "The New York Times")),
    ("华尔街日报", ("华尔街日报", "The Wall Street Journal")),
    ("金融时报", ("金融时报", "Financial Times")),
    ("半岛电视台", ("半岛电视台", "Al Jazeera")),
)

def _identify_source_attribution(title: str, snippet: str) -> dict:
    """Identify explicit source/republishing phrases; never infer from a mere mention."""
    import re
    text = " ".join((title or "", snippet or ""))
    for display_name, aliases in _MEDIA_ALIASES:
        for alias in aliases:
            escaped = re.escape(alias)
            republished_patterns = (
                rf"(?:来源|稿源|稿件来源|文章来源|原始来源|转载自|转自)\s*[:：]?\s*{escaped}",
                rf"(?:via|republished\s+from|reprinted\s+from|originally\s+published\s+by|source)\s*[:：]?\s*{escaped}",
                rf"{escaped}\s*[（(]\s*via\s+[a-z0-9.-]+",
                rf"{escaped}\s+via\s+[a-z0-9.-]+",
            )
            if any(re.search(pattern, text, re.IGNORECASE) for pattern in republished_patterns):
                return {"media": display_name, "relation": "republished"}
            cited_patterns = (
                rf"(?:据|援引|引述|引用)\s*{escaped}",
                rf"(?:according\s+to|as\s+reported\s+by)\s+{escaped}",
            )
            if any(re.search(pattern, text, re.IGNORECASE) for pattern in cited_patterns):
                return {"media": display_name, "relation": "cited"}
    return {}

def _format_published_date(value) -> str:
    """仅接受明确的 YYYY-MM-DD 日期，避免把相对时间或抓取时间当发布时间。"""
    if not isinstance(value, str):
        return ""
    candidate = value.strip()[:10]
    try:
        return _date.fromisoformat(candidate).isoformat()
    except ValueError:
        return ""


def _format_page_datetime(value) -> str:
    """保留网页声明的 ISO 日期/时间及其时区；不接受相对时间。"""
    if not isinstance(value, str):
        return ""
    candidate = value.strip()
    if not candidate:
        return ""
    try:
        if len(candidate) == 10:
            return _date.fromisoformat(candidate).isoformat()
        from datetime import datetime
        normalized = candidate[:-1] + "+00:00" if candidate.endswith(("Z", "z")) else candidate
        parsed = datetime.fromisoformat(normalized)
        return parsed.isoformat(timespec="seconds")
    except ValueError:
        return ""


def _normalize_article_url(value: str) -> str:
    """Normalize an article/canonical URL without discarding meaningful query parameters."""
    try:
        parsed = urllib.parse.urlsplit((value or "").strip())
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            return ""
        host = parsed.hostname.lower().rstrip(".")
        if host.startswith("www."):
            host = host[4:]
        port = parsed.port
        if port and not ((parsed.scheme.lower() == "http" and port == 80)
                         or (parsed.scheme.lower() == "https" and port == 443)):
            host = f"{host}:{port}"
        ignored = {"fbclid", "gclid", "dclid", "mc_cid", "mc_eid"}
        query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        query = [(k, v) for k, v in query
                 if k.lower() not in ignored and not k.lower().startswith("utm_")]
        query.sort()
        path = parsed.path or "/"
        if path != "/":
            path = path.rstrip("/")
        return urllib.parse.urlunsplit((
            parsed.scheme.lower(), host, path,
            urllib.parse.urlencode(query, doseq=True), ""
        ))
    except (TypeError, ValueError):
        return ""


def _normalize_article_title(value: str) -> str:
    """Normalize punctuation/spacing only; preserve all meaningful title words."""
    import unicodedata
    import re
    normalized = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return "".join(ch for ch in normalized if ch.isalnum())


def _article_day(result: dict, metadata: dict) -> str:
    """Return a real publication day, preferring page-declared metadata."""
    page_value = _format_page_datetime(metadata.get("published"))
    if page_value:
        return page_value[:10]
    return _format_published_date(result.get("publishedDate"))


def _article_author(metadata: dict) -> str:
    import unicodedata
    return unicodedata.normalize("NFKC", str(metadata.get("author") or "")).casefold().strip()


def _same_syndicated_article(left: dict, right: dict,
                             left_meta: dict, right_meta: dict) -> bool:
    """Only merge cross-site copies with explicit, matching attribution and date evidence."""
    from difflib import SequenceMatcher

    left_attr = _identify_source_attribution(
        left.get("title", ""), left.get("content") or left.get("snippet", "")
    )
    right_attr = _identify_source_attribution(
        right.get("title", ""), right.get("content") or right.get("snippet", "")
    )
    if (left_attr.get("relation") != "republished"
            or right_attr.get("relation") != "republished"
            or left_attr.get("media") != right_attr.get("media")):
        return False

    left_title = _normalize_article_title(left.get("title", ""))
    right_title = _normalize_article_title(right.get("title", ""))
    if not left_title or not right_title:
        return False

    left_day = _article_day(left, left_meta)
    right_day = _article_day(right, right_meta)
    if not left_day or left_day != right_day:
        return False

    left_author = _article_author(left_meta)
    right_author = _article_author(right_meta)
    if left_author and right_author and left_author != right_author:
        return False

    if left_title == right_title:
        return True

    # Fuzzy title matching is allowed only with matching, non-empty author evidence.
    return bool(
        left_author and right_author and left_author == right_author
        and SequenceMatcher(None, left_title, right_title).ratio() >= 0.97
    )


def _deduplicate_news_results(results: list, page_metadata: dict = None) -> list:
    """Group only high-confidence copies; retain every member's source/date/URL."""
    page_metadata = page_metadata or {}
    groups = []
    for index, result in enumerate(results):
        url = result.get("url") or ""
        if not url:
            continue
        metadata = page_metadata.get(index, {}) or {}
        canonical = _normalize_article_url(metadata.get("canonical", ""))
        normalized_url = _normalize_article_url(url)
        identity = canonical or normalized_url
        match = None

        for group in groups:
            primary_index = group["primary_index"]
            primary = results[primary_index]
            primary_meta = page_metadata.get(primary_index, {}) or {}
            primary_canonical = _normalize_article_url(primary_meta.get("canonical", ""))
            primary_identity = primary_canonical or _normalize_article_url(primary.get("url", ""))

            # An identical canonical/page URL is the strongest available identity signal.
            if identity and identity == primary_identity:
                match = group
                group["reason"] = "规范化 canonical URL 相同"
                break

            # Cross-domain syndication requires explicit attribution plus matching article evidence.
            if _same_syndicated_article(primary, result, primary_meta, metadata):
                match = group
                group["reason"] = "明确转载媒体、标题和发布日期匹配"
                break

        if match:
            match["member_indices"].append(index)
        else:
            groups.append({
                "primary_index": index,
                "member_indices": [index],
                "reason": "",
            })
    return groups


def _fmt_results(data: dict, limit: int, page_metadata: dict = None,
                 news_groups: list = None) -> str:
    """把 SearXNG 结果整理成给 LLM 的紧凑文本（越短越省 token、越快）。"""
    out_lines = []

    # 1) instant answers / infobox：高价值，放最前
    for ans in (data.get("answers") or [])[:2]:
        if isinstance(ans, dict):
            out_lines.append(f"【直接答案】{ans.get('answer') or ans.get('content') or ans}")
        else:
            out_lines.append(f"【直接答案】{ans}")
    for box in (data.get("infoboxes") or [])[:1]:
        content = box.get("content") or ""
        if content:
            out_lines.append(f"【资料】{box.get('infobox', '')} {content}".strip())

    # 2) 实际搜索引擎及主备切换状态
    route = data.get("_search_route") or {}
    if route:
        out_lines.append(f"【搜索引擎】{route.get('label') or route.get('engine') or '未知'}")
        if route.get("mode") == "fallback":
            out_lines.append(
                f"【主备切换】Google 不可用，已切换国内备用引擎（{route.get('reason', '主力引擎无可用结果')}）"
            )
        elif route.get("mode") == "primary_partial":
            out_lines.append("【主备状态】Google 部分响应；国内备用不可用，以下为已取得的 Google 结果")

    # 3) 常规结果
    results = data.get("results") or []
    if not results:
        if data.get("_raw"):
            return "\n".join(out_lines + [data["_raw"][:1500]])
        return "\n".join(out_lines + ["没有找到相关结果。"])

    seen = set()
    count = 0
    groups = news_groups if news_groups is not None else [
        {"primary_index": i, "member_indices": [i], "reason": ""}
        for i, item in enumerate(results) if item.get("url")
    ]
    for group in groups:
        result_index = group["primary_index"]
        r = results[result_index]
        url = r.get("url", "")
        if not url or url in seen:
            continue
        seen.add(url)
        title = (r.get("title") or "").strip()
        snippet = (r.get("content") or r.get("snippet") or "").strip()
        published = _format_published_date(r.get("publishedDate"))
        source_label = _format_source_label(url)
        date_label = f"发布时间：{published}" if published else "发布时间：未提供可确认日期"
        attribution = _identify_source_attribution(title, snippet)
        attribution_line = ""
        if attribution.get("relation") == "republished":
            attribution_line = (
                f"\n   原始媒体线索：{attribution['media']}（搜索结果明确标注来源/转载，尚未独立核实）"
            )
        elif attribution.get("relation") == "cited":
            attribution_line = (
                f"\n   引用媒体：{attribution['media']}（仅表示内容引用，不代表转载该媒体报道）"
            )
        metadata = (page_metadata or {}).get(result_index, {})
        metadata_lines = []
        fetch_status = metadata.get("fetch_status", "")
        http_status = metadata.get("http_status")
        if fetch_status == "blocked":
            suffix = f"（HTTP {http_status}）" if http_status else ""
            metadata_lines.append(f"网页抓取状态：访问验证或反自动化拦截{suffix}，未取得文章元数据")
        elif fetch_status == "http_error":
            suffix = f"（HTTP {http_status}）" if http_status else ""
            metadata_lines.append(f"网页抓取状态：HTTP 请求失败{suffix}")
        elif fetch_status == "unsupported":
            metadata_lines.append("网页抓取状态：返回非 HTML 内容，未提取文章元数据")
        elif fetch_status == "metadata_unavailable":
            metadata_lines.append("网页抓取状态：已获取网页，但未识别到文章元数据（可能是验证页、动态页面或页面未提供结构化数据）")
        elif fetch_status == "timeout":
            metadata_lines.append("网页抓取状态：抓取超时，未取得文章元数据")
        elif fetch_status == "error":
            metadata_lines.append("网页抓取状态：抓取失败，未取得文章元数据")
        if metadata.get("publisher"):
            metadata_lines.append(
                f"网页声明发布者：{metadata['publisher']}（网页元数据，未独立核实）"
            )
        if metadata.get("publisher_url"):
            metadata_lines.append(
                f"网页声明发布者链接：{metadata['publisher_url']}（网页元数据，未独立核实）"
            )
        if metadata.get("site_name"):
            metadata_lines.append(f"网页声明站点名称：{metadata['site_name']}（网页元数据）")
        page_published = _format_page_datetime(metadata.get("published"))
        page_modified = _format_page_datetime(metadata.get("modified"))
        if page_published:
            metadata_lines.append(f"网页声明发布时间：{page_published}")
        if page_modified:
            metadata_lines.append(f"网页声明更新时间：{page_modified}")
        metadata_text = "".join(f"\n   {item}" for item in metadata_lines)
        out_lines.append(
            f"{count + 1}. {title}\n   {source_label}\n   {date_label}"
            f"{metadata_text}{attribution_line}\n   {snippet}\n   {url}"
        )

        # A deduplicated group remains auditable: show every additional page,
        # its own publication date and explicit attribution instead of discarding it.
        extra_indices = group.get("member_indices", [result_index])[1:]
        if extra_indices:
            out_lines.append(
                f"   同篇报道的其他页面版本（归并依据：{group.get('reason') or '高置信匹配'}）："
            )
            for extra_index in extra_indices:
                extra = results[extra_index]
                extra_url = extra.get("url") or ""
                extra_meta = (page_metadata or {}).get(extra_index, {}) or {}
                extra_published = (
                    _format_page_datetime(extra_meta.get("published"))
                    or _format_published_date(extra.get("publishedDate"))
                    or "未提供可确认日期"
                )
                extra_host = urllib.parse.urlsplit(extra_url).hostname or "无法识别"
                extra_attr = _identify_source_attribution(
                    extra.get("title", ""),
                    extra.get("content") or extra.get("snippet", "")
                )
                extra_source = (
                    f"；原始媒体线索：{extra_attr['media']}（明确转载线索，未独立核实）"
                    if extra_attr.get("relation") == "republished" else ""
                )
                out_lines.append(
                    f"   - 页面网站：{extra_host}；发布时间：{extra_published}"
                    f"{extra_source}；链接：{extra_url}"
                )
        count += 1
        if count >= limit:
            break

    # 3) 引擎健康提示（哪些引擎没返回，便于排查）
    unresponsive = data.get("unresponsive_engines") or []
    if unresponsive:
        names = ",".join(str(x[0]) for x in unresponsive if x)[:120]
        out_lines.append(f"\n[注意：以下引擎无响应 {names}]")

    return "\n".join(out_lines) if out_lines else "没有找到相关结果。"


# ---------------- MCP 工具 ----------------
@mcp.tool()
def web_search(query: str, limit: int = 5,
               time_range: str = "", categories: str = "") -> str:
    """联网搜索互联网上的实时信息。

    当用户询问以下类型问题时**必须调用本工具**后再回答，禁止凭记忆编造：
    - 新闻、时事、热点事件
    - 天气、气温
    - 股价、汇率、加密货币价格
    - 比赛结果、赛事比分
    - 最新发布的产品、版本、政策
    - 任何你知识截止日期之后发生的事
    - 用户明确说「搜一下 / 查一下 / 帮我找」的内容

    Args:
        query: 搜索关键词。用简洁自然语言。涉及国际人物/国际新闻且用户未指定中文媒体时，优先传入英文关键词，以便 Google 优先检索英文原始媒体；其他中文本地话题仍使用中文关键词。
        limit: 返回结果条数，1-8，默认 5。问题简单就 3，需要多方对比就 8。
        time_range: 时间范围过滤，可选值：day（一天内）、week、month、year。
                    问「今天的新闻」「最近」时填 day 或 week，可显著提升时效性。
        categories: 搜索分类，可选值：general、news、it、science、images。
                    问新闻类填 news，技术类填 it。
    """
    limit = max(1, min(int(limit or 5), SEARXNG_MAX_RESULTS))
    _log(f"search: q={query!r} limit={limit} time_range={time_range!r} cat={categories!r}")
    try:
        data = searxng_query_with_fallback(
            query, limit=limit, time_range=time_range, categories=categories
        )
        text = _fmt_results(data, limit)
        _log(f"  -> {len(text)} chars, {len(data.get('results') or [])} raw results")
        return text
    except Exception as e:  # noqa: BLE001
        _log(f"  !! error: {e!r}")
        # 返回明确错误，让模型如实告知用户「暂时查不到」，而不是幻觉
        return f"搜索失败：{e}"


@mcp.tool()
def search_news(topic: str, limit: int = 5) -> str:
    """搜索最新新闻。适合「今天有什么新闻」「XX 最近怎么样了」这类问题。

    国际新闻默认优先检索英文原始媒体。涉及国际人物（如 Elon Musk）时，若用户未指定中文媒体，优先将 topic 组织为英文关键词；小智再用中文向用户播报。用户明确要求国内媒体时仍使用中文关键词。

    Args:
        topic: 新闻主题关键词；国际新闻优先英文关键词，国内话题使用中文关键词。
        limit: 返回条数，1-8，默认 5。
    """
    limit = max(1, min(int(limit or 5), SEARXNG_MAX_RESULTS))
    _log(f"news: topic={topic!r} limit={limit}")
    try:
        data = searxng_query_with_fallback(
            topic, limit=limit, categories="news", time_range="week"
        )
        news_results = data.get("results") or []
        page_metadata = enrich_results(news_results, max_pages=3)
        for index, metadata in sorted(page_metadata.items()):
            result_url = (news_results[index].get("url") or "")
            result_host = urllib.parse.urlsplit(result_url).hostname or "unknown"
            _log(
                f"  -> page[{index}] host={result_host} "
                f"status={metadata.get('fetch_status', 'unknown')} "
                f"published={'yes' if metadata.get('published') else 'no'} "
                f"modified={'yes' if metadata.get('modified') else 'no'}"
            )
        _log(f"  -> fetched page metadata for {len(page_metadata)} result(s)")
        news_groups = _deduplicate_news_results(news_results, page_metadata)
        duplicate_count = sum(len(group["member_indices"]) - 1 for group in news_groups)
        _log(
            f"  -> dedup groups={len(news_groups)} "
            f"merged_copies={duplicate_count} "
            f"raw_results={len(news_results)}"
        )
        return _fmt_results(
            data, limit, page_metadata=page_metadata, news_groups=news_groups
        )
    except Exception as e:  # noqa: BLE001
        _log(f"  !! error: {e!r}")
        return f"新闻搜索失败：{e}"



@mcp.tool()
def get_hot_news(platform: str = "all", limit: int = 5) -> str:
    """获取 NewsNow 提供的各平台当前热榜，按需实时查询，不保存本地历史。

    返回结果已按播报顺序整理：先列多平台共同热点（按覆盖平台数、榜单名次排序），
    再列各平台独有热点。不同平台的热度数值不可直接比较。
    用户询问微博热搜、百度热搜、知乎热榜、抖音热点、B站热搜、
    今日头条热榜或「现在有哪些热点」时调用本工具。
    普通新闻检索、事件背景和新闻全文搜索仍使用 web_search / search_news。

    Args:
        platform: 平台名称或 ID；支持中文名称、NewsNow 平台 ID。
                  多个平台用逗号分隔；all/全部表示默认国内综合热榜。
        limit: 每个平台返回条数，1-20，默认 5。
    """
    limit = max(1, min(int(limit or 5), 20))
    _log(f"hot_news: platform={platform!r} limit={limit}")
    try:
        result = _fetch_newsnow_hot_news(platform=platform, limit=limit)
        _log(f"  -> hot-list response chars={len(result)}")
        return result
    except Exception as exc:  # noqa: BLE001
        _log(f"  !! hot-list error: {exc!r}")
        return f"热榜查询失败：{exc}"



@mcp.tool()
def search_international_news(keywords: str = "", countries: str = "",
                              languages: str = "en", categories: str = "",
                              sources: str = "", limit: int = 5) -> str:
    """从 Mediastack 查询国际媒体新闻，按发布时间倒序返回。

    用户询问国际新闻、海外媒体报道，或明确要求按国家/语言/媒体筛选新闻时调用。
    不传关键词时获取最新新闻；默认英语，可指定 en、fr、de、zh 等语言。
    这与 NewsNow 热榜不同：本工具返回新闻文章，不返回平台热搜榜。

    Args:
        keywords: 新闻关键词；国际事件建议使用英文关键词。可留空获取最新新闻。
        countries: 国家代码，逗号分隔，如 us,gb,fr,de；留空表示不限国家。
        languages: 语言代码，逗号分隔，如 en、fr、de、zh；默认 en。
        categories: 新闻类别，逗号分隔，如 business、technology、politics、science。
        sources: Mediastack 来源 ID，逗号分隔；可通过来源查询接口确认 ID。
        limit: 返回条数，1-10，默认 5。
    """
    limit = max(1, min(int(limit or 5), 10))
    _log(
        f"international_news: keywords={keywords!r} countries={countries!r} "
        f"languages={languages!r} categories={categories!r} limit={limit}"
    )
    try:
        result = _fetch_mediastack_news(
            keywords=keywords,
            countries=countries,
            languages=languages,
            categories=categories,
            sources=sources,
            limit=limit,
        )
        _log(f"  -> Mediastack response chars={len(result)}")
        return result
    except Exception as exc:  # noqa: BLE001
        _log(f"  !! Mediastack error: {type(exc).__name__}: {exc}")
        return f"国际新闻查询失败：{exc}"


@mcp.tool()
def get_international_news_article(url: str, max_chars: int = 12000) -> str:
    """读取最近一次国际新闻搜索结果中的原文正文。

    用户追问某条国际新闻的具体内容、详细经过或要求展开讲述时调用。
    必须使用 search_international_news 最近返回的原文链接，不得自行猜测 URL。
    只提取公开可访问的网页正文；遇到付费墙、访问验证或提取失败时如实返回，
    不绕过限制，也不得根据标题或摘要补写正文。

    Args:
        url: search_international_news 返回的原文链接。
        max_chars: 正文最大字符数，1000-16000，默认 12000。
    """
    article = _get_recent_mediastack_article(url)
    if not article:
        return "无法读取：该链接不是本进程最近30分钟内国际新闻搜索返回的链接。请先重新搜索该新闻。"
    max_chars = max(1000, min(int(max_chars or 12000), 16000))
    _log(f"international_article: source={article.get('source', '')!r} max_chars={max_chars}")
    result = _fetch_firecrawl_article(url, max_chars=max_chars)
    status = result.get("fetch_status")
    if status != "success":
        messages = {
            "not_configured": "未配置 FIRECRAWL_API_KEY。",
            "unsafe_url": "原文链接未通过公网地址安全预检。",
            "blocked": "原文网站拒绝访问或要求验证，未尝试绕过限制。",
            "timeout": "Firecrawl 抓取超时。",
            "too_large": "Firecrawl 返回内容超过安全读取大小限制。",
            "content_unavailable": "网页已访问，但未能提取出足够的新闻正文。",
            "api_auth_error": "Firecrawl API Key 无效或无权调用。",
            "quota_exceeded": "Firecrawl API 额度不足。",
            "rate_limited": "Firecrawl 请求过于频繁，请稍后再试。",
            "api_error": "Firecrawl API 返回 HTTP 错误。",
            "service_unavailable": "暂时无法连接 Firecrawl 服务。",
            "invalid_response": "Firecrawl 返回内容无法解析。",
            "scrape_failed": "Firecrawl 未能抓取该网页。",
        }
        reason = messages.get(status, "原文获取失败。")
        _log(f"  -> article fetch status={status}")
        return (
            f"无法获取新闻正文：{reason}\n"
            f"新闻标题：{article.get('title', '未提供')}\n"
            f"媒体来源：{article.get('source', '未提供')}\n"
            f"原文链接：{url}\n"
            "请勿根据标题或摘要推测正文内容。"
        )

    lines = [
        "国际新闻原文正文（从公开网页提取）",
        f"搜索结果标题：{article.get('title', '未提供')}",
        f"网页标题：{result.get('title') or '未提供'}",
        f"媒体来源：{article.get('source', '未提供')}",
        f"网页声明作者：{result.get('author') or '未提供'}",
        f"网页声明发布时间：{result.get('published') or article.get('published') or '未提供'}",
        f"原文链接：{result.get('final_url') or url}",
        "",
        result["text"],
    ]
    if result.get("truncated"):
        lines.extend(["", f"正文较长，已截取前 {max_chars} 个字符。"])
    _log(
        f"  -> article extraction success chars={len(result['text'])} "
        f"truncated={bool(result.get('truncated'))}"
    )
    return "\n".join(lines)



def _run_server(transport: str, host: str, port: int):
    """按传输方式启动 MCP 服务，兼容 mcp SDK 1.x / 2.x。

    关键差异（实测）：
      - 1.x FastMCP：监听地址通过 mcp.settings.host / mcp.settings.port 设置
      - 2.x MCPServer：settings 里【没有】host/port，
                      而是 mcp.run(transport, host=..., port=...) 透传下去
    这里统一用「优先给 run() 传参、失败再退回 settings」的方式，两边都能跑。
    """
    import inspect

    transport = (transport or "stdio").lower()
    if transport not in ("stdio", "http", "sse"):
        _log(f"未知传输方式 {transport!r}，回退到 stdio")
        transport = "stdio"

    if transport == "stdio":
        _log("以 stdio 传输启动（等待客户端连接）")
        mcp.run(transport="stdio")
        return

    # 统一映射到 SDK 认识的名字
    sdk_transport = "streamable-http" if transport == "http" else "sse"
    path = "/mcp" if transport == "http" else "/sse"
    _log(f"以 {transport} 传输启动：http://{host}:{port}{path}")

    # ① 先试：给 run() 传 host/port（2.x 走这条）
    try:
        sig = inspect.signature(mcp.run)
        params = sig.parameters
        # run(transport, **kwargs) —— kwargs 会透传给底层实现
        accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD
                             for p in params.values())
        if accepts_kwargs or "host" in params:
            mcp.run(transport=sdk_transport, host=host, port=port)
            return
    except (TypeError, ValueError) as e:
        _log(f"run(host=,port=) 不适用（{type(e).__name__}），改用 settings 方式")

    # ② 退回：1.x 的 mcp.settings
    try:
        st = getattr(mcp, "settings", None)
        if st is not None and hasattr(st, "host"):
            st.host = host
            st.port = port
    except Exception as e:  # noqa: BLE001
        _log(f"设置 settings 失败：{e!r}")

    mcp.run(transport=sdk_transport)


def _selftest(q):
    try:
        data = searxng_query_with_fallback(q, limit=5)
        return _fmt_results(data, 5)
    except Exception as e:  # noqa: BLE001
        return f"失败: {e}"


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="SearXNG MCP 搜索服务")
    ap.add_argument("--transport", choices=["stdio", "http", "sse"],
                    default=os.environ.get("MCP_TRANSPORT", "stdio"),
                    help="传输方式，默认 stdio（也可用环境变量 MCP_TRANSPORT）")
    ap.add_argument("--host", default=os.environ.get("MCP_HOST", "0.0.0.0"),
                    help="http/sse 监听地址，默认 0.0.0.0")
    ap.add_argument("--port", type=int, default=int(os.environ.get("MCP_PORT", "8765")),
                    help="http/sse 监听端口，默认 8765")
    ap.add_argument("--test", metavar="QUERY", help="自测：直接搜一次并打印结果")
    ap.add_argument("--news", metavar="TOPIC", help="自测：新闻搜索")
    args = ap.parse_args()

    if args.test:
        print(_selftest(args.test))
    elif args.news:
        print(search_news(args.news))
    else:
        _run_server(args.transport, args.host, args.port)
