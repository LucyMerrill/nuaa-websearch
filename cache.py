#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SQLite WAL 缓存、FTS5 中英文全文索引、Singleflight 去重、半开熔断持久化与 P50/P90 遥测。"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable


class Singleflight:
    """并发请求合并：同一 key 正在执行时，后续并发调用共享同一结果，避免重复打上游。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inflight: dict[str, dict[str, Any]] = {}

    def do(self, key: str, fn: Callable[[], Any]) -> tuple[Any, bool]:
        """返回 (result, shared)。shared=True 表示复用了并发同行请求的结果。"""
        with self._lock:
            entry = self._inflight.get(key)
            if entry is not None:
                is_leader = False
            else:
                entry = {"event": threading.Event(), "value": None, "error": None}
                self._inflight[key] = entry
                is_leader = True

        if not is_leader:
            entry["event"].wait()
            if entry["error"] is not None:
                raise entry["error"]
            return entry["value"], True

        try:
            value = fn()
            entry["value"] = value
            return value, False
        except BaseException as exc:
            entry["error"] = exc
            raise
        finally:
            with self._lock:
                self._inflight.pop(key, None)
            entry["event"].set()


def _percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(round((len(sorted_vals) - 1) * p))))
    return float(sorted_vals[idx])


class Cache:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self._log_writes = 0
        self._cache_writes = 0
        self.fts_mode = "none"
        self.conn = sqlite3.connect(str(path), timeout=10.0, check_same_thread=False)
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS search_cache (key TEXT PRIMARY KEY, ts REAL, payload TEXT);
            CREATE TABLE IF NOT EXISTS page_cache (
                url TEXT PRIMARY KEY, ts REAL, status INTEGER, content_type TEXT,
                title TEXT, content TEXT, extractor TEXT,
                etag TEXT DEFAULT '', last_modified TEXT DEFAULT '',
                final_url TEXT DEFAULT '', meta_json TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS engine_state (
                name TEXT PRIMARY KEY,
                cooldown_until REAL,
                failures INTEGER,
                captchas INTEGER,
                requests INTEGER,
                last_ok REAL,
                last_error TEXT,
                updated_at REAL
            );
            CREATE TABLE IF NOT EXISTS call_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL,
                engine TEXT,
                query TEXT,
                latency REAL,
                status TEXT,
                filtered INTEGER,
                cache_hit INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_call_log_ts ON call_log(ts);
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
            """
        )
        self._migrate_page_cache_columns()
        self._init_fts5()
        now = time.time()
        self.conn.execute("DELETE FROM call_log WHERE ts < ?", (now - 35 * 86400,))
        self.conn.execute("DELETE FROM search_cache WHERE ts < ?", (now - 7 * 86400,))
        self._prune_pages_locked(now - 7 * 86400)
        self.conn.commit()

    def _migrate_page_cache_columns(self) -> None:
        cols = {row[1] for row in self.conn.execute("PRAGMA table_info(page_cache)").fetchall()}
        for col, ddl in (
            ("etag", "TEXT DEFAULT ''"),
            ("last_modified", "TEXT DEFAULT ''"),
            ("final_url", "TEXT DEFAULT ''"),
            ("meta_json", "TEXT DEFAULT ''"),
        ):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE page_cache ADD COLUMN {col} {ddl}")

    def _init_fts5(self) -> None:
        """优先启用 FTS5 trigram（原生支持中文子串匹配），缺失时降级 unicode61。"""
        for mode, tokenizer in (("trigram", "trigram"), ("unicode61", "unicode61")):
            try:
                self.conn.execute(
                    f"CREATE VIRTUAL TABLE IF NOT EXISTS page_fts USING fts5("
                    f"url UNINDEXED, title, content, tokenize='{tokenizer}')"
                )
                self.fts_mode = mode
                break
            except sqlite3.OperationalError:
                continue
        if self.fts_mode != "none":
            try:
                fts_cnt = self.conn.execute("SELECT COUNT(*) FROM page_fts").fetchone()[0]
                page_cnt = self.conn.execute("SELECT COUNT(*) FROM page_cache").fetchone()[0]
                if fts_cnt == 0 and page_cnt > 0:
                    self.conn.execute(
                        "INSERT INTO page_fts (url, title, content) "
                        "SELECT url, COALESCE(title, ''), COALESCE(content, '') FROM page_cache"
                    )
            except sqlite3.OperationalError:
                self.fts_mode = "none"

    def _prune_pages_locked(self, cutoff: float) -> None:
        if self.fts_mode != "none":
            try:
                self.conn.execute(
                    "DELETE FROM page_fts WHERE url IN (SELECT url FROM page_cache WHERE ts < ?)",
                    (cutoff,),
                )
            except sqlite3.OperationalError:
                pass
        self.conn.execute("DELETE FROM page_cache WHERE ts < ?", (cutoff,))

    def prune_expired(self, max_age_sec: float = 7 * 86400) -> None:
        cutoff = time.time() - max_age_sec
        with self.lock:
            self.conn.execute("DELETE FROM search_cache WHERE ts < ?", (cutoff,))
            self._prune_pages_locked(cutoff)
            self.conn.commit()

    def get_search(self, key: str, ttl: float) -> list[dict] | None:
        with self.lock:
            row = self.conn.execute("SELECT ts, payload FROM search_cache WHERE key = ?", (key,)).fetchone()
        if not row:
            return None
        ts, payload = row
        if time.time() - ts > ttl:
            return None
        try:
            return json.loads(payload)
        except Exception:
            return None

    def set_search(self, key: str, payload: list[dict]) -> None:
        now = time.time()
        with self.lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO search_cache (key, ts, payload) VALUES (?, ?, ?)",
                (key, now, json.dumps(payload, ensure_ascii=False)),
            )
            self._cache_writes += 1
            if self._cache_writes % 100 == 0:
                cutoff = now - 7 * 86400
                self.conn.execute("DELETE FROM search_cache WHERE ts < ?", (cutoff,))
                self._prune_pages_locked(cutoff)
            self.conn.commit()

    def get_page(self, url: str, ttl: float, allow_stale: bool = False) -> dict | None:
        with self.lock:
            row = self.conn.execute(
                "SELECT ts, status, content_type, title, content, extractor, "
                "etag, last_modified, final_url, meta_json "
                "FROM page_cache WHERE url = ?",
                (url,),
            ).fetchone()
        if not row:
            return None
        ts, status, content_type, title, content, extractor, etag, last_modified, final_url, meta_json = row
        is_stale = (time.time() - ts) > ttl
        if is_stale and not allow_stale:
            return None
        meta: dict[str, Any] = {}
        if meta_json:
            try:
                parsed = json.loads(meta_json)
                if isinstance(parsed, dict):
                    meta = parsed
            except Exception:
                meta = {}
        return {
            "ts": ts,
            "stale": is_stale,
            "status": status,
            "content_type": content_type,
            "title": title,
            "content": content,
            "extractor": extractor,
            "etag": etag or "",
            "last_modified": last_modified or "",
            "final_url": final_url or "",
            "meta": meta,
        }

    def touch_page(self, url: str, etag: str = "", last_modified: str = "") -> None:
        """304 Not Modified 时续期缓存时间戳。"""
        now = time.time()
        with self.lock:
            self.conn.execute(
                "UPDATE page_cache SET ts = ?, etag = CASE WHEN ? != '' THEN ? ELSE etag END, "
                "last_modified = CASE WHEN ? != '' THEN ? ELSE last_modified END WHERE url = ?",
                (now, etag, etag, last_modified, last_modified, url),
            )
            self.conn.commit()

    def set_page(
        self,
        url: str,
        status: int,
        content_type: str,
        title: str,
        content: str,
        extractor: str,
        etag: str = "",
        last_modified: str = "",
        final_url: str = "",
        meta: dict[str, Any] | None = None,
    ) -> None:
        now = time.time()
        meta_json = json.dumps(meta, ensure_ascii=False) if meta else ""
        with self.lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO page_cache "
                "(url, ts, status, content_type, title, content, extractor, etag, last_modified, final_url, meta_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (url, now, status, content_type, title, content, extractor, etag, last_modified, final_url, meta_json),
            )
            if self.fts_mode != "none":
                try:
                    self.conn.execute("DELETE FROM page_fts WHERE url = ?", (url,))
                    self.conn.execute(
                        "INSERT INTO page_fts (url, title, content) VALUES (?, ?, ?)",
                        (url, title or "", (content or "")[:120000]),
                    )
                except sqlite3.OperationalError:
                    pass
            self._cache_writes += 1
            if self._cache_writes % 100 == 0:
                cutoff = now - 7 * 86400
                self.conn.execute("DELETE FROM search_cache WHERE ts < ?", (cutoff,))
                self._prune_pages_locked(cutoff)
            self.conn.commit()

    def search_cached_pages(self, query: str, limit: int = 8) -> list[dict]:
        """利用 SQLite FTS5 在已缓存网页库中做离线全文检索（不耗流量、不耗额度）。"""
        cleaned = (query or "").strip()
        if not cleaned:
            return []
        terms = [t for t in re.split(r"[\s,，。;；、/|]+", cleaned) if len(t.strip()) >= 2]
        if not terms:
            terms = [cleaned]
        results: list[dict] = []
        with self.lock:
            rows = []
            if self.fts_mode != "none":
                # trigram 要求至少 3 字符词条，较短词回退 LIKE
                fts_terms = [t.replace('"', "") for t in terms if len(t) >= (3 if self.fts_mode == "trigram" else 2)]
                if fts_terms:
                    match_expr = " ".join(f'"{t}"' for t in fts_terms[:6])
                    try:
                        rows = self.conn.execute(
                            """
                            SELECT p.url, p.final_url, p.title, p.ts,
                                   snippet(page_fts, 2, '[', ']', '...', 24) AS snip,
                                   bm25(page_fts, 0.0, 4.0, 1.0) AS rank_score
                            FROM page_fts
                            JOIN page_cache p ON p.url = page_fts.url
                            WHERE page_fts MATCH ?
                            ORDER BY rank_score ASC
                            LIMIT ?
                            """,
                            (match_expr, limit),
                        ).fetchall()
                    except sqlite3.OperationalError:
                        rows = []
            if not rows:
                like_clauses = " AND ".join("(title LIKE ? OR content LIKE ?)" for _ in terms[:4])
                params: list[Any] = []
                for t in terms[:4]:
                    pat = f"%{t}%"
                    params.extend([pat, pat])
                params.append(limit)
                raw_rows = self.conn.execute(
                    f"SELECT url, final_url, title, ts, substr(content, 1, 320), 0.0 "
                    f"FROM page_cache WHERE {like_clauses} ORDER BY ts DESC LIMIT ?",
                    params,
                ).fetchall()
                rows = raw_rows
        for idx, (cache_key, final_url, title, ts, snip, _score) in enumerate(rows, 1):
            real_url = final_url or cache_key.split("|main=", 1)[0]
            pub = time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else ""
            results.append(
                {
                    "title": title or real_url,
                    "url": real_url,
                    "snippet": " ".join((snip or "").split())[:350],
                    "engine": "cache",
                    "rank": idx,
                    "published": pub,
                    "score": 0.0,
                }
            )
        return results

    def load_engine_states(self) -> dict[str, dict]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT name, cooldown_until, failures, captchas, requests, last_ok, last_error FROM engine_state"
            ).fetchall()
        return {
            row[0]: {
                "cooldown_until": float(row[1] or 0.0),
                "failures": int(row[2] or 0),
                "captchas": int(row[3] or 0),
                "requests": int(row[4] or 0),
                "last_ok": float(row[5] or 0.0),
                "last_error": str(row[6] or ""),
            }
            for row in rows
        }

    def save_engine_state(
        self,
        name: str,
        cooldown_until: float,
        failures: int,
        captchas: int,
        requests: int,
        last_ok: float,
        last_error: str,
    ) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO engine_state "
                "(name, cooldown_until, failures, captchas, requests, last_ok, last_error, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (name, cooldown_until, failures, captchas, requests, last_ok, last_error, time.time()),
            )
            self.conn.commit()

    def record_call(
        self,
        engine: str,
        query: str,
        latency: float,
        status: str,
        filtered: int = 0,
        cache_hit: int = 0,
    ) -> None:
        now = time.time()
        with self.lock:
            self.conn.execute(
                "INSERT INTO call_log (ts, engine, query, latency, status, filtered, cache_hit) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (now, engine, query[:200], float(latency), status, int(filtered), int(cache_hit)),
            )
            self._log_writes += 1
            if self._log_writes % 200 == 0:
                self.conn.execute("DELETE FROM call_log WHERE ts < ?", (now - 35 * 86400,))
            self.conn.commit()

    def stats_month(self) -> dict[str, int]:
        lt = time.localtime()
        month_start = time.mktime((lt.tm_year, lt.tm_mon, 1, 0, 0, 0, 0, 0, -1))
        with self.lock:
            rows = self.conn.execute(
                """
                SELECT engine, COUNT(*) AS calls
                FROM call_log
                WHERE cache_hit = 0 AND ts >= ?
                GROUP BY engine
                """,
                (month_start,),
            ).fetchall()
        return {row[0]: int(row[1] or 0) for row in rows}

    def stats_24h(self) -> dict[str, dict]:
        cutoff = time.time() - 86400
        with self.lock:
            rows = self.conn.execute(
                """
                SELECT engine,
                       COUNT(*) AS calls,
                       SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok_cnt,
                       SUM(CASE WHEN status = 'captcha' THEN 1 ELSE 0 END) AS cap_cnt,
                       AVG(CASE WHEN cache_hit = 0 THEN latency ELSE NULL END) AS avg_lat
                FROM call_log
                WHERE ts >= ?
                GROUP BY engine
                """,
                (cutoff,),
            ).fetchall()
            lat_rows = self.conn.execute(
                """
                SELECT engine, latency
                FROM call_log
                WHERE ts >= ? AND cache_hit = 0 AND latency > 0
                ORDER BY engine, latency ASC
                """,
                (cutoff,),
            ).fetchall()
        lat_map: dict[str, list[float]] = {}
        for eng, lat in lat_rows:
            lat_map.setdefault(eng, []).append(float(lat))
        return {
            row[0]: {
                "calls": int(row[1] or 0),
                "ok": int(row[2] or 0),
                "captchas": int(row[3] or 0),
                "avg_latency": float(row[4] or 0.0),
                "p50_latency": _percentile(lat_map.get(row[0], []), 0.5),
                "p90_latency": _percentile(lat_map.get(row[0], []), 0.9),
            }
            for row in rows
        }

    def stats(self) -> str:
        with self.lock:
            pages = self.conn.execute("SELECT COUNT(*) FROM page_cache").fetchone()[0]
            searches = self.conn.execute("SELECT COUNT(*) FROM search_cache").fetchone()[0]
        size = self.path.stat().st_size if self.path.exists() else 0
        return f"{pages} pages / {searches} searches / {size / 1024:.1f} KB (fts5={self.fts_mode})"

    def set_meta(self, key: str, value: str) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (key, str(value)),
            )
            self.conn.commit()

    def get_meta(self, key: str, default: str = "") -> str:
        with self.lock:
            row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row[0]) if row and row[0] is not None else default
