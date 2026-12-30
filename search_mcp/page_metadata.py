#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fetch public news pages with DNS-pinned connections and extract declared metadata.

Publisher and date fields are declarations made by the page, not independent verification.
"""
import ipaddress
import json
import socket
import ssl
import http.client
import urllib.parse
import threading
import queue
import time
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser

MAX_BYTES = 512 * 1024
TIMEOUT = 3.5
PAGE_TIMEOUT = 9.0
MAX_REDIRECTS = 3
USER_AGENT = "Mozilla/5.0 (compatible; XiaozhiNewsMetadata/1.0)"
_DNS_SLOTS = threading.BoundedSemaphore(3)


def _getaddrinfo_with_timeout(host, port, timeout):
    """Run platform DNS resolution in a bounded daemon thread.

    socket.getaddrinfo() has no portable timeout argument. At most three resolver
    calls may remain outstanding if the operating system resolver stalls.
    """
    if not _DNS_SLOTS.acquire(timeout=max(0.01, timeout)):
        raise TimeoutError("DNS resolver capacity exhausted")

    result_queue = queue.Queue(maxsize=1)

    def resolve():
        try:
            result_queue.put((True, socket.getaddrinfo(
                host, port, type=socket.SOCK_STREAM
            )))
        except BaseException as exc:
            result_queue.put((False, exc))
        finally:
            _DNS_SLOTS.release()

    worker = threading.Thread(target=resolve, name="news-dns-resolver", daemon=True)
    worker.start()
    try:
        succeeded, result = result_queue.get(timeout=max(0.01, timeout))
    except queue.Empty as exc:
        raise TimeoutError("DNS resolution timed out") from exc
    if not succeeded:
        raise result
    return result


def _resolve_public_addresses(host, port, timeout=TIMEOUT):
    """Resolve once; reject the host if ANY answer is not globally routable."""
    try:
        literal = ipaddress.ip_address(host)
        addresses = [literal]
    except ValueError:
        records = _getaddrinfo_with_timeout(host, port, timeout)
        addresses = [ipaddress.ip_address(item[4][0].split("%", 1)[0]) for item in records]
    # Normalize IPv4-mapped IPv6 before checking routability.
    normalized = [a.ipv4_mapped if getattr(a, "ipv4_mapped", None) else a for a in addresses]
    if not normalized or any(not address.is_global for address in normalized):
        raise ValueError("目标解析到非公网 IP，已拒绝")
    # Deduplicate while preserving resolver order.
    return list(dict.fromkeys(str(address) for address in normalized))


def _validate_target(url, timeout=TIMEOUT):
    """Validate URL syntax and return parsed URL, host, port and pinned public IP."""
    try:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https"):
            raise ValueError("仅允许 HTTP/HTTPS")
        if not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("URL 主机名无效或包含凭据")
        if parsed.fragment:
            parsed = parsed._replace(fragment="")
        host = parsed.hostname.rstrip(".").lower()
        if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
            raise ValueError("拒绝本地主机名")
        expected_port = 443 if parsed.scheme == "https" else 80
        port = parsed.port or expected_port
        if port != expected_port:
            raise ValueError("URL scheme 与 Web 端口不匹配或使用了非标准端口")
        addresses = _resolve_public_addresses(host, port, timeout)
        return parsed, host, port, addresses[0]
    except (ValueError, socket.gaierror, UnicodeError) as exc:
        raise ValueError("目标地址未通过安全检查：" + str(exc)) from exc


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """Connect to the previously validated IP, never resolving the hostname again."""
    def __init__(self, host, port, pinned_ip, timeout):
        super().__init__(host, port, timeout=timeout)
        self._pinned_ip = pinned_ip

    def connect(self):
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Pin TCP destination while retaining hostname-based TLS SNI and cert validation."""
    def __init__(self, host, port, pinned_ip, timeout):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._pinned_ip = pinned_ip

    def connect(self):
        raw_sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
        except Exception:
            raw_sock.close()
            raise


def _request_once(url, timeout=TIMEOUT):
    parsed, host, port, pinned_ip = _validate_target(url, timeout)
    connection_type = _PinnedHTTPSConnection if parsed.scheme == "https" else _PinnedHTTPConnection
    connection = connection_type(host, port, pinned_ip, timeout)
    path = urllib.parse.urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
    headers = {
        "Host": parsed.netloc,
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml",
        "Connection": "close",
    }
    try:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        return response, connection
    except Exception:
        connection.close()
        raise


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
        published = (self.meta.get("article:published_time") or self.meta.get("datepublished")
                     or self.meta.get("date") or "")
        modified = self.meta.get("article:modified_time") or self.meta.get("datemodified") or ""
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
                    if any(str(x).lower() in ("newsarticle", "article", "reportage news article") for x in types):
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
        publisher = str(publisher).strip()
        publisher_url = ""
        if publisher.lower().startswith(("https://", "http://")):
            publisher_url, publisher = publisher[:1000], ""
        return {
            "title": " ".join(" ".join(self.title_parts).split())[:300],
            "publisher": publisher[:160],
            "publisher_url": publisher_url,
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


def _looks_like_access_challenge(body, title=""):
    """Detect common access-verification pages without attempting to bypass them."""
    sample = (str(title) + " " + str(body)).lower()
    markers = (
        "cf-chl-",
        "challenge-platform",
        "checking your browser",
        "verify you are human",
        "verification required",
        "complete the security check",
        "unusual traffic",
        "captcha challenge",
        "captcha-container",
        "g-recaptcha",
        "hcaptcha",
        "are you a robot",
        "enable javascript and cookies to continue",
        "automated requests",
        "机器人验证",
        "安全验证",
        "访问验证",
    )
    return any(marker in sample for marker in markers)


def fetch_page_metadata(url):
    """Fetch one page and return metadata plus a coarse, non-sensitive fetch status."""
    current_url = url
    deadline = time.monotonic() + PAGE_TIMEOUT
    try:
        for redirect_count in range(MAX_REDIRECTS + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("page fetch deadline exceeded")
            response, connection = _request_once(current_url, timeout=min(TIMEOUT, remaining))
            try:
                status_code = int(response.status)
                content_type = (response.getheader("Content-Type") or "").lower()
                if status_code in (301, 302, 303, 307, 308):
                    location = response.getheader("Location")
                    if not location or redirect_count >= MAX_REDIRECTS:
                        return {
                            "fetch_status": "http_error",
                            "http_status": status_code,
                            "content_type": content_type,
                            "final_url": current_url,
                        }
                    current_url = urllib.parse.urljoin(current_url, location)
                    # Next loop re-resolves, validates every DNS answer and pins the new socket.
                    continue

                raw = response.read(MAX_BYTES + 1)[:MAX_BYTES]
                if status_code in (401, 403, 429):
                    return {
                        "fetch_status": "blocked",
                        "http_status": status_code,
                        "content_type": content_type,
                        "final_url": current_url,
                    }
                if status_code < 200 or status_code >= 300:
                    return {
                        "fetch_status": "http_error",
                        "http_status": status_code,
                        "content_type": content_type,
                        "final_url": current_url,
                    }
                if "html" not in content_type and "xhtml" not in content_type:
                    return {
                        "fetch_status": "unsupported",
                        "http_status": status_code,
                        "content_type": content_type,
                        "final_url": current_url,
                    }
                charset = "utf-8"
                for part in content_type.split(";")[1:]:
                    if part.strip().lower().startswith("charset="):
                        charset = part.split("=", 1)[1].strip().strip('"') or "utf-8"
                html = raw.decode(charset, errors="replace")
            finally:
                response.close()
                connection.close()

            metadata = parse_html_metadata(html)
            metadata["final_url"] = current_url
            metadata["http_status"] = status_code
            metadata["content_type"] = content_type
            if _looks_like_access_challenge(html, metadata.get("title", "")):
                metadata["fetch_status"] = "blocked"
                # Do not present challenge-page metadata as article metadata.
                for key in ("publisher", "publisher_url", "site_name", "author", "published", "modified", "canonical"):
                    metadata[key] = ""
            else:
                host = (urllib.parse.urlsplit(current_url).hostname or "").lower()
                host = host[4:] if host.startswith("www.") else host
                title = (metadata.get("title") or "").strip().lower().rstrip(" .")
                title_host = title[4:] if title.startswith("www.") else title
                has_article_fields = any(
                    metadata.get(key) for key in ("publisher", "site_name", "author", "published", "modified", "canonical")
                )
                if not has_article_fields and (not title or title_host == host):
                    metadata["fetch_status"] = "metadata_unavailable"
                else:
                    metadata["fetch_status"] = "success"
            return metadata
        return {"fetch_status": "http_error", "final_url": current_url}
    except TimeoutError as exc:
        return {"fetch_status": "timeout", "fetch_error": type(exc).__name__}
    except Exception as exc:
        # Keep the error class for internal diagnostics; never expose URLs, response bodies or secrets.
        return {"fetch_status": "error", "fetch_error": type(exc).__name__}


def enrich_results(results, max_pages=3):
    """Fetch metadata for a small number of news results, preserving result order."""
    selected = [(index, result.get("url", "")) for index, result in enumerate(results)
                if result.get("url", "") and index < max_pages]
    if not selected:
        return {}
    with ThreadPoolExecutor(max_workers=min(3, len(selected))) as pool:
        futures = {index: pool.submit(fetch_page_metadata, url) for index, url in selected}
        enriched = {}
        for index, future in futures.items():
            try:
                metadata = future.result(timeout=PAGE_TIMEOUT + 1)
            except Exception:
                metadata = {}
            if metadata and (
                metadata.get("fetch_status")
                or any(metadata.get(k) for k in ("publisher", "site_name", "published", "modified", "author"))
            ):
                enriched[index] = metadata
        return enriched


def fetch_page_article(url, max_chars=12000):
    """Fetch and extract a public article body after the same DNS-pinned SSRF checks."""
    current_url = url
    deadline = time.monotonic() + PAGE_TIMEOUT
    max_chars = max(1000, min(int(max_chars or 12000), 16000))
    try:
        for redirect_count in range(MAX_REDIRECTS + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("page fetch deadline exceeded")
            response, connection = _request_once(
                current_url, timeout=min(TIMEOUT, remaining)
            )
            try:
                status_code = int(response.status)
                content_type = (response.getheader("Content-Type") or "").lower()
                if status_code in (301, 302, 303, 307, 308):
                    location = response.getheader("Location")
                    if not location or redirect_count >= MAX_REDIRECTS:
                        return {"fetch_status": "http_error", "http_status": status_code}
                    current_url = urllib.parse.urljoin(current_url, location)
                    continue
                if status_code in (401, 403, 429):
                    return {"fetch_status": "blocked", "http_status": status_code}
                if status_code < 200 or status_code >= 300:
                    return {"fetch_status": "http_error", "http_status": status_code}
                if "html" not in content_type and "xhtml" not in content_type:
                    return {"fetch_status": "unsupported", "content_type": content_type}
                raw = response.read(MAX_BYTES + 1)
                if len(raw) > MAX_BYTES:
                    return {"fetch_status": "too_large"}
                charset = "utf-8"
                for part in content_type.split(";")[1:]:
                    if part.strip().lower().startswith("charset="):
                        charset = part.split("=", 1)[1].strip().strip('"') or "utf-8"
                html = raw.decode(charset, errors="replace")
            finally:
                response.close()
                connection.close()

            metadata = parse_html_metadata(html)
            if _looks_like_access_challenge(html, metadata.get("title", "")):
                return {"fetch_status": "blocked"}
            try:
                import trafilatura
                body = trafilatura.extract(
                    html,
                    output_format="txt",
                    include_comments=False,
                    include_tables=False,
                    favor_precision=True,
                )
            except Exception:
                return {"fetch_status": "extract_error"}
            body = (body or "").strip()
            if len(body) < 200:
                return {
                    "fetch_status": "content_unavailable",
                    "title": metadata.get("title", ""),
                    "final_url": current_url,
                }
            return {
                "fetch_status": "success",
                "title": metadata.get("title", ""),
                "author": metadata.get("author", ""),
                "published": metadata.get("published", ""),
                "final_url": current_url,
                "text": body[:max_chars],
                "truncated": len(body) > max_chars,
                "original_length": len(body),
            }
        return {"fetch_status": "http_error"}
    except TimeoutError:
        return {"fetch_status": "timeout"}
    except Exception as exc:
        return {"fetch_status": "error", "fetch_error": type(exc).__name__}
