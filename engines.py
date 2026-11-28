#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""搜索引擎适配、TokenBucket 限速、熔断状态与 SearXNG 容器生命周期。"""

from __future__ import annotations

import html as html_lib
import json
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from http.cookiejar import CookieJar
from typing import Any, Callable

from config import (
    API_URL,
    ENGINE_LIMITS,
    ENGINE_TIMEOUTS,
    FAST_ENGINES,
    MAX_ATTEMPTS,
    REQUEST_TIMEOUT,
    SEARXNG_AUTOSTART,
    SEARXNG_CONTAINER,
    SEARXNG_IDLE_STOP,
    SEARXNG_START_TIMEOUT,
    SEARXNG_URL,
    UA_CHROME,
    UA_IPHONE,
    UPSTREAM_COUNT,
    WEBSEARCH_PROXY,
    NoRedirectHandler,
    assert_public_url,
    browser_headers,
    canonical_url,
    clean_baidu_snippet,
    clean_snippet,
    decode_body,
    direct_opener,
    http_get,
    load_key,
    load_tavily_key,
    log,
    proxy_available,
    text_of,
)
from fusion import is_relevant
from reader import fragment_text


class CaptchaError(RuntimeError):
    pass


class ProxyOfflineError(RuntimeError):
    pass


class TokenBucket:
    def __init__(self, min_interval: float, capacity: float, refill_per_min: float) -> None:
        self.min_interval = float(min_interval)
        self.capacity = float(capacity)
        self.refill_per_sec = float(refill_per_min) / 60.0
        self.tokens = float(capacity)
        self.last = time.monotonic()
        self.last_request: float | None = None
        self.lock = threading.Lock()

    def try_acquire(self, wait_max: float = 0.0) -> tuple[bool, float]:
        """返回 (是否拿到, 需要等待的秒数)。wait_max 内可以 sleep 等待。"""
        with self.lock:
            now = time.monotonic()
            self.tokens = min(self.capacity, self.tokens + (now - self.last) * self.refill_per_sec)
            self.last = now
            wait = 0.0 if self.last_request is None else max(0.0, self.last_request + self.min_interval - now)
            if wait <= 0 and self.tokens >= 1.0:
                self.tokens -= 1.0
                self.last_request = now
                return True, 0.0
            if wait <= 0 and self.refill_per_sec > 0:
                wait = (1.0 - self.tokens) / self.refill_per_sec
            if wait > wait_max:
                return False, wait
            if wait > 0:
                time.sleep(wait)
            now = time.monotonic()
            self.tokens = min(self.capacity, self.tokens + (now - self.last) * self.refill_per_sec)
            self.last = now
            self.tokens -= 1.0
            self.last_request = now
            return True, 0.0


_cache_getter: Callable[[], Any] | None = None


def set_cache_getter(getter: Callable[[], Any]) -> None:
    global _cache_getter
    _cache_getter = getter


def _persist_engine_state(
    name: str,
    cooldown_until: float,
    failures: int,
    captchas: int,
    requests: int,
    last_ok: float,
    last_error: str,
) -> None:
    if _cache_getter is None:
        return
    try:
        cache = _cache_getter()
        if cache is not None:
            cache.save_engine_state(name, cooldown_until, failures, captchas, requests, last_ok, last_error)
    except Exception:
        pass


class EngineState:
    def __init__(self, name: str) -> None:
        cfg = ENGINE_LIMITS[name]
        self.name = name
        self.bucket = TokenBucket(cfg["min_interval"], cfg["capacity"], cfg["refill_per_min"])
        self.cooldown_until = 0.0
        self.failures = 0
        self.captchas = 0
        self.requests = 0
        self.consecutive_empty = 0
        self.last_ok = 0.0
        self.last_error = ""
        self.lock = threading.Lock()

    def ready(self) -> tuple[bool, float]:
        with self.lock:
            now = time.time()
            if self.cooldown_until > now:
                return False, self.cooldown_until - now
            return True, 0.0

    def on_success(self) -> None:
        with self.lock:
            self.failures = 0
            self.consecutive_empty = 0
            self.requests += 1
            self.last_ok = time.time()
            self.last_error = ""
            snapshot = (
                self.name,
                self.cooldown_until,
                self.failures,
                self.captchas,
                self.requests,
                self.last_ok,
                self.last_error,
            )
        _persist_engine_state(*snapshot)

    def on_empty(self, message: str = "") -> int:
        with self.lock:
            self.requests += 1
            self.consecutive_empty += 1
            empty_count = self.consecutive_empty
            if empty_count >= 2 and message:
                self.last_error = message[:200]
            snapshot = (
                self.name,
                self.cooldown_until,
                self.failures,
                self.captchas,
                self.requests,
                self.last_ok,
                self.last_error,
            )
        _persist_engine_state(*snapshot)
        return empty_count

    def on_error(self, message: str, captcha: bool = False) -> None:
        with self.lock:
            self.requests += 1
            self.failures += 1
            self.last_error = message[:200]
            if captcha:
                self.captchas += 1
                cooldown_sec = 5 * 60 if self.name == "ddg" else 15 * 60
                self.cooldown_until = time.time() + cooldown_sec
            elif self.failures >= 3:
                self.cooldown_until = time.time() + 5 * 60
            snapshot = (
                self.name,
                self.cooldown_until,
                self.failures,
                self.captchas,
                self.requests,
                self.last_ok,
                self.last_error,
            )
        _persist_engine_state(*snapshot)


STATES = {name: EngineState(name) for name in ENGINE_LIMITS}
COOKIE_JARS: dict[str, CookieJar] = {name: CookieJar() for name in ("baidu", "sogou", "quark")}
LAST_WARMUP: dict[str, float] = {}

_last_free_use = 0.0
_idle_thread: threading.Thread | None = None
_state_lock = threading.Lock()


def load_persisted_states(cache: Any) -> None:
    if cache is None:
        return
    try:
        saved = cache.load_engine_states()
    except Exception:
        return
    now = time.time()
    for name, data in saved.items():
        state = STATES.get(name)
        if state is None:
            continue
        with state.lock:
            state.cooldown_until = data["cooldown_until"] if data["cooldown_until"] > now else 0.0
            state.failures = data["failures"] if state.cooldown_until > now else 0
            state.captchas = data["captchas"]
            state.requests = data["requests"]
            state.last_ok = data["last_ok"]
            state.last_error = data["last_error"]


def warmup(engine: str, url: str) -> None:
    """每个引擎 30 分钟只预热一次，拿 cookie；失败不影响搜索。"""
    now = time.time()
    if now - LAST_WARMUP.get(engine, 0.0) < 1800:
        return
    LAST_WARMUP[engine] = now
    try:
        http_get(
            url,
            headers=browser_headers(),
            timeout=min(10.0, REQUEST_TIMEOUT),
            cookie_jar=COOKIE_JARS.get(engine),
            allow_proxy=False,
        )
    except Exception:
        pass


def is_captcha_url(url: str) -> bool:
    lowered = url.lower()
    return any(marker in lowered for marker in ("wappass", "captcha", "seccaptcha", "antip=", "verify"))


CHALLENGE_MARKERS = (
    "_____tmd_____/punish",
    'action":"captcha"',
    "x5secdata",
    "rgv587_flag",
    "wappass",
    "seccaptcha",
    "antip=web_sh2",
    "访问过于频繁",
    "请输入验证码",
)


def is_challenge_body(body: str) -> bool:
    lowered = body.lower()
    return any(marker.lower() in lowered for marker in CHALLENGE_MARKERS)


# ---------------------------------------------------------------- SearXNG / 360

_SEARXNG_HINT_CACHE: dict[str, Any] = {"ts": None, "ok": False}
_SEARXNG_HINT_LOCK = threading.Lock()


def searxng_alive(timeout: float = 1.5) -> bool:
    try:
        with direct_opener().open(SEARXNG_URL + "/config", timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def searxng_ready_hint(force: bool = False) -> bool:
    now = time.monotonic()
    with _SEARXNG_HINT_LOCK:
        cached_ts = _SEARXNG_HINT_CACHE["ts"]
        if not force and cached_ts is not None and now - cached_ts < 30.0:
            return bool(_SEARXNG_HINT_CACHE["ok"])
    if searxng_alive(timeout=0.5):
        ok = True
    elif not SEARXNG_AUTOSTART:
        ok = False
    else:
        ok = bool(shutil.which("docker"))
    with _SEARXNG_HINT_LOCK:
        _SEARXNG_HINT_CACHE["ts"] = now
        _SEARXNG_HINT_CACHE["ok"] = ok
    return ok


def ensure_searxng() -> tuple[bool, str]:
    if searxng_alive():
        return True, "running"
    if not SEARXNG_AUTOSTART:
        return False, "容器未运行且已禁用自动拉起（SEARXNG_AUTOSTART=0）"
    try:
        proc = subprocess.run(
            ["docker", "start", SEARXNG_CONTAINER],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=SEARXNG_START_TIMEOUT,
        )
    except FileNotFoundError:
        return False, "docker 命令不存在"
    except subprocess.TimeoutExpired:
        return False, f"docker start {SEARXNG_CONTAINER} 超时"
    if proc.returncode != 0:
        return False, (
            f"启动容器失败（docker start {SEARXNG_CONTAINER}）：{(proc.stdout or '') + (proc.stderr or '')}".strip()[:200]
        )
    deadline = time.time() + SEARXNG_START_TIMEOUT
    while time.time() < deadline:
        if searxng_alive(timeout=1.0):
            return True, "started"
        time.sleep(0.5)
    return False, f"容器已启动但 {SEARXNG_START_TIMEOUT:.0f}s 内未能访问 {SEARXNG_URL}"


def start_idle_watch() -> None:
    global _idle_thread
    if SEARXNG_IDLE_STOP <= 0:
        return
    with _state_lock:
        if _idle_thread is None or not _idle_thread.is_alive():
            if searxng_alive(timeout=1.0):
                _touch_free_use()
            _idle_thread = threading.Thread(target=_idle_watch, name="searxng-idle-watch", daemon=True)
            _idle_thread.start()


def _touch_free_use() -> None:
    global _last_free_use
    now = time.time()
    _last_free_use = now
    if _cache_getter is not None:
        try:
            cache = _cache_getter()
            if cache is not None:
                cache.set_meta("last_free_use", f"{now:.3f}")
        except Exception:
            pass


def _shared_last_free_use() -> float:
    last_use = _last_free_use
    if _cache_getter is not None:
        try:
            cache = _cache_getter()
            if cache is not None:
                raw = cache.get_meta("last_free_use", "")
                if raw:
                    last_use = max(last_use, float(raw))
        except Exception:
            pass
    return last_use


def _idle_watch() -> None:
    global _last_free_use
    while True:
        time.sleep(30)
        last_use = _shared_last_free_use()
        idle_for = time.time() - last_use if last_use else 0.0
        if last_use and idle_for > SEARXNG_IDLE_STOP:
            try:
                proc = subprocess.run(
                    ["docker", "ps", "-q", "--filter", f"name=^{SEARXNG_CONTAINER}$"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                )
            except Exception:
                _last_free_use = 0.0
                continue
            if proc.returncode == 0 and proc.stdout.strip():
                log(f"idle {idle_for:.0f}s > {SEARXNG_IDLE_STOP:.0f}s, stopping container {SEARXNG_CONTAINER}")
                try:
                    subprocess.run(["docker", "stop", SEARXNG_CONTAINER], capture_output=True, timeout=30)
                except Exception:
                    pass
            _last_free_use = 0.0
            if _cache_getter is not None:
                try:
                    cache = _cache_getter()
                    if cache is not None:
                        cache.set_meta("last_free_use", "0")
                except Exception:
                    pass


def searxng_search(
    query: str,
    count: int,
    page: int = 1,
    freshness: str = "all",
    site: str = "",
    lang: str = "",
    timeout: float = REQUEST_TIMEOUT,
) -> list[dict]:
    ok, note = ensure_searxng()
    if not ok:
        raise RuntimeError(note)
    q = f"{query} site:{site}" if (site and f"site:{site}".lower() not in query.lower()) else query
    params: dict[str, str] = {"q": q, "format": "json", "pageno": str(page), "engines": "360search"}
    if freshness and freshness != "all":
        params["time_range"] = freshness
    if lang:
        params["language"] = lang
    url = f"{SEARXNG_URL}/search?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with direct_opener().open(req, timeout=timeout) as resp:
            payload = json.loads(decode_body(resp.read()))
    except Exception as exc:
        raise RuntimeError(f"SearXNG 查询失败：{type(exc).__name__}: {exc}") from exc
    _touch_free_use()

    results: list[dict] = []
    seen: set[str] = set()
    for item in payload.get("results") or []:
        url_value = (item.get("url") or "").strip()
        if not url_value or canonical_url(url_value) in seen:
            continue
        seen.add(canonical_url(url_value))
        results.append(
            {
                "title": (item.get("title") or "").strip(),
                "url": url_value,
                "snippet": (item.get("content") or "").strip(),
                "engine": "so360",
                "rank": len(results) + 1,
                "published": (item.get("publishedDate") or "").strip(),
                "score": float(item.get("score") or 0.0),
            }
        )
        if len(results) >= count:
            break
    return results


# ---------------------------------------------------------------- 夸克

def quark_search(query: str, count: int, page: int = 1, timeout: float = REQUEST_TIMEOUT, **_ignored: Any) -> list[dict]:
    params = {"q": query}
    if page > 1:
        params["page"] = str(page)
    url = "https://quark.sm.cn/s?" + urllib.parse.urlencode(params)
    headers = browser_headers()
    headers["User-Agent"] = UA_IPHONE
    headers["Referer"] = "https://quark.sm.cn/"
    status, final, _headers, raw = http_get(
        url,
        headers=headers,
        timeout=timeout,
        cookie_jar=None,
        allow_proxy=False,
    )
    if is_captcha_url(final):
        raise CaptchaError(f"夸克跳转到验证页：{final[:120]}")
    body = decode_body(raw)
    if is_challenge_body(body):
        raise CaptchaError("夸克返回 JS 验证页（action=captcha）")
    results: list[dict] = []
    seen: set[str] = set()
    for match in re.finditer(r"<a\b([^>]*)>(.*?)</a>", body, re.S | re.I):
        attrs, inner = match.group(1), match.group(2)
        if "qk-link-wrapper" not in attrs:
            continue
        href_match = re.search(r'href=["\']([^"\']+)', attrs, re.I)
        if not href_match:
            continue
        href = html_lib.unescape(href_match.group(1)).strip()
        title = text_of(inner)
        if not href.startswith("http") or "quark.sm.cn" in href:
            continue
        if len(title) < 4 or title in ("查看更多", "展开", "相关搜索"):
            continue
        canon = canonical_url(href)
        if canon in seen:
            continue
        seen.add(canon)
        tail = body[match.end() : match.end() + 2000]
        para = re.search(r'<[^>]*class="[^"]*qk-paragraph[^"]*"[^>]*>(.*?)</', tail, re.S | re.I)
        snippet = clean_snippet(fragment_text(para.group(1)))[:400] if para else ""
        results.append(
            {
                "title": title,
                "url": href,
                "snippet": snippet,
                "engine": "quark",
                "rank": len(results) + 1,
                "published": "",
                "score": 0.0,
            }
        )
        if len(results) >= count:
            break
    _touch_free_use()
    return results


# ---------------------------------------------------------------- 百度 / 搜狗

def resolve_baidu_url(url: str, timeout: float = 2.5) -> str:
    if "baidu.com/link?" not in url.lower():
        return url
    handlers: list[Any] = [
        urllib.request.ProxyHandler({}),
        NoRedirectHandler(),
    ]
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers={"User-Agent": UA_CHROME}, method="HEAD")
    loc = ""
    try:
        with opener.open(req, timeout=timeout) as resp:
            loc = resp.headers.get("Location") or ""
    except urllib.error.HTTPError as exc:
        if exc.code in (301, 302, 303, 307, 308):
            loc = (exc.headers or {}).get("Location") or ""
    except Exception:
        return url
    if not loc:
        return url
    loc = urllib.parse.urljoin(url, loc.strip())
    if not loc.startswith("http") or "baidu.com/link?" in loc.lower():
        return url
    try:
        assert_public_url(loc)
    except Exception:
        return url
    return loc


def baidu_search(query: str, count: int, page: int = 1, timeout: float = REQUEST_TIMEOUT, **_ignored: Any) -> list[dict]:
    warmup("baidu", "https://www.baidu.com/")
    pn = max(0, (page - 1) * 20)
    params = {"wd": query, "rn": "20", "pn": str(pn)}
    url = "https://www.baidu.com/s?" + urllib.parse.urlencode(params)
    status, final, _headers, raw = http_get(
        url,
        headers=browser_headers(),
        timeout=timeout,
        cookie_jar=COOKIE_JARS["baidu"],
        allow_proxy=False,
    )
    if is_captcha_url(final):
        raise CaptchaError(f"百度跳转到验证页：{final[:120]}")
    body = decode_body(raw)
    if is_challenge_body(body):
        raise CaptchaError("百度返回安全验证页")
    results: list[dict] = []
    seen: set[str] = set()
    block_starts = [
        match.start()
        for match in re.finditer(r'<div[^>]*class="[^"]*c-container[^"]*"', body, re.I)
    ]
    for index, block_start in enumerate(block_starts):
        block_end = block_starts[index + 1] if index + 1 < len(block_starts) else min(len(body), block_start + 6000)
        block = body[block_start:block_end]
        opening_end = block.find(">")
        opening = block[: opening_end + 1] if opening_end != -1 else block[:600]
        h3 = re.search(r"<h3[^>]*>(.*?)</h3>", block, re.S | re.I)
        if not h3:
            continue
        anchor = re.search(r"<a\b([^>]*)>(.*?)</a>", h3.group(1), re.S | re.I)
        if not anchor:
            continue
        href_match = re.search(r'href=["\']([^"\']+)', anchor.group(1), re.I)
        if not href_match:
            continue
        href = html_lib.unescape(href_match.group(1)).strip()
        if href.startswith("/"):
            href = urllib.parse.urljoin("https://www.baidu.com/", href)
        mu_match = re.search(r'\bmu="([^"]+)"', opening, re.I)
        if mu_match:
            mu = html_lib.unescape(mu_match.group(1)).strip()
            if mu.startswith("http") and not any(
                marker in mu for marker in ("baidu.com/link", "wenku.baidu.com/search", "baidu.com/s?")
            ):
                href = mu
        title = text_of(anchor.group(2))
        if not href.startswith("http") or len(title) < 4:
            continue
        if any(domain in href for domain in ("image.baidu.com", "video.baidu.com", "map.baidu.com")):
            continue
        if any(word in title for word in ("大家还在搜", "相关搜索", "百度热搜", "百度图片", "百度视频")):
            continue
        canon = canonical_url(href)
        if canon in seen:
            continue
        seen.add(canon)
        summary_match = re.search(r'"summary"\s*:\s*"((?:[^"\\]|\\.)*)"', block)
        snippet = ""
        if summary_match:
            try:
                snippet = json.loads('"' + summary_match.group(1) + '"')
            except Exception:
                snippet = summary_match.group(1)
            snippet = clean_snippet(fragment_text(snippet))
        if not snippet:
            snippet = clean_baidu_snippet(fragment_text(block), title)
        results.append(
            {
                "title": title,
                "url": href,
                "snippet": snippet[:400],
                "engine": "baidu",
                "rank": len(results) + 1,
                "published": "",
                "score": 0.0,
            }
        )
        if len(results) >= count:
            break
    resolve_deadline = time.monotonic() + 4.0
    resolved_count = 0
    deduped: list[dict] = []
    seen_resolved: set[str] = set()
    for item in results:
        if resolved_count < 5 and "baidu.com/link?" in item["url"].lower():
            remaining = resolve_deadline - time.monotonic()
            if remaining > 0.3:
                item["url"] = resolve_baidu_url(item["url"], timeout=min(2.5, remaining))
                resolved_count += 1
        canon = canonical_url(item["url"])
        if canon in seen_resolved:
            continue
        seen_resolved.add(canon)
        item["rank"] = len(deduped) + 1
        deduped.append(item)
    _touch_free_use()
    return deduped


def sogou_search(query: str, count: int, page: int = 1, timeout: float = REQUEST_TIMEOUT, **_ignored: Any) -> list[dict]:
    warmup("sogou", "https://www.sogou.com/")
    params = {"query": query}
    if page > 1:
        params["page"] = str(page)
    url = "https://www.sogou.com/web?" + urllib.parse.urlencode(params)
    headers = browser_headers()
    headers["Referer"] = "https://www.sogou.com/"
    status, final, _headers, raw = http_get(
        url,
        headers=headers,
        timeout=timeout,
        cookie_jar=COOKIE_JARS["sogou"],
        allow_proxy=False,
    )
    if is_captcha_url(final):
        raise CaptchaError(f"搜狗跳转到验证页：{final[:120]}")
    body = decode_body(raw)
    if is_challenge_body(body):
        raise CaptchaError("搜狗返回验证码页")
    results: list[dict] = []
    seen: set[str] = set()
    for match in re.finditer(r"<h3[^>]*>(.*?)</h3>", body, re.S | re.I):
        block = match.group(1)
        anchor = re.search(r"<a\b([^>]*)>(.*?)</a>", block, re.S | re.I)
        if not anchor:
            continue
        href_match = re.search(r'href=["\']([^"\']+)', anchor.group(1), re.I)
        if not href_match:
            continue
        href = html_lib.unescape(href_match.group(1)).strip()
        if href.startswith("/"):
            href = urllib.parse.urljoin("https://www.sogou.com/", href)
        title = text_of(anchor.group(2))
        if not href.startswith("http") or len(title) < 4:
            continue
        if any(word in title for word in ("相关搜索", "搜狗百科", "大家还在搜")):
            continue
        canon = canonical_url(href)
        if canon in seen:
            continue
        seen.add(canon)
        tail = body[match.end() : match.end() + 1200]
        summary = re.search(r'<[^>]*class="[^"]*(?:summary|str-text-info|space-txt)[^"]*"[^>]*>(.*?)</', tail, re.S | re.I)
        snippet = clean_snippet(fragment_text(summary.group(1)))[:400] if summary else clean_snippet(fragment_text(tail))[:240]
        results.append(
            {
                "title": title,
                "url": href,
                "snippet": snippet,
                "engine": "sogou",
                "rank": len(results) + 1,
                "published": "",
                "score": 0.0,
            }
        )
        if len(results) >= count:
            break
    _touch_free_use()
    return results


# ---------------------------------------------------------------- 校内网关 & arXiv

def search_upstream(query: str) -> list[dict]:
    key = load_key()
    if not key:
        raise RuntimeError("未配置 API key：请在 MCP 配置的 env 里设置 NUAA_API_KEY，或在脚本同目录放 key.txt")

    body = json.dumps({"query": query, "count": UPSTREAM_COUNT}, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": f"Bearer {key}",
    }
    opener = direct_opener()
    last_error: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        req = urllib.request.Request(API_URL, data=body, headers=headers, method="POST")
        try:
            with opener.open(req, timeout=REQUEST_TIMEOUT) as resp:
                payload = json.loads(decode_body(resp.read()))
            return (payload.get("data") or {}).get("results") or []
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500 and exc.code != 429:
                log(f"upstream rejected request without retry: HTTP {exc.code}")
                raise RuntimeError(f"校内网关拒绝请求（HTTP {exc.code}）") from exc
            last_error = exc
            log(f"attempt {attempt}/{MAX_ATTEMPTS} failed: {type(exc).__name__}: {exc}")
            if attempt < MAX_ATTEMPTS:
                time.sleep(min(1.5 * attempt, 4.0))
        except Exception as exc:
            last_error = exc
            log(f"attempt {attempt}/{MAX_ATTEMPTS} failed: {type(exc).__name__}: {exc}")
            if attempt < MAX_ATTEMPTS:
                time.sleep(min(1.5 * attempt, 4.0))
    raise RuntimeError(f"搜索失败（已重试 {MAX_ATTEMPTS} 次）：{last_error}")


def school_search(query: str, count: int, **_: Any) -> list[dict]:
    raw_results = search_upstream(query)
    results: list[dict] = []
    seen_titles: set[str] = set()
    for item in raw_results[: min(count, UPSTREAM_COUNT)]:
        url_value = (item.get("url") or "").strip()
        title = (item.get("title") or "").strip()
        if not url_value or not title:
            continue
        title_key = re.sub(r"[\s\W_]+", "", title.lower())[:80]
        if title_key in seen_titles:
            continue
        seen_titles.add(title_key)
        results.append(
            {
                "title": title,
                "url": url_value,
                "snippet": (item.get("snippet") or item.get("summary") or "").strip(),
                "engine": "school",
                "rank": len(results) + 1,
                "published": (item.get("publishedAt") or item.get("date") or "").strip(),
                "score": 0.0,
            }
        )
    return results


def _build_arxiv_query(query: str) -> str:
    cleaned = " ".join(str(query or "").split()).strip()
    if not cleaned:
        return ""
    if '"' in cleaned or re.search(r"\b(?:all|ti|au|abs|co|jr|cat|rn|id):", cleaned, re.I):
        return cleaned
    tokens = [tok for tok in re.split(r"\s+", cleaned.replace('"', " ")) if tok]
    if not tokens:
        return cleaned
    if len(tokens) == 1:
        return f"all:{tokens[0]}"
    return " AND ".join(f"all:{tok}" for tok in tokens)


def arxiv_search(query: str, count: int, timeout: float = REQUEST_TIMEOUT, **_: Any) -> list[dict]:
    params = {"search_query": _build_arxiv_query(query), "start": "0", "max_results": str(count)}
    url = "https://export.arxiv.org/api/query?" + urllib.parse.urlencode(params)
    status, final, _headers, raw = http_get(url, headers={"User-Agent": UA_CHROME}, timeout=timeout, allow_proxy=True)
    if status >= 400:
        raise RuntimeError(f"arXiv HTTP {status}")
    root = ET.fromstring(decode_body(raw))
    ns = {"a": "http://www.w3.org/2005/Atom"}
    results: list[dict] = []
    for entry in root.findall("a:entry", ns):
        title = " ".join((entry.findtext("a:title", "", ns) or "").split())
        summary = " ".join((entry.findtext("a:summary", "", ns) or "").split())
        link = (entry.findtext("a:id", "", ns) or "").strip()
        published = (entry.findtext("a:published", "", ns) or "")[:10]
        if not link:
            continue
        results.append(
            {
                "title": title,
                "url": link,
                "snippet": summary[:500],
                "engine": "arxiv",
                "rank": len(results) + 1,
                "published": published,
                "score": 0.0,
            }
        )
        if len(results) >= count:
            break
    return results


# ---------------------------------------------------------------- DuckDuckGo / Tavily

def _unwrap_ddg_url(href: str) -> str:
    href = html_lib.unescape(href).strip()
    if href.startswith("//"):
        href = "https:" + href
    elif href.startswith("/"):
        href = urllib.parse.urljoin("https://html.duckduckgo.com/", href)
    if "uddg=" in href:
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(href).query)
        if qs.get("uddg"):
            return qs["uddg"][0]
    return href


def parse_ddg_html(body: str, count: int) -> list[dict]:
    anchors = re.findall(
        r'<a\b[^>]*class=["\'][^"\']*result__a[^"\']*["\'][^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>'
        r'|<a\b[^>]*href=["\']([^"\']+)["\'][^>]*class=["\'][^"\']*result__a[^"\']*["\'][^>]*>(.*?)</a>',
        body,
        re.S | re.I,
    )
    snippets = re.findall(
        r'<a\b[^>]*class=["\'][^"\']*result__snippet[^"\']*["\'][^>]*>(.*?)</a>',
        body,
        re.S | re.I,
    )
    if not anchors:
        anchors = re.findall(
            r'<a\b[^>]*class=["\'][^"\']*result-link[^"\']*["\'][^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>'
            r'|<a\b[^>]*href=["\']([^"\']+)["\'][^>]*class=["\'][^"\']*result-link[^"\']*["\'][^>]*>(.*?)</a>',
            body,
            re.S | re.I,
        )
        snippets = re.findall(
            r'<td\b[^>]*class=["\'][^"\']*result-snippet[^"\']*["\'][^>]*>(.*?)</td>',
            body,
            re.S | re.I,
        )

    results: list[dict] = []
    seen: set[str] = set()
    for idx, groups in enumerate(anchors):
        raw_href = groups[0] or groups[2]
        raw_title = groups[1] or groups[3]
        url_value = _unwrap_ddg_url(raw_href)
        title = text_of(raw_title)
        if not url_value.startswith("http") or "duckduckgo.com/y.js" in url_value or len(title) < 2:
            continue
        canon = canonical_url(url_value)
        if canon in seen:
            continue
        seen.add(canon)
        raw_snip = snippets[idx] if idx < len(snippets) else ""
        snippet = clean_snippet(fragment_text(raw_snip))[:400] if raw_snip else ""
        results.append(
            {
                "title": title,
                "url": url_value,
                "snippet": snippet,
                "engine": "ddg",
                "rank": len(results) + 1,
                "published": "",
                "score": 0.0,
            }
        )
        if len(results) >= count:
            break
    return results


def ddg_search(
    query: str,
    count: int,
    page: int = 1,
    freshness: str = "all",
    timeout: float = REQUEST_TIMEOUT,
    **_: Any,
) -> list[dict]:
    if not proxy_available():
        raise ProxyOfflineError(f"本地代理 {WEBSEARCH_PROXY} 未开启")
    proxies = {"http": WEBSEARCH_PROXY, "https": WEBSEARCH_PROXY}
    df_map = {"day": "d", "week": "w", "month": "m", "year": "y"}
    df_val = df_map.get((freshness or "all").lower(), "")
    status = 200
    body = ""
    try:
        from curl_cffi import requests as c_req  # type: ignore

        form_data = {"q": query, "kl": ""}
        if df_val:
            form_data["df"] = df_val
        resp = c_req.post(
            "https://html.duckduckgo.com/html/",
            data=form_data,
            proxies=proxies,
            impersonate="chrome124",
            timeout=timeout,
        )
        status = int(resp.status_code)
        body = resp.text or ""
    except ImportError:
        lite_params = {"q": query}
        if df_val:
            lite_params["df"] = df_val
        url = "https://lite.duckduckgo.com/lite/?" + urllib.parse.urlencode(lite_params)
        status, _final, _headers, raw = http_get(
            url,
            headers=browser_headers("en-US"),
            timeout=timeout,
            allow_proxy=True,
        )
        body = decode_body(raw)

    lowered = body.lower()
    if status == 202 or any(
        marker in lowered for marker in ("anomaly.js", "botnet", "challenge-form", "unfortunately, bots")
    ):
        raise CaptchaError(f"DuckDuckGo 返回反爬挑战页（HTTP {status}）")
    if status >= 400:
        raise RuntimeError(f"DuckDuckGo HTTP {status}")
    return parse_ddg_html(body, count)


def tavily_search(
    query: str,
    count: int,
    freshness: str = "all",
    site: str = "",
    include_domains: list[str] | None = None,
    timeout: float = REQUEST_TIMEOUT,
    **_: Any,
) -> list[dict]:
    key = load_tavily_key()
    if not key:
        raise RuntimeError("未配置 Tavily Key：可设置 TAVILY_API_KEY 或在同目录放 tavily_key.txt")
    req_payload: dict[str, Any] = {
        "query": query,
        "max_results": min(count, 10),
        "search_depth": "basic",
    }
    if freshness in ("day", "week", "month", "year"):
        req_payload["time_range"] = freshness
    domains: list[str] = []
    for d in include_domains or []:
        ds = str(d).strip()
        if ds and ds not in domains:
            domains.append(ds)
    if site and site.strip() not in domains:
        domains.append(site.strip())
    if domains:
        req_payload["include_domains"] = domains
    body = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        "https://api.tavily.com/search",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {key}",
        },
        method="POST",
    )
    opener = direct_opener(allow_proxy=True)
    with opener.open(req, timeout=timeout) as resp:
        payload = json.loads(decode_body(resp.read()))
    results: list[dict] = []
    seen: set[str] = set()
    for item in payload.get("results") or []:
        url_value = (item.get("url") or "").strip()
        title = (item.get("title") or "").strip()
        if not url_value or not title or canonical_url(url_value) in seen:
            continue
        seen.add(canonical_url(url_value))
        results.append(
            {
                "title": title,
                "url": url_value,
                "snippet": (item.get("content") or "").strip()[:400],
                "engine": "tavily",
                "rank": len(results) + 1,
                "published": (item.get("published_date") or "").strip(),
                "score": float(item.get("score") or 0.0),
            }
        )
        if len(results) >= count:
            break
    return results


ENGINE_FUNCS = {
    "so360": searxng_search,
    "ddg": ddg_search,
    "tavily": tavily_search,
    "quark": quark_search,
    "baidu": baidu_search,
    "sogou": sogou_search,
    "school": school_search,
    "arxiv": arxiv_search,
}


def run_engine(
    engine: str,
    query: str,
    count: int,
    page: int,
    freshness: str,
    site: str,
    lang: str,
    include_domains: list[str] | None = None,
) -> dict:
    started = time.time()
    state = STATES[engine]
    ready, retry_after = state.ready()
    if not ready:
        return {
            "engine": engine,
            "results": [],
            "status": "cooling",
            "message": f"冷却中，约 {retry_after:.0f}s 后可用",
            "retry_after": retry_after,
            "filtered": 0,
            "elapsed": 0.0,
        }
    if engine == "ddg" and not proxy_available():
        return {
            "engine": engine,
            "results": [],
            "status": "proxy_offline",
            "message": f"本地代理 {WEBSEARCH_PROXY} 未开启，已跳过 ddg",
            "retry_after": 0.0,
            "filtered": 0,
            "elapsed": 0.0,
        }
    wait_max = 2.0 if engine in FAST_ENGINES else 0.0
    acquired, wait = state.bucket.try_acquire(wait_max=wait_max)
    if not acquired:
        return {
            "engine": engine,
            "results": [],
            "status": "rate_limited",
            "message": f"限速等待约 {wait:.0f}s；可换引擎或降低 count",
            "retry_after": wait,
            "filtered": 0,
            "elapsed": 0.0,
        }
    fetch_count = min(20, max(count * 2, 10))
    if engine in ("school", "tavily"):
        fetch_count = min(count, UPSTREAM_COUNT)
    effective_query = (
        f"{query} site:{site}" if (site and f"site:{site}".lower() not in query.lower()) else query
    )
    try:
        engine_timeout = ENGINE_TIMEOUTS.get(engine, REQUEST_TIMEOUT)
        if engine == "so360":
            results = ENGINE_FUNCS[engine](query, fetch_count, page, freshness, site, lang, timeout=engine_timeout)
        elif engine == "ddg":
            results = ENGINE_FUNCS[engine](
                effective_query, fetch_count, page, freshness=freshness, timeout=engine_timeout
            )
        elif engine == "tavily":
            results = ENGINE_FUNCS[engine](
                query,
                fetch_count,
                freshness=freshness,
                site=site,
                include_domains=include_domains,
                timeout=engine_timeout,
            )
        elif engine in ("quark", "baidu", "sogou"):
            results = ENGINE_FUNCS[engine](effective_query, fetch_count, page, timeout=engine_timeout)
        elif engine == "school":
            results = ENGINE_FUNCS[engine](effective_query, fetch_count, timeout=engine_timeout)
        else:
            results = ENGINE_FUNCS[engine](query, fetch_count, timeout=engine_timeout)
        filtered = 0
        for result in results:
            result["snippet"] = clean_snippet(result.get("snippet") or "")
        if engine in ("quark", "baidu", "sogou"):
            before = len(results)
            results = [
                result
                for result in results
                if is_relevant(query, f"{result.get('title', '')} {result.get('snippet', '')}")
            ]
            filtered = before - len(results)
        if engine == "so360" and len(results) == 0 and len(query.strip()) >= 3 and not site:
            empty_count = state.on_empty("连续空返，疑似 360 限流或超时")
            if empty_count >= 2:
                return {
                    "engine": engine,
                    "results": [],
                    "status": "empty",
                    "message": f"连续 {empty_count} 次空返，疑似 360 限流或超时",
                    "retry_after": 0.0,
                    "filtered": 0,
                    "elapsed": time.time() - started,
                }
        else:
            state.on_success()
        msg_parts: list[str] = []
        if filtered:
            msg_parts.append(f"已过滤 {filtered} 条低相关")
        if engine == "arxiv" and site:
            msg_parts.append("arxiv 忽略 site 参数")
        return {
            "engine": engine,
            "results": results,
            "status": "ok",
            "message": "；".join(msg_parts),
            "retry_after": 0.0,
            "filtered": filtered,
            "elapsed": time.time() - started,
        }
    except ProxyOfflineError as exc:
        return {
            "engine": engine,
            "results": [],
            "status": "proxy_offline",
            "message": str(exc),
            "retry_after": 0.0,
            "filtered": 0,
            "elapsed": time.time() - started,
        }
    except CaptchaError as exc:
        state.on_error(str(exc), captcha=True)
        return {
            "engine": engine,
            "results": [],
            "status": "captcha",
            "message": f"验证码/风控：{exc}",
            "retry_after": 300.0 if engine == "ddg" else 900.0,
            "filtered": 0,
            "elapsed": time.time() - started,
        }
    except Exception as exc:
        state.on_error(str(exc))
        return {
            "engine": engine,
            "results": [],
            "status": "error",
            "message": f"{type(exc).__name__}: {exc}",
            "retry_after": 0.0,
            "filtered": 0,
            "elapsed": time.time() - started,
        }
