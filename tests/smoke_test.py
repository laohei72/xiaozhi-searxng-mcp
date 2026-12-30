#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
冒烟测试 —— 不需要真实 SearXNG 即可运行。

覆盖：
  1. 模块可导入、MCP 工具正确注册
  2. 结果格式化：URL 去重、网站/聚合平台标注、明确日期、直答提取、引擎健康提示
  3. 错误降级：SearXNG 不可达时返回中文错误串，而非抛异常
  4. 配置一致性：mcp_config.json 不硬编码 SEARXNG_URL（否则会覆盖环境变量）
  5. 桥接导入契约：bridge.py 用的 importer 路径必须存在于 xiaozhi_mcp 包

用法：python tests/smoke_test.py
"""

import ast
import asyncio
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
MODULE_PATH = os.path.join(ROOT, "search_mcp", "search_mcp.py")
PAGE_METADATA_PATH = os.path.join(ROOT, "search_mcp", "page_metadata.py")
CONFIG_PATH = os.path.join(ROOT, "mcp_config.json")
BRIDGE_PATH = os.path.join(ROOT, "bridge.py")


def load_module():
    """按文件路径加载模块 —— 不依赖 sys.path 与包结构，跨平台稳定。"""
    module_dir = os.path.dirname(MODULE_PATH)
    if module_dir not in sys.path:
        sys.path.insert(0, module_dir)
    spec = importlib.util.spec_from_file_location("search_mcp_service", MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main():
    assert os.path.exists(MODULE_PATH), f"找不到模块: {MODULE_PATH}"
    s = load_module()
    print("[1/10] 模块导入成功")

    # ---- 工具注册 ----
    tools = asyncio.run(s.mcp.list_tools())
    names = sorted(t.name for t in tools)
    print("     已注册工具:", names)
    assert "web_search" in names, f"缺少 web_search，实际: {names}"
    assert "search_news" in names, f"缺少 search_news，实际: {names}"
    assert "search_international_news" in names, f"缺少 search_international_news，实际: {names}"
    assert "get_international_news_article" in names, f"缺少 get_international_news_article，实际: {names}"
    print("[2/10] 工具注册正确")

    # ---- Google 主力与国内备用路由 ----
    from unittest.mock import patch
    google_calls = []
    def google_ok(query, **kwargs):
        google_calls.append(kwargs)
        return {"results": [{"url": "https://www.reuters.com/example", "title": "Google result"}]}
    with patch.object(s, "searxng_query", side_effect=google_ok):
        google_data = s.searxng_query_with_fallback("Musk news", limit=3)
    assert len(google_calls) == 1, google_calls
    assert google_calls[0]["engines"] == "google", google_calls
    assert google_calls[0]["language"] == "en", google_calls
    assert google_data["_search_route"]["mode"] == "primary", google_data
    assert "Google" in s._fmt_results(google_data, 3), "Google 主力来源标记缺失"

    fallback_calls = []
    def google_timeout_then_fallback(query, **kwargs):
        fallback_calls.append(kwargs)
        if kwargs["engines"] == "google":
            return {"results": [], "unresponsive_engines": [["google", "timeout"]]}
        return {"results": [{"url": "https://news.baidu.com/example", "title": "国内备用结果"}]}
    with patch.object(s, "searxng_query", side_effect=google_timeout_then_fallback):
        fallback_data = s.searxng_query_with_fallback("Musk news", limit=3)
    assert [call["engines"] for call in fallback_calls] == [
        "google", "baidu,360search,sogou,quark"
    ], fallback_calls
    assert fallback_calls[1]["language"] == "zh-CN", fallback_calls
    assert fallback_data["_search_route"]["mode"] == "fallback", fallback_data
    fallback_text = s._fmt_results(fallback_data, 3)
    assert "国内备用" in fallback_text and "Google 不可用" in fallback_text, fallback_text

    news_calls = []
    def google_news_fallback(query, **kwargs):
        news_calls.append(kwargs)
        if kwargs["engines"] == "google news":
            raise TimeoutError("simulated Google News timeout")
        return {"results": [{"url": "https://news.example.cn/item", "title": "国内新闻"}]}
    with patch.object(s, "searxng_query", side_effect=google_news_fallback):
        news_data = s.searxng_query_with_fallback(
            "Elon Musk", limit=5, categories="news", time_range="week"
        )
    assert [call["engines"] for call in news_calls] == [
        "google news", "baidu,sogou wechat"
    ], news_calls
    assert news_calls[0]["language"] == "en", news_calls
    assert news_calls[1]["language"] == "zh-CN", news_calls
    assert news_calls[1]["categories"] == "", news_calls
    assert news_data["_search_route"]["mode"] == "fallback", news_data
    print("[3/10] Google / Google News 主力路由及国内备用切换正确")

    # ---- 结果格式化 ----
    sample = {
        "results": [
            {"url": "https://www.a.com/1", "title": "T1", "content": "C1",
             "engine": "baidu", "engines": ["baidu", "bing"],
             "publishedDate": "2026-10-11T09:00:00"},
            {"url": "https://www.a.com/1", "title": "重复URL", "content": "C2",
             "engine": "ddg"},
            {"url": "https://a.com/2", "title": "T2", "content": "C3",
             "engine": "bing", "publishedDate": "not-a-date"},
            {"url": "https://www.msn.com/news/article", "title": "T3",
             "content": "C4", "publishedDate": "not-a-date"},
        ],
        "answers": [{"answer": "直答内容 42"}],
        "unresponsive_engines": [["google", "timeout"]],
    }
    out = s._fmt_results(sample, limit=5, page_metadata={0: {
        "publisher": "Example News",
        "site_name": "Example Site",
        "published": "2026-10-12T08:30:00+08:00",
        "modified": "2026-10-13T09:00:00+08:00",
    }})
    assert out.count("https://www.a.com/1") == 1, "URL 去重失败"
    assert "直接答案" in out, "instant answer 未提取"
    assert "页面网站：a.com" in out, "普通网站域名标注缺失"
    assert "发布时间：2026-10-11" in out, "明确发布日期未提取"
    assert "页面平台：msn.com" in out, "MSN 聚合平台标注缺失"
    assert "原始媒体：未确认" in out, "聚合平台原始媒体状态缺失"
    assert "发布时间：未提供可确认日期" in out, "无效日期未安全降级"
    assert "网页声明发布者：Example News（网页元数据，未独立核实）" in out, "网页发布者标注缺失"
    assert "网页声明站点名称：Example Site（网页元数据）" in out, "Open Graph 站点名称标注缺失"
    assert "网页声明发布时间：2026-10-12T08:30:00+08:00" in out, "网页声明发布时间或时区丢失"
    assert "网页声明更新时间：2026-10-13T09:00:00+08:00" in out, "网页声明更新时间或时区丢失"
    blocked_out = s._fmt_results(sample, limit=5, page_metadata={0: {
        "fetch_status": "blocked", "http_status": 403,
    }})
    assert "访问验证或反自动化拦截（HTTP 403）" in blocked_out, blocked_out
    timeout_out = s._fmt_results(sample, limit=5, page_metadata={0: {
        "fetch_status": "timeout",
    }})
    assert "网页抓取状态：抓取超时" in timeout_out, timeout_out
    assert "网页声明发布者：" not in blocked_out, "访问验证页面不能冒充文章发布者"
    sparse_out = s._fmt_results(sample, limit=5, page_metadata={0: {
        "fetch_status": "metadata_unavailable",
    }})
    assert "已获取网页，但未识别到文章元数据" in sparse_out, sparse_out
    assert "baidu/bing" not in out, "不应把多引擎命中显示为可信度信号"
    assert "无响应" in out, "引擎健康提示缺失"
    print("[4/10] 新闻搜索结果格式化正确")
    # ---- 新闻原始媒体归属：只识别明确来源/转载标记，不把普通提及当转载 ----
    assert s._identify_source_attribution("", "来源：路透社（via 8world）") == {
        "media": "路透社", "relation": "republished"
    }
    assert s._identify_source_attribution("转载自 Reuters", "") == {
        "media": "路透社", "relation": "republished"
    }
    assert s._identify_source_attribution("", "Reuters via 8world") == {
        "media": "路透社", "relation": "republished"
    }
    assert s._identify_source_attribution("", "据路透社报道，双方发表声明") == {
        "media": "路透社", "relation": "cited"
    }
    assert s._identify_source_attribution("路透社报道了最新进展", "双方回应") == {}, "普通媒体名称提及不能被误判为转载来源"
    attribution_sample = {"results": [{
        "url": "https://www.8world.com/example",
        "title": "俄乌展开首轮圣诞假期停火",
        "content": "来源：路透社（via 8world）"
    }]}
    attribution_out = s._fmt_results(attribution_sample, limit=1)
    assert "原始媒体线索：路透社" in attribution_out, attribution_out
    cited_sample = {"results": [{
        "url": "https://news.example/article",
        "title": "相关报道",
        "content": "据路透社报道，双方互相指责"
    }]}
    cited_out = s._fmt_results(cited_sample, limit=1)
    assert "引用媒体：路透社" in cited_out, cited_out
    assert "不代表转载该媒体报道" in cited_out, cited_out
    # ---- 2.3 跨转载链接去重：只归并高置信同篇报道，保留每个页面版本 ----
    dedup_results = [
        {"url": "https://news.qq.com/a/20261225/001?utm_source=feed",
         "title": "俄乌圣诞停火首日互指对方违规",
         "content": "来源：路透社（via 腾讯新闻）",
         "publishedDate": "2026-12-25"},
        {"url": "https://www.8world.com/world/ukraine-12345",
         "title": "俄乌圣诞停火首日互指对方违规",
         "content": "Reuters via 8world",
         "publishedDate": "2026-12-25"},
        {"url": "https://sohu.com/a/999",
         "title": "俄乌双方互相指责违反圣诞停火协议",
         "content": "来源：路透社",
         "publishedDate": "2026-12-25"},
        {"url": "https://news.example/cited",
         "title": "俄乌圣诞停火首日互指对方违规",
         "content": "据路透社报道，双方互相指责",
         "publishedDate": "2026-12-25"},
        {"url": "https://news.example/next-day",
         "title": "俄乌圣诞停火首日互指对方违规",
         "content": "来源：路透社",
         "publishedDate": "2026-12-26"},
        {"url": "https://news.example/other-author",
         "title": "俄乌圣诞停火首日互指对方违规",
         "content": "来源：路透社",
         "publishedDate": "2026-12-25"},
    ]
    dedup_metadata = {
        0: {"published": "2026-12-25T08:00:00+08:00", "author": "Reuters Staff"},
        1: {"published": "2026-12-25T08:00:00+08:00", "author": "Reuters Staff"},
        2: {"published": "2026-12-25T08:00:00+08:00", "author": "Reuters Staff"},
        3: {"published": "2026-12-25T08:00:00+08:00", "author": "Reuters Staff"},
        4: {"published": "2026-12-26T08:00:00+08:00", "author": "Reuters Staff"},
        5: {"published": "2026-12-25T08:00:00+08:00", "author": "Different Reporter"},
    }
    groups = s._deduplicate_news_results(dedup_results, dedup_metadata)
    grouped_indices = [g["member_indices"] for g in groups]
    assert [0, 1] in grouped_indices, grouped_indices
    assert [2] in grouped_indices, "同一事件的不同标题不能仅凭主题合并"
    assert [3] in grouped_indices, "内容引用不能当成转载"
    assert [4] in grouped_indices, "不同发布日期不能仅凭标题和来源合并"
    assert [5] in grouped_indices, "作者信息冲突时不能合并"

    canonical_results = [
        {"url": "https://origin.example/story?utm_source=one", "title": "原文标题"},
        {"url": "https://mirror.example/copy", "title": "转载页面标题"},
    ]
    canonical_metadata = {
        0: {"canonical": "https://origin.example/story?utm_campaign=x"},
        1: {"canonical": "https://origin.example/story#section"},
    }
    canonical_groups = s._deduplicate_news_results(canonical_results, canonical_metadata)
    assert len(canonical_groups) == 1 and canonical_groups[0]["member_indices"] == [0, 1], canonical_groups

    # 标题轻微改写时，只有作者与来源/日期证据一致才允许模糊匹配。
    fuzzy_title_a = "俄乌圣诞停火首日双方互相指责对方违反协议并公布各自记录并称停火协议仍然面临严重挑战"
    fuzzy_title_b = "俄乌圣诞停火首日双方互相指责对方违反协议并公布各方记录并称停火协议仍然面临严重挑战"
    fuzzy_results = [
        {"url": "https://wire-a.example/story", "title": fuzzy_title_a,
         "content": "来源：路透社", "publishedDate": "2026-12-25"},
        {"url": "https://wire-b.example/story", "title": fuzzy_title_b,
         "content": "转载自 Reuters", "publishedDate": "2026-12-25"},
    ]
    fuzzy_same_author = {
        0: {"published": "2026-12-25T08:00:00+08:00", "author": "Reuters Staff"},
        1: {"published": "2026-12-25T08:00:00+08:00", "author": "Reuters Staff"},
    }
    fuzzy_groups = s._deduplicate_news_results(fuzzy_results, fuzzy_same_author)
    assert len(fuzzy_groups) == 1 and fuzzy_groups[0]["member_indices"] == [0, 1], fuzzy_groups

    fuzzy_conflicting_author = {
        0: {"published": "2026-12-25T08:00:00+08:00", "author": "Reuters Staff"},
        1: {"published": "2026-12-25T08:00:00+08:00", "author": "Different Reporter"},
    }
    fuzzy_conflict_groups = s._deduplicate_news_results(
        fuzzy_results, fuzzy_conflicting_author
    )
    assert len(fuzzy_conflict_groups) == 2, fuzzy_conflict_groups
    assert all(len(group["member_indices"]) == 1 for group in fuzzy_conflict_groups), fuzzy_conflict_groups

    dedup_output = s._fmt_results(
        {"results": dedup_results[:2]}, limit=5,
        page_metadata=dedup_metadata,
        news_groups=[groups[0]],
    )
    assert "同篇报道的其他页面版本" in dedup_output, dedup_output
    assert "https://www.8world.com/world/ukraine-12345" in dedup_output, dedup_output
    assert "2026-12-25" in dedup_output, dedup_output
    assert "2026-12-25T08:00:00+08:00" in dedup_output, "转载页面的完整发布时间/时区未保留"
    print("[5/10] 新闻来源归属识别正确（明确转载 / 内容引用 / 普通提及区分）")
    print("[6/10] 跨转载去重正确（同篇归并 / 同事件保留 / 引用不合并 / 日期冲突不合并）")

    # ---- 错误降级 ----
    r = s.web_search("test", limit=1)
    assert "搜索失败" in r, f"错误未优雅降级，实际返回: {r[:120]}"
    print("     错误降级正常:", r[:60].replace("\n", " "))

    # ---- 配置一致性：mcp_config.json 不得硬编码 SEARXNG_URL ----
    # 原因：官方 bridge SDK 的 build_server_command() 会先 copy 环境变量，
    #       再用配置里的 env 覆盖。若这里写死 URL，compose 传入的
    #       SEARXNG_URL 会被静默忽略（曾经的 bug）。
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    for name, entry in (cfg.get("mcpServers") or {}).items():
        env = (entry or {}).get("env") or {}
        assert "SEARXNG_URL" not in env, (
            f"mcp_config.json 的 {name} 硬编码了 SEARXNG_URL，"
            "会覆盖环境变量，请删除该键改用环境变量传入"
        )
    print("[7/10] mcp_config.json 未硬编码 SEARXNG_URL")

    # ---- 桥接导入契约 ----
    # bridge.py 必须以 `from xiaozhi_mcp.pipe import main` 导入；
    # `from xiaozhi_mcp import main` 必然失败（包根 __init__ 只导出 __version__）。
    with open(BRIDGE_PATH, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("xiaozhi_mcp"):
            imports.append((node.module, [a.name for a in node.names]))
    assert imports, "bridge.py 未找到 xiaozhi_mcp 导入语句"
    for mod, names in imports:
        if "main" in names:
            assert mod == "xiaozhi_mcp.pipe", (
                f"bridge.py 从 '{mod}' 导入 main，应为 'xiaozhi_mcp.pipe'"
                "（包根不导出 main，会导致 MODE=bridge 启动即 ImportError）"
            )
    print("[8/10] bridge.py 桥接导入路径正确（xiaozhi_mcp.pipe）")

    # ---- 网页元数据解析与 SSRF 防护 ----
    page_spec = importlib.util.spec_from_file_location("page_metadata_service", PAGE_METADATA_PATH)
    page = importlib.util.module_from_spec(page_spec)
    page_spec.loader.exec_module(page)
    html = """<html><head><title>测试新闻</title>
    <meta property="og:site_name" content="测试媒体">
    <script type="application/ld+json">{"@type":"NewsArticle","publisher":{"@type":"Organization","name":"JSON-LD媒体"},"datePublished":"2026-10-14T10:00:00+08:00","dateModified":"2026-10-15T11:00:00+08:00"}</script>
    </head></html>"""
    metadata = page.parse_html_metadata(html)
    assert metadata["title"] == "测试新闻", metadata
    assert metadata["site_name"] == "测试媒体", metadata
    assert metadata["published"].startswith("2026-10-14"), metadata
    assert metadata["modified"].startswith("2026-10-15"), metadata
    jsonld_only = page.parse_html_metadata("""<html><head>
    <script type="application/ld+json">{"@type":"BreadcrumbList","itemListElement":[]}</script>
    <script type="application/ld+json">{"@type":"NewsArticle","publisher":{"name":"结构化媒体"},"datePublished":"2026-10-16"}</script>
    </head></html>""")
    assert jsonld_only["publisher"] == "结构化媒体", jsonld_only
    assert jsonld_only["published"] == "2026-10-16", jsonld_only
    from unittest.mock import patch, Mock
    publisher_link = page.parse_html_metadata(
        '<html><head><meta property="article:publisher" content="https://www.facebook.com/CNN"></head></html>'
    )
    assert publisher_link["publisher"] == "", publisher_link
    assert publisher_link["publisher_url"] == "https://www.facebook.com/CNN", publisher_link

    # 明确识别常见访问验证页面，不尝试绕过验证。
    assert page._looks_like_access_challenge("<html>Verify you are human</html>")
    assert page._looks_like_access_challenge("<div class='cf-chl-widget'>")
    assert not page._looks_like_access_challenge("<html><title>正常新闻</title></html>")

    # HTTP 403 应归类为 blocked，并关闭响应与连接。
    blocked_response = Mock()
    blocked_response.status = 403
    blocked_response.getheader.side_effect = lambda name: "text/html" if name == "Content-Type" else None
    blocked_response.read.return_value = b"<html>Access denied</html>"
    blocked_connection = Mock()
    with patch.object(page, "_request_once", return_value=(blocked_response, blocked_connection)):
        blocked_result = page.fetch_page_metadata("https://news.example/article")
    assert blocked_result["fetch_status"] == "blocked", blocked_result
    assert blocked_result["http_status"] == 403, blocked_result
    blocked_response.close.assert_called_once()
    blocked_connection.close.assert_called_once()

    # HTTP 200 但正文是验证页，也必须标记 blocked，不能输出页面假元数据。
    challenge_response = Mock()
    challenge_response.status = 200
    challenge_response.getheader.side_effect = lambda name: "text/html; charset=utf-8" if name == "Content-Type" else None
    challenge_response.read.return_value = b"<html><head><title>Verify you are human</title><meta property='og:site_name' content='Fake'></head><body>captcha</body></html>"
    challenge_connection = Mock()
    with patch.object(page, "_request_once", return_value=(challenge_response, challenge_connection)):
        challenge_result = page.fetch_page_metadata("https://news.example/article")
    assert challenge_result["fetch_status"] == "blocked", challenge_result
    assert challenge_result["site_name"] == "", challenge_result
    challenge_response.close.assert_called_once()
    challenge_connection.close.assert_called_once()

    # 200 页面只有域名标题、没有文章元数据时，标记为元数据不可用而非成功提取。
    sparse_response = Mock()
    sparse_response.status = 200
    sparse_response.getheader.side_effect = lambda name: "text/html; charset=utf-8" if name == "Content-Type" else None
    sparse_response.read.return_value = b"<html><head><title>reuters.com</title></head><body></body></html>"
    sparse_connection = Mock()
    with patch.object(page, "_request_once", return_value=(sparse_response, sparse_connection)):
        sparse_result = page.fetch_page_metadata("https://www.reuters.com/article")
    assert sparse_result["fetch_status"] == "metadata_unavailable", sparse_result
    sparse_response.close.assert_called_once()
    sparse_connection.close.assert_called_once()

    # 访问验证状态必须保留在 enrich_results 中，供新闻结果格式化使用。
    with patch.object(page, "fetch_page_metadata", return_value={"fetch_status": "blocked", "http_status": 403}):
        enriched_blocked = page.enrich_results([{"url": "https://news.example/article"}])
    assert enriched_blocked[0]["fetch_status"] == "blocked", enriched_blocked
    print("[9/10] HTML/JSON-LD 解析与访问验证识别正确")
    try:
        page._validate_target("http://127.0.0.1/")
        raise AssertionError("SSRF 防护未拒绝 loopback 地址")
    except ValueError:
        pass
    try:
        page._validate_target("file:///etc/passwd")
        raise AssertionError("SSRF 防护未拒绝非 HTTP(S) scheme")
    except ValueError:
        pass

    # HTTP/HTTPS 只能使用各自标准端口，避免跨协议端口混淆。
    for invalid_url in ("http://example.com:443/", "https://example.com:80/"):
        try:
            page._validate_target(invalid_url)
            raise AssertionError("SSRF 防护未拒绝 scheme/port 不匹配：" + invalid_url)
        except ValueError:
            pass

    # DNS 解析结果必须全部为公网地址，并且返回固定连接 IP。
    from unittest.mock import patch, Mock
    # DNS getaddrinfo 没有原生超时；验证包装器会在期限内返回，且不会无限堆积线程。
    public_record = (None, None, None, None, ("93.184.216.34", 0))
    dns_release = __import__("threading").Event()
    def stalled_dns(*args, **kwargs):
        dns_release.wait(2)
        return [public_record]
    with patch.object(page.socket, "getaddrinfo", side_effect=stalled_dns):
        try:
            page._getaddrinfo_with_timeout("slow.example", 443, 0.05)
            raise AssertionError("DNS 超时未生效")
        except TimeoutError:
            pass
    dns_release.set()

    # DNS 解析结果必须全部为公网地址，并且返回固定连接 IP。
    with patch.object(page.socket, "getaddrinfo", return_value=[public_record]):
        parsed, host, port, pinned_ip = page._validate_target("https://example.com/news")
        assert host == "example.com" and port == 443 and pinned_ip == "93.184.216.34"

    private_record = (None, None, None, None, ("10.0.0.8", 0))
    with patch.object(page.socket, "getaddrinfo", return_value=[public_record, private_record]):
        try:
            page._validate_target("https://mixed.example/")
            raise AssertionError("混合公网/内网 DNS 结果未被拒绝")
        except ValueError:
            pass

    # HTTP 连接必须把已验证 IP 传给 socket，而不是再次解析 hostname。
    fake_socket = Mock()
    with patch.object(page.socket, "create_connection", return_value=fake_socket) as connect:
        conn = page._PinnedHTTPConnection("example.com", 80, "93.184.216.34", 1.0)
        conn.connect()
        connect.assert_called_once_with(("93.184.216.34", 80), 1.0)
        conn.close()

    # HTTPS 必须保留原始 hostname 作为 SNI/证书校验目标。
    raw_socket, tls_socket = Mock(), Mock()
    fake_context = Mock()
    fake_context.wrap_socket.return_value = tls_socket
    with patch.object(page.socket, "create_connection", return_value=raw_socket) as connect:
        with patch.object(page.ssl, "create_default_context", return_value=fake_context):
            conn = page._PinnedHTTPSConnection("news.example", 443, "93.184.216.34", 1.0)
            conn._context = fake_context
            conn.connect()
            connect.assert_called_once_with(("93.184.216.34", 443), 1.0)
            fake_context.wrap_socket.assert_called_once_with(raw_socket, server_hostname="news.example")
            conn.close()

    # 重定向目标必须重新经过 _request_once 的安全校验流程。
    redirect_response = Mock()
    redirect_response.status = 302
    redirect_response.getheader.return_value = "http://127.0.0.1/private"
    redirect_response.close = Mock()
    redirect_connection = Mock()
    with patch.object(page, "_request_once", side_effect=[
        (redirect_response, redirect_connection),
        ValueError("目标地址未通过安全检查"),
    ]) as request_once:
        assert page.fetch_page_metadata("https://news.example/article")["fetch_status"] == "error"
        assert request_once.call_count == 2
        request_once.assert_any_call("https://news.example/article", timeout=__import__("unittest").mock.ANY)
        request_once.assert_any_call("http://127.0.0.1/private", timeout=__import__("unittest").mock.ANY)
        redirect_response.close.assert_called_once()
        redirect_connection.close.assert_called_once()

    # 重定向次数达到上限后停止，不再请求下一跳。
    redirect_response_2 = Mock()
    redirect_response_2.status = 302
    redirect_response_2.getheader.return_value = "/next"
    redirect_connection_2 = Mock()
    with patch.object(page, "_request_once", return_value=(redirect_response_2, redirect_connection_2)) as request_once:
        assert page.fetch_page_metadata("https://news.example/article")["fetch_status"] == "http_error"
        assert request_once.call_count == page.MAX_REDIRECTS + 1
        assert redirect_response_2.close.call_count == page.MAX_REDIRECTS + 1
        assert redirect_connection_2.close.call_count == page.MAX_REDIRECTS + 1

    print("[10/10] SSRF 防护与重定向检查正确（DNS 固定 IP / 混合解析拒绝 / scheme-port 匹配 / HTTPS SNI / 重定向重新校验）")

    print("\n全部冒烟测试通过 ✅")


if __name__ == "__main__":
    main()
