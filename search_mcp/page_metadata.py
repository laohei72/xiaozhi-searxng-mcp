#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""安全抓取新闻页面，并提取网页自行声明的元数据。

注意：页面声明的 publisher/datePublished 不是独立事实核验结果。
仅使用 Python 标准库，避免增加运行时依赖。
"""
import ipaddress
import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser

MAX_BYTES = 512 * 1024
TIMEOUT = 3.5
MAX_REDIRECTS = 3
USER_AGENT = "Mozilla/5.0 (compatible; XiaozhiNewsMetadata/1.0)"


def _validate_target(url):
    """只允许公网 HTTP(S) 目标，拒绝凭据、特殊端口和非公网地址。"""
    try:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https"):
            raise ValueError("仅允许 HTTP/HTTPS")
        if not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("URL 主机名无效或包含凭据")
        if parsed.port not in (None, 80, 443):
            raise ValueError("不允许访问非标准 Web 端口")
        host = parsed.hostname.rstrip(".").lower()
        if host in ("localhost",) or host.endswith((".localhost", ".local", ".internal")):
            raise ValueError("拒绝本地主机名")
        try:
            ip = ipaddress.ip_address(host)
            addresses = [ip]
        except ValueError:
            records = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80),
                                         type=socket.SOCK_STREAM)
            addresses = [ipaddress.ip_address(item[4][0]) for item in records]
        if not addresses or any(not address.is_global for address in addresses):
            raise ValueError("目标解析到非公网 IP，已拒绝")
        return parsed
    except (ValueError, socket.gaierror) as exc:
        raise ValueError("目标地址未通过安全检查：" + str(exc)) from exc


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self):
        super().__init__()
        self.count = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.count += 1
        if self.count > MAX_REDIRECTS:
            raise ValueError("重定向次数超限")
        absolute = urllib.parse.urljoin(req.full_url, newurl)
        _validate_target(absolute)
        return super().redirect_request(req, fp, code, msg, headers, absolute)


class _MetadataParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta = {}
        self.title_parts = []
        self.in_title = False
        self.jsonld_scripts = []
        self.current_jsonld = []
        self.in_jsonld = False
        self.canonical = ""

    def handle_starttag(self, tag, attrs):
        attrs = {str(k).lower(): (v or "") for k, v in attrs}
        tag = tag.lower()
        if tag == "meta":
            key = (attrs.get("property") or attrs.get("name") or attrs.get("itemprop") or "").lower()
            value = attrs.get("content", "").strip()
            if key and value:
                self.meta.setdefault(key, value)
        elif tag == "title":
            self.in_title = True
        elif tag == "link" and "canonical" in attrs.get("rel", "").lower().split():
            self.canonical = attrs.get("href", "").strip()
        elif tag == "script" and "ld+json" in attrs.get("type", "").lower():
            self.in_jsonld = True
            self.current_jsonld = []

    def handle_endtag(self, tag):
        if tag.lower() == "title":
            self.in_title = False
        elif tag.lower() == "script" and self.in_jsonld:
            if self.current_jsonld:
                self.jsonld_scripts.append("".join(self.current_jsonld))
            self.in_jsonld = False

    def handle_data(self, data):
        if self.in_title:
            self.title_parts.append(data)
        if self.in_jsonld:
            self.current_jsonld.append(data)

    def result(self):
        publisher = self.meta.get("article:publisher") or self.meta.get("publisher") or ""
        site_name = self.meta.get("og:site_name", "")
        published = (
            self.meta.get("article:published_time")
            or self.meta.get("datepublished")
            or self.meta.get("date")
            or ""
        )
        modified = (
            self.meta.get("article:modified_time")
            or self.meta.get("datemodified")
            or ""
        )
        author = self.meta.get("author", "")

        for raw_jsonld in self.jsonld_scripts:
            try:
                payload = json.loads(raw_jsonld)
                nodes = payload if isinstance(payload, list) else [payload]
                cursor = 0
                while cursor < len(nodes):
                    node = nodes[cursor]
                    cursor += 1
                    if not isinstance(node, dict):
                        continue
                    graph = node.get("@graph", [])
                    if isinstance(graph, list):
                        nodes.extend(x for x in graph if isinstance(x, dict))
                    typ = node.get("@type", [])
                    types = [typ] if isinstance(typ, str) else (typ or [])
                    if any(str(x).lower() in ("newsarticle", "article", "reportage news article")
                           for x in types):
                        pub = node.get("publisher", {})
                        if not publisher and isinstance(pub, dict):
                            publisher = pub.get("name", "")
                        if not publisher and isinstance(pub, str):
                            publisher = pub
                        published = published or node.get("datePublished", "")
                        modified = modified or node.get("dateModified", "")
                        auth = node.get("author", {})
                        if not author:
                            if isinstance(auth, dict):
                                author = auth.get("name", "")
                            elif isinstance(auth, list) and auth and isinstance(auth[0], dict):
                                author = auth[0].get("name", "")
                            elif isinstance(auth, str):
                                author = auth
            except (ValueError, TypeError):
                continue

        return {
            "title": " ".join(" ".join(self.title_parts).split())[:300],
            "publisher": str(publisher).strip()[:160],
            "site_name": str(site_name).strip()[:160],
            "author": str(author).strip()[:160],
            "published": str(published).strip()[:80],
            "modified": str(modified).strip()[:80],
            "canonical": self.canonical[:1000],
        }


def parse_html_metadata(html):
    parser = _MetadataParser()
    parser.feed(html)
    return parser.result()


def fetch_page_metadata(url):
    """抓取单个网页；失败返回空元数据，不影响搜索结果。"""
    empty = {}
    try:
        _validate_target(url)
        request = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
        )
        opener = urllib.request.build_opener(_SafeRedirect())
        with opener.open(request, timeout=TIMEOUT) as response:
            content_type = response.headers.get("Content-Type", "").lower()
            if "html" not in content_type and "xhtml" not in content_type:
                return empty
            raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raw = raw[:MAX_BYTES]
            charset = response.headers.get_content_charset() or "utf-8"
            html = raw.decode(charset, errors="replace")
        metadata = parse_html_metadata(html)
        metadata["final_url"] = response.geturl()
        return metadata
    except Exception:
        return empty


def enrich_results(results, max_pages=3):
    """并发补充少量新闻结果的页面元数据，保持原始结果顺序。"""
    selected = []
    for index, result in enumerate(results):
        url = result.get("url", "")
        if url and index < max_pages:
            selected.append((index, url))
    if not selected:
        return {}
    with ThreadPoolExecutor(max_workers=min(3, len(selected))) as pool:
        futures = {index: pool.submit(fetch_page_metadata, url) for index, url in selected}
        enriched = {}
        for index, future in futures.items():
            try:
                metadata = future.result(timeout=TIMEOUT + 2)
            except Exception:
                metadata = {}
            if metadata and any(metadata.get(k) for k in ("publisher", "site_name", "published", "modified", "author")):
                enriched[index] = metadata
        return enriched
