#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Scheduled, keyword-independent news candidate discovery.

This phase only collects and persists candidates. It does not rank, summarize,
verify, or announce stories; those belong to later 2.4.x stages.
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Iterable
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode


FRESHNESS_WINDOW = timedelta(hours=24)
FUTURE_CLOCK_TOLERANCE = timedelta(minutes=5)


@dataclass(frozen=True)
class QuerySpec:
    query: str
    region: str
    label: str
    engines: str
    language: str
    categories: str = "news"


DEFAULT_QUERY_SPECS = (
    QuerySpec("major world news today", "global", "全球重大新闻", "google news", "en"),
    QuerySpec("major United States news today", "us", "美国重大新闻", "google news", "en"),
    QuerySpec("major Europe news today", "europe", "欧洲重大新闻", "google news", "en"),
    QuerySpec("major Middle East news today", "middle_east", "中东重大新闻", "google news", "en"),
    QuerySpec("global economy and business major news today", "economy", "全球经济新闻", "google news", "en"),
    QuerySpec("major technology and artificial intelligence news today", "technology", "科技与人工智能新闻", "google news", "en"),
    QuerySpec("中国 国内 今日 重大新闻", "china", "中国国内重大新闻（360）", "!360search", "zh-CN", ""),
    QuerySpec("中国 国内 今日 重大新闻", "china", "中国国内重大新闻（夸克）", "!quark", "zh-CN", ""),
    QuerySpec("中国 政策 经济 社会 最新重要新闻", "china", "中国政策经济社会新闻（360）", "!360search", "zh-CN", ""),
    QuerySpec("中国 政策 经济 社会 最新重要新闻", "china", "中国政策经济社会新闻（夸克）", "!quark", "zh-CN", ""),
    QuerySpec("中国 科技 产业 重大新闻", "china", "中国科技产业新闻（360）", "!360search", "zh-CN", ""),
    QuerySpec("中国 科技 产业 重大新闻", "china", "中国科技产业新闻（夸克）", "!quark", "zh-CN", ""),
)


@dataclass(frozen=True)
class DiscoveryConfig:
    searxng_url: str
    db_path: str = "/data/news.db"
    timeout_seconds: float = 20.0
    results_per_query: int = 8
    token: str = ""

    @classmethod
    def from_env(cls) -> "DiscoveryConfig":
        return cls(
            searxng_url=os.environ.get("SEARXNG_URL", "").rstrip("/"),
            db_path=os.environ.get("NEWS_DB_PATH", "/data/news.db"),
            timeout_seconds=max(3.0, float(os.environ.get("SEARXNG_TIMEOUT", "20"))),
            results_per_query=max(1, min(20, int(os.environ.get("NEWS_RESULTS_PER_QUERY", "8")))),
            token=os.environ.get("SEARXNG_TOKEN", "").strip(),
        )


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_published_datetime(value) -> datetime | None:
    """Parse an explicit publication timestamp; never infer it from discovery time."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        numeric = float(value)
        if numeric >= 1_000_000_000_000:
            numeric /= 1000.0
        if numeric < 1_000_000_000:
            return None
        try:
            return datetime.fromtimestamp(numeric, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None

    text = str(value).strip()
    if not text:
        return None
    parsed = None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(text)
        except (TypeError, ValueError, OverflowError):
            return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        # SearXNG engines commonly return timezone-naive ISO values. Treat them
        # consistently as UTC rather than using the worker host's local timezone.
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _classify_freshness(value, now: datetime | None = None) -> str:
    published = _parse_published_datetime(value)
    if published is None:
        return "unknown"
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    age = current - published
    if age < -FUTURE_CLOCK_TOLERANCE:
        return "unknown"
    if age > FRESHNESS_WINDOW:
        return "stale"
    return "fresh"


def _normalize_url(value: str) -> tuple[str, str]:
    """Return a stable HTTP(S) URL and its hostname; reject non-web URLs."""
    try:
        parsed = urlsplit(str(value or "").strip())
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            return "", ""
        if parsed.username or parsed.password:
            return "", ""
        host = parsed.hostname.lower().rstrip(".")
        port = parsed.port
        netloc = host
        if port and not ((parsed.scheme.lower() == "http" and port == 80)
                         or (parsed.scheme.lower() == "https" and port == 443)):
            netloc = f"{host}:{port}"
        ignored = {"fbclid", "gclid", "dclid", "mc_cid", "mc_eid"}
        query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
                 if k.lower() not in ignored and not k.lower().startswith("utm_")]
        query.sort()
        normalized = urlunsplit((parsed.scheme.lower(), netloc, parsed.path or "/",
                                 urlencode(query, doseq=True), ""))
        return normalized, host
    except (TypeError, ValueError):
        return "", ""


class NewsDiscovery:
    def __init__(self, config: DiscoveryConfig,
                 query_specs: Iterable[QuerySpec] = DEFAULT_QUERY_SPECS):
        if not config.searxng_url:
            raise ValueError("SEARXNG_URL 未配置")
        self.config = config
        self.query_specs = tuple(query_specs)
        if not self.query_specs:
            raise ValueError("新闻发现查询列表不能为空")
        self._initialize_database()

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.config.db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA busy_timeout=30000")
            connection.execute("PRAGMA journal_mode=WAL")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _ensure_column(db, table: str, column: str, declaration: str):
        columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

    def _initialize_database(self):
        Path(self.config.db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS discovery_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    completed_at TEXT NOT NULL,
                    query_count INTEGER NOT NULL,
                    successful_queries INTEGER NOT NULL,
                    observation_count INTEGER NOT NULL,
                    new_candidate_count INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS news_candidates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    normalized_url TEXT NOT NULL UNIQUE,
                    url TEXT NOT NULL,
                    title TEXT NOT NULL,
                    snippet TEXT NOT NULL,
                    published_at TEXT NOT NULL,
                    source_domain TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    freshness_status TEXT NOT NULL DEFAULT 'unknown'
                );
                CREATE TABLE IF NOT EXISTS news_observations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER NOT NULL REFERENCES discovery_runs(id),
                    candidate_id INTEGER NOT NULL REFERENCES news_candidates(id),
                    region TEXT NOT NULL,
                    query_label TEXT NOT NULL,
                    search_engine TEXT NOT NULL,
                    observed_at TEXT NOT NULL,
                    UNIQUE(run_id, candidate_id, query_label)
                );
                CREATE INDEX IF NOT EXISTS idx_candidates_last_seen
                    ON news_candidates(last_seen_at);
                CREATE INDEX IF NOT EXISTS idx_observations_run
                    ON news_observations(run_id);
            """)
            # In-place migrations keep the existing Docker named-volume database.
            self._ensure_column(db, "news_candidates", "freshness_status",
                                "TEXT NOT NULL DEFAULT 'unknown'")
            for column in ("fresh_result_count", "stale_result_count",
                           "unknown_date_result_count"):
                self._ensure_column(db, "discovery_runs", column,
                                    "INTEGER NOT NULL DEFAULT 0")

            # Reclassify records created by the previous version, which did not
            # distinguish publication freshness from first_seen_at.
            rows = db.execute(
                "SELECT id, published_at FROM news_candidates"
            ).fetchall()
            for row in rows:
                status = _classify_freshness(row["published_at"])
                db.execute(
                    "UPDATE news_candidates SET freshness_status=? WHERE id=?",
                    (status, row["id"]),
                )

    def _search_query(self, spec: QuerySpec) -> list[dict]:
        # Bang syntax pins a query to one verified engine. SearXNG's engines=
        # selector is retained for the existing Google News primary path.
        query = spec.query
        params = {
            "q": query,
            "format": "json",
            "safesearch": "0",
            "language": spec.language,
            "time_range": "day",
            "limit": str(self.config.results_per_query),
        }
        if spec.engines.startswith("!"):
            params["q"] = f"{spec.engines} {query}"
        else:
            params["engines"] = spec.engines
        if spec.categories:
            params["categories"] = spec.categories
        request = urllib.request.Request(
            f"{self.config.searxng_url}/search?{urllib.parse.urlencode(params)}",
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; XiaozhiDailyNewsDiscovery/1.0)",
                "Accept": "application/json",
                **({"Authorization": f"Bearer {self.config.token}"} if self.config.token else {}),
            },
        )
        with urllib.request.urlopen(request, timeout=self.config.timeout_seconds) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
        if not isinstance(payload, dict) or not isinstance(payload.get("results", []), list):
            raise ValueError("SearXNG 返回结构不符合预期")
        unresponsive = payload.get("unresponsive_engines") or []
        if unresponsive:
            names = ",".join(str(item[0]) for item in unresponsive if item)[:160]
            print(f"[news-discovery] warning: query={spec.label!r} unresponsive={names}", flush=True)
        return payload.get("results") or []

    @staticmethod
    def _candidate_from_result(result: dict):
        if not isinstance(result, dict):
            return None
        url = str(result.get("url") or "").strip()
        normalized_url, domain = _normalize_url(url)
        title = " ".join(str(result.get("title") or "").split())[:1000]
        if not normalized_url or not title:
            return None
        snippet = " ".join(str(result.get("content") or result.get("snippet") or "").split())[:4000]
        published = result.get("publishedDate")
        published_at = str(published).strip()[:100] if published is not None else ""
        engine = str(result.get("engine") or "")[:120]
        return {
            "normalized_url": normalized_url,
            "url": url[:2000],
            "title": title,
            "snippet": snippet,
            "published_at": published_at,
            "freshness_status": _classify_freshness(published),
            "source_domain": domain[:255],
            "search_engine": engine,
        }

    def run_once(self) -> dict:
        started_at = _utc_now()
        observed_at = started_at
        observations = []
        stale_updates = []
        successful_queries = 0
        fresh_result_count = 0
        stale_result_count = 0
        unknown_date_result_count = 0
        for spec in self.query_specs:
            query_fresh = query_stale = query_unknown = query_candidates = 0
            try:
                results = self._search_query(spec)
                successful_queries += 1
                for result in results[:self.config.results_per_query]:
                    candidate = self._candidate_from_result(result)
                    if not candidate:
                        continue
                    status = candidate["freshness_status"]
                    if status == "stale":
                        stale_result_count += 1
                        query_stale += 1
                        stale_updates.append((spec, candidate))
                        continue
                    if status == "fresh":
                        fresh_result_count += 1
                        query_fresh += 1
                    else:
                        unknown_date_result_count += 1
                        query_unknown += 1
                    query_candidates += 1
                    observations.append((spec, candidate))
                print(
                    f"[news-discovery] query={spec.label!r} region={spec.region} "
                    f"results={len(results)} fresh={query_fresh} stale={query_stale} "
                    f"unknown_date={query_unknown} candidates={query_candidates}",
                    flush=True,
                )
            except Exception as exc:
                print(
                    f"[news-discovery] query_failed={spec.label!r} error={type(exc).__name__}",
                    flush=True,
                )

        completed_at = _utc_now()
        new_candidate_count = 0
        with self._connect() as db:
            cursor = db.execute(
                """INSERT INTO discovery_runs
                   (started_at, completed_at, query_count, successful_queries,
                    observation_count, new_candidate_count, fresh_result_count,
                    stale_result_count, unknown_date_result_count)
                   VALUES (?, ?, ?, ?, 0, 0, 0, 0, 0)""",
                (started_at, completed_at, len(self.query_specs), successful_queries),
            )
            run_id = cursor.lastrowid
            # If a previously undated/fresh candidate later receives an explicit
            # old publication date, mark that existing record stale without
            # inserting a new candidate or exposing it in the active list.
            for spec, candidate in stale_updates:
                existing = db.execute(
                    "SELECT id FROM news_candidates WHERE normalized_url=?",
                    (candidate["normalized_url"],),
                ).fetchone()
                if existing:
                    db.execute(
                        """UPDATE news_candidates
                           SET last_seen_at=?, title=?, snippet=?, published_at=?,
                               freshness_status='stale'
                           WHERE id=?""",
                        (observed_at, candidate["title"], candidate["snippet"],
                         candidate["published_at"], existing["id"]),
                    )

            for spec, candidate in observations:
                existing = db.execute(
                    "SELECT id, published_at, freshness_status FROM news_candidates WHERE normalized_url=?",
                    (candidate["normalized_url"],),
                ).fetchone()
                if existing:
                    candidate_id = existing["id"]
                    # Missing dates never erase a previously known publication date.
                    published_at = candidate["published_at"] or existing["published_at"]
                    freshness_status = (
                        candidate["freshness_status"]
                        if candidate["published_at"] else existing["freshness_status"]
                    )
                    db.execute(
                        """UPDATE news_candidates
                           SET last_seen_at=?, title=?, snippet=?, published_at=?,
                               freshness_status=?
                           WHERE id=?""",
                        (observed_at, candidate["title"], candidate["snippet"],
                         published_at, freshness_status, candidate_id),
                    )
                else:
                    inserted = db.execute(
                        """INSERT INTO news_candidates
                           (normalized_url, url, title, snippet, published_at,
                            source_domain, first_seen_at, last_seen_at, freshness_status)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (candidate["normalized_url"], candidate["url"], candidate["title"],
                         candidate["snippet"], candidate["published_at"], candidate["source_domain"],
                         observed_at, observed_at, candidate["freshness_status"]),
                    )
                    candidate_id = inserted.lastrowid
                    new_candidate_count += 1
                db.execute(
                    """INSERT OR IGNORE INTO news_observations
                       (run_id, candidate_id, region, query_label, search_engine, observed_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (run_id, candidate_id, spec.region, spec.label,
                     candidate["search_engine"] or spec.engines, observed_at),
                )
            db.execute(
                """UPDATE discovery_runs
                   SET observation_count=?, new_candidate_count=?, fresh_result_count=?,
                       stale_result_count=?, unknown_date_result_count=?
                   WHERE id=?""",
                (len(observations), new_candidate_count, fresh_result_count,
                 stale_result_count, unknown_date_result_count, run_id),
            )

        summary = {
            "run_id": run_id,
            "query_count": len(self.query_specs),
            "successful_queries": successful_queries,
            "observation_count": len(observations),
            "fresh_result_count": fresh_result_count,
            "stale_result_count": stale_result_count,
            "unknown_date_result_count": unknown_date_result_count,
            "new_candidate_count": new_candidate_count,
            "completed_at": completed_at,
        }
        print(f"[news-discovery] run_complete {json.dumps(summary, ensure_ascii=False)}", flush=True)
        return summary

    def list_latest(self, limit: int = 20) -> list[dict]:
        """Return recent fresh/undated candidates; stale items remain auditable in SQLite."""
        limit = max(1, min(100, int(limit)))
        with self._connect() as db:
            rows = db.execute(
                """SELECT c.title, c.url, c.source_domain, c.published_at,
                          c.freshness_status, c.first_seen_at, c.last_seen_at,
                          COUNT(DISTINCT o.query_label) AS query_hits,
                          GROUP_CONCAT(DISTINCT o.region) AS regions,
                          GROUP_CONCAT(DISTINCT o.search_engine) AS engines
                   FROM news_candidates AS c
                   LEFT JOIN news_observations AS o ON o.candidate_id=c.id
                   WHERE c.freshness_status IN ('fresh', 'unknown')
                   GROUP BY c.id
                   ORDER BY c.last_seen_at DESC, c.id DESC
                   LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]
