#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v4.0 搜索引擎适配、TokenBucket 限速、半开熔断、WSL2 SearXNG 保活与多源垂直/BYOK 池。"""

from __future__ import annotations

import atexit
import datetime
import html as html_lib
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from http.cookiejar import CookieJar
from pathlib import Path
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
    SEARXNG_KEEPALIVE_IDLE,
    SEARXNG_START_CMD,
    SEARXNG_START_TIMEOUT,
    SEARXNG_STOP_CMD,
    SEARXNG_URL,
    UA_ACADEMIC,
    UA_CHROME,
    UA_IPHONE,
    UPSTREAM_COUNT,
    WEBSEARCH_PROXY,
    NoRedirectHandler,
    assert_public_url,
    browser_headers,
    canonical_url,
    choose_proxy_route,
    clean_baidu_snippet,
    clean_snippet,
    decode_body,
    direct_opener,
    http_get,
    is_english_query,
    load_exa_key,
    load_github_token,
    load_key,
    load_serper_key,
    load_tavily_key,
    log,
    proxy_available,
    record_host_route,
    text_of,
)
from fusion import is_relevant
from reader import fragment_text


class CaptchaError(RuntimeError):
    pass


class ProxyOfflineError(RuntimeError):
    pass


class SchoolNetworkError(RuntimeError):
    """校内网关明确拦截校外访问（HTTP 483）。"""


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
    """带指数退避与半开探测（Half-Open）的引擎健康状态机。"""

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
        self.half_open_probe = False
        self.lock = threading.Lock()

    def ready(self) -> tuple[bool, float]:
        with self.lock:
            now = time.time()
            if self.cooldown_until > now:
                return False, self.cooldown_until - now
            # 冷却期刚结束：进入半开态，只放行 1 个试探请求，防并发雪崩
            if self.cooldown_until > 0.0 and self.half_open_probe:
                return False, 5.0
            return True, 0.0

    def try_enter_half_open(self) -> bool:
        with self.lock:
            now = time.time()
            if self.cooldown_until > 0.0 and self.cooldown_until <= now:
                if self.half_open_probe:
                    return False
                self.half_open_probe = True
            return True

    def on_success(self) -> None:
        with self.lock:
            self.cooldown_until = 0.0
            self.failures = 0
            self.consecutive_empty = 0
            self.half_open_probe = False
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
            self.half_open_probe = False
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

    def on_error(self, message: str, captcha: bool = False, cooldown_override: float | None = None) -> None:
        with self.lock:
            was_half_open = self.half_open_probe
            self.half_open_probe = False
            self.requests += 1
            self.failures += 1
            self.last_error = message[:200]
            if cooldown_override is not None:
                self.cooldown_until = time.time() + cooldown_override
            elif captcha:
                self.captchas += 1
                base = 300 if self.name == "ddg" else 900
                mult = 2 if was_half_open else 1
                self.cooldown_until = time.time() + min(1800, base * mult)
            elif self.failures >= 3 or was_half_open:
                backoff = min(900, 60 * (2 ** min(4, max(0, self.failures - 3))))
                if was_half_open:
                    backoff = max(backoff, 300)
                self.cooldown_until = time.time() + backoff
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
_wsl_keepalive_proc: subprocess.Popen[bytes] | None = None
_wsl_keepalive_lock = threading.Lock()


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
            state.half_open_probe = False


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


# ---------------------------------------------------------------- SearXNG / WSL2 零冷启保活

_SEARXNG_HINT_CACHE: dict[str, Any] = {"ts": None, "ok": False}
_SEARXNG_HINT_LOCK = threading.Lock()


def _command_argv(command: str) -> list[str]:
    """把配置里的命令行拆成 argv（不经过 shell，避免注入）。"""
    try:
        parts = shlex.split(command, posix=False)
    except ValueError:
        parts = command.split()
    return [part[1:-1] if len(part) >= 2 and part[0] == part[-1] == '"' else part for part in parts]


def _extract_wsl_distro(start_cmd: str) -> str:
    argv = _command_argv(start_cmd)
    if not argv or not Path(argv[0]).name.lower().startswith("wsl"):
        return ""
    for i, tok in enumerate(argv):
        if tok in ("-d", "--distribution") and i + 1 < len(argv):
            return argv[i + 1]
    return "Ubuntu"


def _ensure_wsl_keepalive() -> None:
    """维持一个轻量无窗 WSL 保活句柄，避免 WSL2 在 8 秒无客户端后自动休眠导致每次冷启耗 6~9s。"""
    global _wsl_keepalive_proc
    if SEARXNG_KEEPALIVE_IDLE <= 0 or not SEARXNG_START_CMD:
        return
    distro = _extract_wsl_distro(SEARXNG_START_CMD)
    if not distro:
        return
    with _wsl_keepalive_lock:
        if _wsl_keepalive_proc is not None and _wsl_keepalive_proc.poll() is None:
            return
        cmd = ["wsl.exe", "-d", distro, "-e", "sleep", "infinity"]
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            _wsl_keepalive_proc = subprocess.Popen(cmd, **popen_kwargs)
            log(f"started WSL2 keepalive handle for distro={distro} (idle release {SEARXNG_KEEPALIVE_IDLE:.0f}s)")
        except Exception as exc:
            log(f"failed to start WSL2 keepalive: {exc}")


def _stop_wsl_keepalive() -> None:
    global _wsl_keepalive_proc
    with _wsl_keepalive_lock:
        proc = _wsl_keepalive_proc
        _wsl_keepalive_proc = None
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


atexit.register(_stop_wsl_keepalive)


def wsl_keepalive_status() -> str:
    if not _extract_wsl_distro(SEARXNG_START_CMD):
        return "n/a"
    if SEARXNG_KEEPALIVE_IDLE <= 0:
        return "disabled"
    with _wsl_keepalive_lock:
        alive = _wsl_keepalive_proc is not None and _wsl_keepalive_proc.poll() is None
    return f"{'active' if alive else 'idle'} (release after {SEARXNG_KEEPALIVE_IDLE:.0f}s)"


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
        ok = bool(SEARXNG_START_CMD) or bool(shutil.which("docker"))
    with _SEARXNG_HINT_LOCK:
        _SEARXNG_HINT_CACHE["ts"] = now
        _SEARXNG_HINT_CACHE["ok"] = ok
    return ok


def ensure_searxng() -> tuple[bool, str]:
    if searxng_alive():
        _ensure_wsl_keepalive()
        return True, "running"
    if not SEARXNG_AUTOSTART:
        return False, "SearXNG 未运行且已禁用自动拉起（SEARXNG_AUTOSTART=0）"
    if SEARXNG_START_CMD:
        argv = _command_argv(SEARXNG_START_CMD)
        label = f"启动命令 {argv[0]}" if argv else "启动命令"
        run_kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": SEARXNG_START_TIMEOUT,
        }
        if os.name == "nt":
            run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(argv, **run_kwargs)
        except FileNotFoundError:
            return False, f"启动命令不存在：{argv[0] if argv else SEARXNG_START_CMD}"
        except subprocess.TimeoutExpired:
            return False, f"{label} 超时（{SEARXNG_START_TIMEOUT:.0f}s）"
        if proc.returncode != 0:
            detail = ((proc.stdout or "") + (proc.stderr or "")).strip()[:200]
            return False, f"{label} 失败：{detail}"
        _ensure_wsl_keepalive()
    else:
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
        time.sleep(0.35)
    return False, f"启动命令已执行，但 {SEARXNG_START_TIMEOUT:.0f}s 内未能访问 {SEARXNG_URL}"


def start_idle_watch() -> None:
    global _idle_thread
    need_watch = SEARXNG_IDLE_STOP > 0 or (SEARXNG_KEEPALIVE_IDLE > 0 and bool(_extract_wsl_distro(SEARXNG_START_CMD)))
    if not need_watch:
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
        # 1) WSL2 保活句柄闲置自动释放，避免长时不用一直占内存
        if SEARXNG_KEEPALIVE_IDLE > 0 and last_use and idle_for > SEARXNG_KEEPALIVE_IDLE:
            with _wsl_keepalive_lock:
                has_ka = _wsl_keepalive_proc is not None and _wsl_keepalive_proc.poll() is None
            if has_ka:
                log(f"WSL2 keepalive idle {idle_for:.0f}s > {SEARXNG_KEEPALIVE_IDLE:.0f}s, releasing handle")
                _stop_wsl_keepalive()
        # 2) 容器/自定义停止命令闲置回收
        if SEARXNG_IDLE_STOP > 0 and last_use and idle_for > SEARXNG_IDLE_STOP:
            if SEARXNG_STOP_CMD:
                log(f"idle {idle_for:.0f}s > {SEARXNG_IDLE_STOP:.0f}s, running stop command")
                try:
                    subprocess.run(_command_argv(SEARXNG_STOP_CMD), capture_output=True, timeout=30)
                except Exception:
                    pass
            else:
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


def _simplify_query_for_360(query: str) -> str:
    """360 对复杂 OR、多组引号、6+ 段长词极易空返；空返时精简为核心关键词重试。"""
    q = re.sub(r"\b(?:OR|AND)\b", " ", query)
    q = q.replace('"', " ").replace("'", " ")
    tokens = [t for t in q.split() if t]
    if len(tokens) > 4:
        tokens = tokens[:4]
    simplified = " ".join(tokens).strip()
    return simplified if simplified and simplified.lower() != query.strip().lower() else ""


def _searxng_query_once(
    q: str,
    count: int,
    page: int,
    freshness: str,
    lang: str,
    timeout: float,
) -> list[dict]:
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
        if not url_value:
            continue
        # 过滤 360 AI 站内聚合页，避免污染正常网页结果
        if "ai.so.com/" in url_value.lower():
            continue
        canon = canonical_url(url_value)
        if canon in seen:
            continue
        seen.add(canon)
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
    results = _searxng_query_once(q, count, page, freshness, lang, timeout)
    # 复杂布尔/长词查询在 360 空返时自动精简重试一次
    if not results and page == 1:
        simplified = _simplify_query_for_360(query)
        if simplified:
            retry_q = f"{simplified} site:{site}" if site else simplified
            try:
                results = _searxng_query_once(retry_q, count, page, freshness, lang, min(timeout, 8.0))
            except Exception:
                pass
    return results


# ---------------------------------------------------------------- 夸克 / 百度 / 搜狗（显式低频）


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


# ---------------------------------------------------------------- 校内网关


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
            err_body = ""
            try:
                if exc.fp:
                    err_body = decode_body(exc.read(4096))
            except Exception:
                pass
            if exc.code == 483 or "仅限校内访问" in err_body:
                log("school gateway blocked (HTTP 483: campus-only network)")
                raise SchoolNetworkError(
                    "校内网关仅限校内网访问（HTTP 483）：请确认已连接校园网，且代理 TUN 未接管 token.nuaa.edu.cn"
                ) from exc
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


# ---------------------------------------------------------------- 免费官方垂直 API（零验证码、国内直连极速）


def _freshness_since_date(freshness: str) -> str:
    days_map = {"day": 1, "week": 7, "month": 30, "year": 365}
    days = days_map.get((freshness or "all").lower(), 0)
    if not days:
        return ""
    return (datetime.date.today() - datetime.timedelta(days=days)).isoformat()


def _reconstruct_openalex_abstract(inv_index: dict | None, max_words: int = 80) -> str:
    if not isinstance(inv_index, dict) or not inv_index:
        return ""
    pos_words: list[tuple[int, str]] = []
    for word, positions in inv_index.items():
        if not isinstance(positions, list):
            continue
        for pos in positions:
            if isinstance(pos, int) and pos < max_words:
                pos_words.append((pos, str(word)))
    pos_words.sort(key=lambda pair: pair[0])
    return " ".join(w for _, w in pos_words)


def openalex_search(
    query: str,
    count: int,
    freshness: str = "all",
    timeout: float = REQUEST_TIMEOUT,
    **_: Any,
) -> list[dict]:
    """OpenAlex 学术搜索（覆盖 IEEE/ACM/Springer/arXiv，免费零验证码，国内直连 ~1.2s）。"""
    params: dict[str, str] = {
        "search": query,
        "per-page": str(min(20, max(count, 5))),
        "select": "id,doi,display_name,publication_date,cited_by_count,open_access,primary_location,authorships,abstract_inverted_index",
    }
    since = _freshness_since_date(freshness)
    if since:
        params["filter"] = f"from_publication_date:{since}"
    url = "https://api.openalex.org/works?" + urllib.parse.urlencode(params)
    status, _final, _hdrs, raw = http_get(
        url,
        headers={"User-Agent": UA_ACADEMIC, "Accept": "application/json"},
        timeout=timeout,
        allow_proxy=False,
    )
    if status >= 400:
        raise RuntimeError(f"OpenAlex HTTP {status}")
    payload = json.loads(decode_body(raw))
    results: list[dict] = []
    seen: set[str] = set()
    for work in payload.get("results") or []:
        title = " ".join((work.get("display_name") or "").split())
        if not title:
            continue
        oa_url = ((work.get("open_access") or {}).get("oa_url") or "").strip()
        landing = ((work.get("primary_location") or {}).get("landing_page_url") or "").strip()
        doi = (work.get("doi") or "").strip()
        link = oa_url or landing or doi or (work.get("id") or "").strip()
        if not link:
            continue
        canon = canonical_url(link)
        if canon in seen:
            continue
        seen.add(canon)
        authors = [
            ((a.get("author") or {}).get("display_name") or "").strip()
            for a in (work.get("authorships") or [])[:3]
        ]
        authors = [a for a in authors if a]
        venue = (((work.get("primary_location") or {}).get("source") or {}).get("display_name") or "").strip()
        cites = int(work.get("cited_by_count") or 0)
        pub = (work.get("publication_date") or "")[:10]
        abstract = _reconstruct_openalex_abstract(work.get("abstract_inverted_index"))
        meta_bits = []
        if authors:
            meta_bits.append(", ".join(authors))
        if venue:
            meta_bits.append(venue)
        meta_bits.append(f"Cited: {cites}")
        if oa_url:
            meta_bits.append("OA")
        prefix = " | ".join(meta_bits)
        snippet = f"[{prefix}] {abstract}" if abstract else prefix
        results.append(
            {
                "title": title,
                "url": link,
                "snippet": snippet[:450],
                "engine": "openalex",
                "rank": len(results) + 1,
                "published": pub,
                "score": 0.0,
            }
        )
        if len(results) >= count:
            break
    return results


def crossref_search(
    query: str,
    count: int,
    freshness: str = "all",
    timeout: float = REQUEST_TIMEOUT,
    **_: Any,
) -> list[dict]:
    """Crossref 学术 DOI 检索（免费零验证码，国内直连 ~1.7s）。"""
    params: dict[str, str] = {"query": query, "rows": str(min(20, max(count, 5)))}
    since = _freshness_since_date(freshness)
    if since:
        params["filter"] = f"from-pub-date:{since}"
    url = "https://api.crossref.org/works?" + urllib.parse.urlencode(params)
    status, _final, _hdrs, raw = http_get(
        url,
        headers={"User-Agent": UA_ACADEMIC, "Accept": "application/json"},
        timeout=timeout,
        allow_proxy=False,
    )
    if status >= 400:
        raise RuntimeError(f"Crossref HTTP {status}")
    payload = json.loads(decode_body(raw))
    items = (payload.get("message") or {}).get("items") or []
    results: list[dict] = []
    seen: set[str] = set()
    for item in items:
        titles = item.get("title") or []
        title = " ".join(str(titles[0]).split()) if titles else ""
        doi = (item.get("DOI") or "").strip()
        link = (item.get("URL") or (f"https://doi.org/{doi}" if doi else "")).strip()
        if not title or not link:
            continue
        canon = canonical_url(link)
        if canon in seen:
            continue
        seen.add(canon)
        date_parts = ((item.get("published") or item.get("created") or {}).get("date-parts") or [[]])[0]
        pub = ""
        if date_parts:
            y = int(date_parts[0])
            m = int(date_parts[1]) if len(date_parts) > 1 else 1
            d = int(date_parts[2]) if len(date_parts) > 2 else 1
            pub = f"{y:04d}-{m:02d}-{d:02d}"
        journal = ((item.get("container-title") or [""])[0] or "").strip()
        cites = int(item.get("is-referenced-by-count") or 0)
        abstract = text_of(item.get("abstract") or "")
        meta_prefix = " | ".join(p for p in (journal, f"Cited: {cites}", f"DOI:{doi}" if doi else "") if p)
        snippet = f"[{meta_prefix}] {abstract}" if abstract else meta_prefix
        results.append(
            {
                "title": title,
                "url": link,
                "snippet": snippet[:450],
                "engine": "crossref",
                "rank": len(results) + 1,
                "published": pub,
                "score": 0.0,
            }
        )
        if len(results) >= count:
            break
    return results


def github_search(
    query: str,
    count: int,
    freshness: str = "all",
    timeout: float = REQUEST_TIMEOUT,
    **_: Any,
) -> list[dict]:
    """GitHub 仓库检索官方 API（零 Key 国内直连 ~0.9s，支持可选 GITHUB_TOKEN）。"""
    q = query.strip()
    since = _freshness_since_date(freshness)
    if since and "pushed:" not in q.lower():
        q = f"{q} pushed:>={since}"
    params = {"q": q, "per_page": str(min(15, max(count, 5)))}
    url = "https://api.github.com/search/repositories?" + urllib.parse.urlencode(params)
    headers = {
        "User-Agent": UA_ACADEMIC,
        "Accept": "application/vnd.github+json",
    }
    token = load_github_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    use_px = choose_proxy_route(url)
    try:
        status, _final, _hdrs, raw = http_get(url, headers=headers, timeout=timeout, allow_proxy=use_px)
        record_host_route(url, use_px)
    except Exception:
        status, _final, _hdrs, raw = http_get(url, headers=headers, timeout=timeout, allow_proxy=not use_px, force_proxy=not use_px)
    if status == 403 or status == 429:
        raise CaptchaError(f"GitHub API 限流（HTTP {status}，可配 GITHUB_TOKEN 提升额度）")
    if status >= 400:
        raise RuntimeError(f"GitHub API HTTP {status}")
    payload = json.loads(decode_body(raw))
    results: list[dict] = []
    seen: set[str] = set()
    for repo in payload.get("items") or []:
        link = (repo.get("html_url") or "").strip()
        full_name = (repo.get("full_name") or "").strip()
        if not link or not full_name:
            continue
        canon = canonical_url(link)
        if canon in seen:
            continue
        seen.add(canon)
        stars = int(repo.get("stargazers_count") or 0)
        lang = (repo.get("language") or "").strip()
        desc = (repo.get("description") or "").strip()
        pushed = (repo.get("pushed_at") or repo.get("updated_at") or "")[:10]
        topics = repo.get("topics") or []
        meta = " | ".join(p for p in (f"★{stars}", lang, ", ".join(topics[:4])) if p)
        results.append(
            {
                "title": f"{full_name} ({stars}★)" if stars else full_name,
                "url": link,
                "snippet": f"[{meta}] {desc}"[:420] if desc else meta,
                "engine": "github",
                "rank": len(results) + 1,
                "published": pushed,
                "score": 0.0,
            }
        )
        if len(results) >= count:
            break
    return results


def stackexchange_search(
    query: str,
    count: int,
    freshness: str = "all",
    timeout: float = REQUEST_TIMEOUT,
    **_: Any,
) -> list[dict]:
    """StackOverflow 官方搜索 API（零 Key 300次/天，国内直连 ~1.3s）。"""
    params: dict[str, str] = {
        "order": "desc",
        "sort": "relevance",
        "q": query,
        "site": "stackoverflow",
        "pagesize": str(min(15, max(count, 5))),
    }
    since = _freshness_since_date(freshness)
    if since:
        dt = datetime.datetime.fromisoformat(since)
        params["fromdate"] = str(int(dt.timestamp()))
    url = "https://api.stackexchange.com/2.3/search/advanced?" + urllib.parse.urlencode(params)
    status, _final, _hdrs, raw = http_get(
        url,
        headers={"User-Agent": UA_ACADEMIC, "Accept-Encoding": "gzip, deflate"},
        timeout=timeout,
        allow_proxy=False,
    )
    if status >= 400:
        raise RuntimeError(f"StackExchange HTTP {status}")
    payload = json.loads(decode_body(raw))
    results: list[dict] = []
    seen: set[str] = set()
    for item in payload.get("items") or []:
        link = (item.get("link") or "").strip()
        title = html_lib.unescape((item.get("title") or "").strip())
        if not link or not title:
            continue
        canon = canonical_url(link)
        if canon in seen:
            continue
        seen.add(canon)
        score = int(item.get("score") or 0)
        ans_cnt = int(item.get("answer_count") or 0)
        accepted = "✓已采纳" if item.get("is_answered") else "待解答"
        tags = ", ".join((item.get("tags") or [])[:5])
        ts = item.get("last_activity_date") or item.get("creation_date") or 0
        pub = time.strftime("%Y-%m-%d", time.gmtime(ts)) if ts else ""
        results.append(
            {
                "title": title,
                "url": link,
                "snippet": f"[Score:{score} | {ans_cnt} answers | {accepted} | Tags: {tags}]",
                "engine": "stackexchange",
                "rank": len(results) + 1,
                "published": pub,
                "score": 0.0,
            }
        )
        if len(results) >= count:
            break
    return results


def wikipedia_search(
    query: str,
    count: int,
    lang: str = "",
    timeout: float = REQUEST_TIMEOUT,
    **_: Any,
) -> list[dict]:
    """MediaWiki 官方搜索 API（按语言自动切换 zh/en，走自适应代理路由）。"""
    wiki_lang = (lang or "").lower().split("-")[0]
    if wiki_lang not in ("zh", "en"):
        wiki_lang = "en" if is_english_query(query) else "zh"
    params = {
        "action": "query",
        "list": "search",
        "srsearch": query,
        "format": "json",
        "srlimit": str(min(10, max(count, 3))),
    }
    url = f"https://{wiki_lang}.wikipedia.org/w/api.php?" + urllib.parse.urlencode(params)
    use_px = choose_proxy_route(url)
    if not use_px and not proxy_available():
        raise ProxyOfflineError(f"Wikipedia 需要代理或直连，当前代理 {WEBSEARCH_PROXY} 未开启")
    status, _final, _hdrs, raw = http_get(
        url,
        headers={"User-Agent": UA_ACADEMIC, "Accept": "application/json"},
        timeout=timeout,
        allow_proxy=use_px,
        force_proxy=use_px,
    )
    if status == 429:
        raise CaptchaError("Wikipedia API 限流（HTTP 429）")
    if status >= 400:
        raise RuntimeError(f"Wikipedia HTTP {status}")
    payload = json.loads(decode_body(raw))
    results: list[dict] = []
    for item in (payload.get("query") or {}).get("search") or []:
        title = (item.get("title") or "").strip()
        if not title:
            continue
        page_url = f"https://{wiki_lang}.wikipedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_"))
        snippet = text_of(item.get("snippet") or "")
        pub = (item.get("timestamp") or "")[:10]
        results.append(
            {
                "title": f"{title} - Wikipedia",
                "url": page_url,
                "snippet": snippet[:400],
                "engine": "wikipedia",
                "rank": len(results) + 1,
                "published": pub,
                "score": 0.0,
            }
        )
        if len(results) >= count:
            break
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
    status, _final, _headers, raw = http_get(url, headers={"User-Agent": UA_ACADEMIC}, timeout=timeout, allow_proxy=True)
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


# ---------------------------------------------------------------- DuckDuckGo / ddgs 多后端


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


_DDGS_BROKEN = False


def ddg_search(
    query: str,
    count: int,
    page: int = 1,
    freshness: str = "all",
    timeout: float = REQUEST_TIMEOUT,
    **_: Any,
) -> list[dict]:
    global _DDGS_BROKEN
    if not proxy_available():
        raise ProxyOfflineError(f"本地代理 {WEBSEARCH_PROXY} 未开启")
    df_map = {"day": "d", "week": "w", "month": "m", "year": "y"}
    df_val = df_map.get((freshness or "all").lower(), "")

    # 1) 优先使用可选 ddgs 多后端（Rust primp TLS 伪装，多引擎自动容错，大幅降低验证码率）
    if not _DDGS_BROKEN:
        try:
            from ddgs import DDGS  # type: ignore

            with DDGS(proxy=WEBSEARCH_PROXY, timeout=int(max(5, timeout))) as ddgs_client:
                raw_items = list(
                    ddgs_client.text(
                        query,
                        timelimit=df_val or None,
                        max_results=count,
                        backend="auto",
                    )
                    or []
                )
            results: list[dict] = []
            seen: set[str] = set()
            for item in raw_items:
                url_value = (item.get("href") or item.get("url") or "").strip()
                title = (item.get("title") or "").strip()
                if not url_value.startswith("http") or not title:
                    continue
                canon = canonical_url(url_value)
                if canon in seen:
                    continue
                seen.add(canon)
                results.append(
                    {
                        "title": title,
                        "url": url_value,
                        "snippet": (item.get("body") or item.get("snippet") or "").strip()[:400],
                        "engine": "ddg",
                        "rank": len(results) + 1,
                        "published": "",
                        "score": 0.0,
                    }
                )
                if len(results) >= count:
                    break
            if results:
                return results
        except ImportError:
            pass
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            if type(exc).__name__ == "PanicException":
                _DDGS_BROKEN = True
            log(f"ddgs multi-backend failed ({type(exc).__name__}), falling back to html endpoint: {exc}")

    # 2) 回退直抓 DuckDuckGo HTML / Lite
    proxies = {"http": WEBSEARCH_PROXY, "https": WEBSEARCH_PROXY}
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
            impersonate="chrome",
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


# ---------------------------------------------------------------- BYOK 免费额度池（Tavily / Exa / Serper）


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


def exa_search(
    query: str,
    count: int,
    freshness: str = "all",
    site: str = "",
    include_domains: list[str] | None = None,
    timeout: float = REQUEST_TIMEOUT,
    **_: Any,
) -> list[dict]:
    """Exa 语义检索 API（可选 BYOK 槽位，免费月额度 ~2000 次，配置 EXA_API_KEY 或 exa_key.txt 即生效）。"""
    key = load_exa_key()
    if not key:
        raise RuntimeError("未配置 Exa Key：可设置 EXA_API_KEY 或在同目录放 exa_key.txt")
    req_payload: dict[str, Any] = {
        "query": query,
        "type": "auto",
        "numResults": min(count, 10),
        "contents": {"highlights": {"numSentences": 3, "highlightsPerUrl": 2}},
    }
    since = _freshness_since_date(freshness)
    if since:
        req_payload["startPublishedDate"] = f"{since}T00:00:00.000Z"
    domains: list[str] = []
    for d in include_domains or []:
        ds = str(d).strip()
        if ds and ds not in domains:
            domains.append(ds)
    if site and site.strip() not in domains:
        domains.append(site.strip())
    if domains:
        req_payload["includeDomains"] = domains
    body = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        "https://api.exa.ai/search",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "x-api-key": key,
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
        highlights = item.get("highlights") or []
        snippet = " ... ".join(str(h).strip() for h in highlights if h) or (item.get("text") or "").strip()
        results.append(
            {
                "title": title,
                "url": url_value,
                "snippet": snippet[:420],
                "engine": "exa",
                "rank": len(results) + 1,
                "published": (item.get("publishedDate") or "")[:10],
                "score": float(item.get("score") or 0.0),
            }
        )
        if len(results) >= count:
            break
    return results


def serper_search(
    query: str,
    count: int,
    freshness: str = "all",
    site: str = "",
    lang: str = "",
    timeout: float = REQUEST_TIMEOUT,
    **_: Any,
) -> list[dict]:
    """Serper Google SERP API（可选 BYOK 槽位，配置 SERPER_API_KEY 或 serper_key.txt 即生效）。"""
    key = load_serper_key()
    if not key:
        raise RuntimeError("未配置 Serper Key：可设置 SERPER_API_KEY 或在同目录放 serper_key.txt")
    q = f"{query} site:{site}" if (site and f"site:{site}".lower() not in query.lower()) else query
    req_payload: dict[str, Any] = {"q": q, "num": min(count, 10)}
    tbs_map = {"day": "qdr:d", "week": "qdr:w", "month": "qdr:m", "year": "qdr:y"}
    if freshness in tbs_map:
        req_payload["tbs"] = tbs_map[freshness]
    if lang:
        req_payload["hl"] = lang
    body = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        "https://google.serper.dev/search",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-API-KEY": key,
        },
        method="POST",
    )
    opener = direct_opener(allow_proxy=True)
    with opener.open(req, timeout=timeout) as resp:
        payload = json.loads(decode_body(resp.read()))
    results: list[dict] = []
    seen: set[str] = set()
    for item in payload.get("organic") or []:
        url_value = (item.get("link") or "").strip()
        title = (item.get("title") or "").strip()
        if not url_value or not title or canonical_url(url_value) in seen:
            continue
        seen.add(canonical_url(url_value))
        results.append(
            {
                "title": title,
                "url": url_value,
                "snippet": (item.get("snippet") or "").strip()[:400],
                "engine": "serper",
                "rank": len(results) + 1,
                "published": (item.get("date") or "").strip(),
                "score": 0.0,
            }
        )
        if len(results) >= count:
            break
    return results


ENGINE_FUNCS = {
    "so360": searxng_search,
    "ddg": ddg_search,
    "tavily": tavily_search,
    "exa": exa_search,
    "serper": serper_search,
    "openalex": openalex_search,
    "crossref": crossref_search,
    "github": github_search,
    "stackexchange": stackexchange_search,
    "wikipedia": wikipedia_search,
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
    if engine in ("ddg", "wikipedia") and not proxy_available():
        return {
            "engine": engine,
            "results": [],
            "status": "proxy_offline",
            "message": f"本地代理 {WEBSEARCH_PROXY} 未开启，已跳过 {engine}",
            "retry_after": 0.0,
            "filtered": 0,
            "elapsed": 0.0,
        }
    if not state.try_enter_half_open():
        return {
            "engine": engine,
            "results": [],
            "status": "cooling",
            "message": "半开探测中，稍后重试",
            "retry_after": 5.0,
            "filtered": 0,
            "elapsed": 0.0,
        }
    wait_max = 2.0 if engine in FAST_ENGINES else 0.0
    acquired, wait = state.bucket.try_acquire(wait_max=wait_max)
    if not acquired:
        with state.lock:
            state.half_open_probe = False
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
    if engine in ("school", "tavily", "exa", "serper"):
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
        elif engine in ("tavily", "exa"):
            results = ENGINE_FUNCS[engine](
                query,
                fetch_count,
                freshness=freshness,
                site=site,
                include_domains=include_domains,
                timeout=engine_timeout,
            )
        elif engine == "serper":
            results = ENGINE_FUNCS[engine](
                query, fetch_count, freshness=freshness, site=site, lang=lang, timeout=engine_timeout
            )
        elif engine in ("openalex", "crossref", "github", "stackexchange"):
            results = ENGINE_FUNCS[engine](query, fetch_count, freshness=freshness, timeout=engine_timeout)
        elif engine == "wikipedia":
            results = ENGINE_FUNCS[engine](query, fetch_count, lang=lang, timeout=engine_timeout)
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
        if engine in ("arxiv", "openalex", "crossref", "github", "stackexchange", "wikipedia") and site:
            msg_parts.append(f"{engine} 忽略 site 参数")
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
        with state.lock:
            state.half_open_probe = False
        return {
            "engine": engine,
            "results": [],
            "status": "proxy_offline",
            "message": str(exc),
            "retry_after": 0.0,
            "filtered": 0,
            "elapsed": time.time() - started,
        }
    except SchoolNetworkError as exc:
        state.on_error(str(exc), cooldown_override=600.0)
        return {
            "engine": engine,
            "results": [],
            "status": "campus_only",
            "message": str(exc),
            "retry_after": 600.0,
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
            "retry_after": 180.0 if engine == "ddg" else 600.0,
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
