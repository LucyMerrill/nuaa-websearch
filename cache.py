#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SQLite 缓存、引擎冷却持久化与 24h 调用遥测。"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path


class Cache:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self._log_writes = 0
        self._cache_writes = 0
        self.conn = sqlite3.connect(str(path), timeout=10.0, check_same_thread=False)
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS search_cache (key TEXT PRIMARY KEY, ts REAL, payload TEXT);
            CREATE TABLE IF NOT EXISTS page_cache (
                url TEXT PRIMARY KEY, ts REAL, status INTEGER, content_type TEXT,
                title TEXT, content TEXT, extractor TEXT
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
        now = time.time()
        self.conn.execute("DELETE FROM call_log WHERE ts < ?", (now - 35 * 86400,))
        self.conn.execute("DELETE FROM search_cache WHERE ts < ?", (now - 7 * 86400,))
        self.conn.execute("DELETE FROM page_cache WHERE ts < ?", (now - 7 * 86400,))
        self.conn.commit()

    def prune_expired(self, max_age_sec: float = 7 * 86400) -> None:
        cutoff = time.time() - max_age_sec
        with self.lock:
            self.conn.execute("DELETE FROM search_cache WHERE ts < ?", (cutoff,))
            self.conn.execute("DELETE FROM page_cache WHERE ts < ?", (cutoff,))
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
                self.conn.execute("DELETE FROM page_cache WHERE ts < ?", (cutoff,))
            self.conn.commit()

    def get_page(self, url: str, ttl: float) -> dict | None:
        with self.lock:
            row = self.conn.execute(
                "SELECT ts, status, content_type, title, content, extractor FROM page_cache WHERE url = ?", (url,)
            ).fetchone()
        if not row:
            return None
        ts, status, content_type, title, content, extractor = row
        if time.time() - ts > ttl:
            return None
        return {
            "status": status,
            "content_type": content_type,
            "title": title,
            "content": content,
            "extractor": extractor,
        }

    def set_page(self, url: str, status: int, content_type: str, title: str, content: str, extractor: str) -> None:
        now = time.time()
        with self.lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO page_cache (url, ts, status, content_type, title, content, extractor) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (url, now, status, content_type, title, content, extractor),
            )
            self._cache_writes += 1
            if self._cache_writes % 100 == 0:
                cutoff = now - 7 * 86400
                self.conn.execute("DELETE FROM search_cache WHERE ts < ?", (cutoff,))
                self.conn.execute("DELETE FROM page_cache WHERE ts < ?", (cutoff,))
            self.conn.commit()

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
        return {
            row[0]: {
                "calls": int(row[1] or 0),
                "ok": int(row[2] or 0),
                "captchas": int(row[3] or 0),
                "avg_latency": float(row[4] or 0.0),
            }
            for row in rows
        }

    def stats(self) -> str:
        with self.lock:
            pages = self.conn.execute("SELECT COUNT(*) FROM page_cache").fetchone()[0]
            searches = self.conn.execute("SELECT COUNT(*) FROM search_cache").fetchone()[0]
        size = self.path.stat().st_size if self.path.exists() else 0
        return f"{pages} pages / {searches} searches / {size / 1024:.1f} KB"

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
