#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read public article pages through the Firecrawl Cloud scrape API."""

import json
import os
import urllib.error
import urllib.request

try:
    from .page_metadata import _looks_like_access_challenge, _validate_target
except ImportError:  # Running search_mcp.py directly inside the container.
    from page_metadata import _looks_like_access_challenge, _validate_target

API_URL = "https://api.firecrawl.dev/v2/scrape"
REQUEST_TIMEOUT = 75
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


def fetch_firecrawl_article(url, max_chars=12000):
    """Fetch a recent, allowlisted public URL through Firecrawl and return Markdown."""
    max_chars = max(1000, min(int(max_chars or 12000), 16000))
    api_key = os.environ.get("FIRECRAWL_API_KEY", "").strip()
    if not api_key:
        return {"fetch_status": "not_configured"}

    try:
        # Preflight only: Firecrawl Cloud resolves and fetches the publisher URL remotely.
        _validate_target(url)
    except (TypeError, ValueError, TimeoutError, OSError):
        return {"fetch_status": "unsafe_url"}

    payload = {
        "url": url,
        "formats": ["markdown"],
        "onlyMainContent": True,
        "maxAge": 0,
        "storeInCache": False,
        "timeout": 60000,
    }
    request = urllib.request.Request(
        API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "xiaozhi-searxng-mcp/firecrawl",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            return {"fetch_status": "too_large"}
        result = json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return {"fetch_status": "api_auth_error", "http_status": exc.code}
        if exc.code == 403:
            return {"fetch_status": "blocked", "http_status": exc.code}
        if exc.code == 402:
            return {"fetch_status": "quota_exceeded", "http_status": exc.code}
        if exc.code == 429:
            return {"fetch_status": "rate_limited", "http_status": exc.code}
        return {"fetch_status": "api_error", "http_status": exc.code}
    except urllib.error.URLError:
        return {"fetch_status": "service_unavailable"}
    except (TimeoutError, OSError):
        return {"fetch_status": "timeout"}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"fetch_status": "invalid_response"}

    if not isinstance(result, dict) or not result.get("success"):
        code = str((result or {}).get("code", "")).upper() if isinstance(result, dict) else ""
        if "ROBOTS" in code or "BLOCK" in code or "DENIED" in code:
            status = "blocked"
        elif "TIMEOUT" in code:
            status = "timeout"
        elif "RATE" in code:
            status = "rate_limited"
        else:
            status = "scrape_failed"
        return {"fetch_status": status, "error_code": code[:80]}

    data = result.get("data") or {}
    metadata = data.get("metadata") or {}
    markdown = str(data.get("markdown") or "").strip()
    if not markdown:
        return {
            "fetch_status": "content_unavailable",
            "title": str(metadata.get("title") or "")[:300],
            "final_url": str(metadata.get("sourceURL") or url)[:2000],
        }
    if _looks_like_access_challenge(markdown, metadata.get("title", "")):
        return {"fetch_status": "blocked"}

    return {
        "fetch_status": "success",
        "title": str(metadata.get("title") or "")[:300],
        "author": str(metadata.get("author") or "")[:160],
        "published": str(metadata.get("publishedTime") or metadata.get("published") or "")[:80],
        "final_url": str(metadata.get("sourceURL") or url)[:2000],
        "text": markdown[:max_chars],
        "truncated": len(markdown) > max_chars,
        "original_length": len(markdown),
    }
