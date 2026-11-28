#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""nuaa-websearch 配置、通用辅助与 HTTP/SSRF 基础层。"""

from __future__ import annotations

import gzip
import html as html_lib
import ipaddress
import os
import re
import socket
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zlib
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------- 常量与配置

API_URL = os.environ.get("NUAA_API_URL", "https://token.nuaa.edu.cn/v1/tools/web-search").strip()
SERVER_NAME = "nuaa-websearch"
SERVER_VERSION = "3.5.0"
FALLBACK_PROTOCOL = "2025-06-18"

REQUEST_TIMEOUT = float(os.environ.get("NUAA_TIMEOUT", "20"))
MAX_ATTEMPTS = max(1, int(os.environ.get("NUAA_RETRIES", "3")))
UPSTREAM_COUNT = 10  # 校内网关要求 count >= 10，且最多返回 10 条

SEARXNG_URL = os.environ.get("SEARXNG_URL", "http://127.0.0.1:8888").rstrip("/")
SEARXNG_CONTAINER = os.environ.get("SEARXNG_CONTAINER", "searxng")
SEARXNG_AUTOSTART = os.environ.get("SEARXNG_AUTOSTART", "1").strip().lower() not in ("0", "false", "no", "")
SEARXNG_IDLE_STOP = float(os.environ.get("SEARXNG_IDLE_STOP_SECONDS", "900"))
SEARXNG_START_TIMEOUT = float(os.environ.get("SEARXNG_START_TIMEOUT", "30"))

CACHE_PATH = Path(os.environ.get("WEBSEARCH_CACHE", str(Path(__file__).with_name("cache.db"))))
SEARCH_CACHE_TTL = float(os.environ.get("WEBSEARCH_SEARCH_TTL", "600"))
PAGE_CACHE_TTL = float(os.environ.get("WEBSEARCH_PAGE_TTL", "86400"))
MAX_CONCURRENCY = max(1, int(os.environ.get("WEBSEARCH_MAX_CONCURRENCY", "6")))
CALL_DEADLINE = float(os.environ.get("WEBSEARCH_CALL_DEADLINE", "50"))
READ_DEADLINE = float(os.environ.get("WEBSEARCH_READ_DEADLINE", "60"))
MAX_PAGE_BYTES = int(os.environ.get("WEBSEARCH_MAX_BYTES", str(20 * 1024 * 1024)))
ALLOW_PRIVATE = os.environ.get("WEBSEARCH_ALLOW_PRIVATE", "0").strip().lower() in ("1", "true", "yes")
WEBSEARCH_PROXY = os.environ.get("WEBSEARCH_PROXY", "http://127.0.0.1:7897").strip()
WEBSEARCH_PROXY_MODE = os.environ.get("WEBSEARCH_PROXY_MODE", "auto").strip().lower()
BROWSER_PATH = os.environ.get("WEBSEARCH_BROWSER_PATH", "").strip()

UA_CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
UA_IPHONE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
)

SCOPE_DOMAINS: dict[str, list[str]] = {
    "code": [
        "github.com",
        "stackoverflow.com",
        "gitee.com",
        "pypi.org",
    ],
}

TOOLS = [
    {
        "name": "web_search",
        "description": (
            "多引擎联网搜索（广度）。queries 里每一项可单独指定 count / engines；"
            "数量按任务定：事实/单点 3-5，对比/选型 8-12，综述/调研 15-20。"
            "默认中文先走免费的 so360（不足时再自动补 tavily / school，节省月度额度）；"
            "英文/docs/code 查询在本地代理在线时优先走免费的 ddg，未开代理或不足时走 tavily；"
            "未部署 Docker/SearXNG 时自动回退 Tavily 或校内网关。"
            "支持 scope=auto|docs|code|academic|official 场景预设；学术也可显式加 arxiv；"
            "quark/baidu/sogou 有风控仅显式低频使用。返回按查询分组的结果，末尾附 engine_status。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "queries": {
                    "type": "array",
                    "description": "查询数组。每项可单独指定 query/count/engines；顶层 count/engines 是默认值。",
                    "items": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "查询词"},
                            "count": {"type": "integer", "minimum": 1, "maximum": 20, "description": "这条查询要多少条结果"},
                            "engines": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "这条查询用哪些引擎；不填用顶层 engines",
                            },
                        },
                        "required": ["query"],
                    },
                    "minItems": 1,
                    "maxItems": 8,
                },
                "query": {"type": "string", "description": "兼容旧用法：单条查询，与 queries 二选一"},
                "count": {"type": "integer", "minimum": 1, "maximum": 20, "default": 8},
                "engines": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["so360", "ddg", "tavily", "quark", "baidu", "sogou", "school", "arxiv"],
                    },
                    "description": "默认 [so360]（代理开启且英文查询自动补 ddg）；中文官方加 school；学术加 arxiv；quark/baidu/sogou 显式低频",
                },
                "freshness": {
                    "type": "string",
                    "enum": ["all", "day", "week", "month", "year"],
                    "default": "all",
                    "description": "时效过滤；so360/tavily/ddg 支持，其他引擎可能忽略",
                },
                "scope": {
                    "type": "string",
                    "enum": ["auto", "docs", "code", "academic", "official"],
                    "default": "auto",
                    "description": "场景预设：auto 自动路由；docs 偏好官方文档；code 偏好代码/问答；academic 学术(arxiv+tavily)；official 中文官方(so360)",
                },
                "site": {"type": "string", "description": "限定站点，如 csdn.net；会拼成 site: 语法"},
                "lang": {"type": "string", "description": "语言，如 zh、en；SearXNG 支持"},
                "page": {"type": "integer", "minimum": 1, "default": 1, "description": "翻页"},
                "max_total_results": {"type": "integer", "minimum": 1, "maximum": 200, "default": 60},
                "max_requests": {"type": "integer", "minimum": 1, "maximum": 40, "default": 12},
                "max_snippet_chars": {"type": "integer", "minimum": 80, "maximum": 1000, "default": 300},
                "fusion": {"type": "string", "enum": ["rrf", "none"], "default": "rrf"},
                "backend": {
                    "type": "string",
                    "enum": ["free", "school", "auto"],
                    "default": "auto",
                    "description": "free=本地引擎；school=仅校内网关；auto=本地为主，结果不足时补校内",
                },
                "format": {"type": "string", "enum": ["markdown", "compact", "json"], "default": "markdown"},
            },
            "required": [],
        },
    },
    {
        "name": "web_read",
        "description": (
            "读取网页正文（深度）。支持批量 URL、分页（start/max_chars）、按问题抽相关段落（question）。"
            "auto 会先 HTTP，正文太薄或 JS 壳子时自动用本机 Edge/Chrome 无头重试；"
            "PDF 优先使用 pymupdf，缺失时回退 pypdf（均可选）。事实读 2-3 页，对比读 4-6 页，综述读 8-15 页；"
            "长文用 start 分页，不要一次拉满。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 5,
                    "description": "一次最多 5 个 URL",
                },
                "url": {"type": "string", "description": "兼容旧用法：单个 URL"},
                "max_chars": {"type": "integer", "minimum": 1000, "maximum": 50000, "default": 12000},
                "start": {"type": "integer", "minimum": 0, "default": 0},
                "question": {"type": "string", "description": "可选：只返回和这个问题最相关的段落"},
                "render": {"type": "string", "enum": ["auto", "http", "browser"], "default": "auto"},
                "main_only": {"type": "boolean", "default": True, "description": "尽量只保留正文"},
                "refresh": {"type": "boolean", "default": False, "description": "跳过缓存重新抓"},
                "format": {"type": "string", "enum": ["markdown", "json"], "default": "markdown"},
            },
            "required": [],
        },
    },
    {
        "name": "web_status",
        "description": "查看各引擎健康状态、冷却剩余时间、今日请求数、缓存大小。搜索前可先看，避免撞冷却。",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
]

ENGINE_LIMITS: dict[str, dict[str, float]] = {
    "so360": {"min_interval": 1.0, "capacity": 30, "refill_per_min": 30},
    "ddg": {"min_interval": 5.0, "capacity": 3, "refill_per_min": 3},
    "tavily": {"min_interval": 1.0, "capacity": 20, "refill_per_min": 20},
    "quark": {"min_interval": 2.0, "capacity": 20, "refill_per_min": 20},
    "baidu": {"min_interval": 30.0, "capacity": 2, "refill_per_min": 2},
    "sogou": {"min_interval": 20.0, "capacity": 3, "refill_per_min": 3},
    "school": {"min_interval": 1.0, "capacity": 30, "refill_per_min": 30},
    "arxiv": {"min_interval": 3.0, "capacity": 10, "refill_per_min": 10},
}
ENGINE_TIMEOUTS: dict[str, float] = {
    "so360": 15.0,
    "ddg": 12.0,
    "tavily": 15.0,
    "quark": 6.0,
    "baidu": 10.0,
    "sogou": 10.0,
    "school": REQUEST_TIMEOUT,
    "arxiv": 10.0,
}
FAST_ENGINES = {"so360", "tavily", "quark", "school", "arxiv"}
DEFAULT_ENGINES = ("so360",)
FREE_ENGINES = {"so360", "ddg", "quark", "baidu", "sogou"}
ENGINE_LABELS = {
    "so360": "360",
    "ddg": "DuckDuckGo(代理)",
    "tavily": "Tavily",
    "quark": "夸克",
    "baidu": "百度",
    "sogou": "搜狗",
    "school": "校内网关",
    "arxiv": "arXiv",
}

# ---------------------------------------------------------------- 通用辅助


def log(msg: str) -> None:
    line = f"[{SERVER_NAME}] {msg}\n"
    try:
        sys.stderr.write(line)
    except UnicodeEncodeError:
        sys.stderr.write(line.encode("ascii", "backslashreplace").decode("ascii"))
    sys.stderr.flush()


def load_key() -> str:
    key = os.environ.get("NUAA_API_KEY", "").strip()
    if key:
        return key
    try:
        return Path(__file__).with_name("key.txt").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def load_tavily_key() -> str:
    key = os.environ.get("TAVILY_API_KEY", "").strip()
    if key:
        return key
    try:
        return Path(__file__).with_name("tavily_key.txt").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


_PROXY_CACHE: dict[str, Any] = {"ts": 0.0, "ok": False, "url": ""}
_PROXY_LOCK = threading.Lock()
DOMESTIC_DOMAINS = (
    "csdn.net",
    "zhihu.com",
    "bilibili.com",
    "jianshu.com",
    "juejin.cn",
    "cnblogs.com",
    "gitee.com",
    "baidu.com",
    "so.com",
    "sogou.com",
    "quark.sm.cn",
    "nuaa.edu.cn",
    "163.com",
    "qq.com",
    "weibo.com",
    "douban.com",
    "oschina.net",
    "runoob.com",
    "book118.com",
    "doc88.com",
    "docin.com",
)


def proxy_available(force: bool = False) -> bool:
    if not WEBSEARCH_PROXY or WEBSEARCH_PROXY_MODE == "off":
        return False
    if WEBSEARCH_PROXY_MODE == "always":
        return True
    now = time.monotonic()
    with _PROXY_LOCK:
        if (
            not force
            and _PROXY_CACHE["url"] == WEBSEARCH_PROXY
            and now - _PROXY_CACHE["ts"] < 15.0
        ):
            return bool(_PROXY_CACHE["ok"])
    parsed = urllib.parse.urlsplit(
        WEBSEARCH_PROXY if "://" in WEBSEARCH_PROXY else f"http://{WEBSEARCH_PROXY}"
    )
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 7897
    ok = False
    try:
        with socket.create_connection((host, port), timeout=0.05):
            ok = True
    except OSError:
        ok = False
    with _PROXY_LOCK:
        _PROXY_CACHE["ts"] = now
        _PROXY_CACHE["ok"] = ok
        _PROXY_CACHE["url"] = WEBSEARCH_PROXY
    return ok


def proxy_status_text() -> str:
    if not WEBSEARCH_PROXY or WEBSEARCH_PROXY_MODE == "off":
        return "off"
    if WEBSEARCH_PROXY_MODE == "always":
        return f"{WEBSEARCH_PROXY} (mode=always)"
    state = "online" if proxy_available(force=True) else "offline -> fallback direct"
    return f"{WEBSEARCH_PROXY} ({state}, mode=auto)"


def is_domestic_host(url_or_host: str) -> bool:
    if "://" in url_or_host:
        host = extract_host(url_or_host)
    else:
        host = url_or_host.lower().strip()
        if host.startswith("www."):
            host = host[4:]
    if not host:
        return False
    if host.endswith(".cn") or host in ("localhost", "127.0.0.1"):
        return True
    return any(host == domain or host.endswith("." + domain) for domain in DOMESTIC_DOMAINS)


def is_english_query(query: str) -> bool:
    cjk = len(re.findall(r"[\u4e00-\u9fff]", query))
    ascii_letters = len(re.findall(r"[A-Za-z]", query))
    if ascii_letters < 4:
        return False
    if cjk == 0:
        return True
    return cjk <= 2 and ascii_letters >= 2 * cjk


def rewrite_github_raw_url(url: str) -> str:
    match = re.match(
        r"^https?://github\.com/([^/]+)/([^/]+)/blob/([^/]+)/(.+?)(?:[?#].*)?$",
        (url or "").strip(),
        re.I,
    )
    if not match:
        return url
    owner, repo, ref, file_path = match.groups()
    return f"https://raw.githubusercontent.com/{owner}/{repo}/{ref}/{file_path}"


def decode_body(raw: bytes, content_type: str = "") -> str:
    candidates: list[str] = []
    if content_type:
        m = re.search(r"charset\s*=\s*[\"']?([A-Za-z0-9_.:-]+)", content_type, re.I)
        if m:
            declared = m.group(1).strip().lower()
            if declared in ("gb2312", "gbk"):
                declared = "gb18030"
            candidates.append(declared)
    for enc in ("utf-8", "gb18030"):
        if enc not in candidates:
            candidates.append(enc)
    for enc in candidates:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def text_of(s: str) -> str:
    s = re.sub(r"<script.*?</script>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<style.*?</style>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html_lib.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def clamp_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def canonical_url(url: str) -> str:
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        path = parts.path.rstrip("/") or "/"
        pairs = [
            (key, value)
            for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            if not key.lower().startswith("utm_") and key.lower() not in ("spm", "scm")
        ]
        return urllib.parse.urlunsplit((parts.scheme.lower(), host, path, urllib.parse.urlencode(pairs), ""))
    except Exception:
        return url


def extract_host(url: str) -> str:
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


def normalize_title(title: str) -> str:
    normalized = unicodedata.normalize("NFKC", title or "").lower()
    return re.sub(r"[\s\W_]+", "", normalized)


def extract_date(text: str) -> str:
    if not text:
        return ""
    for match in re.finditer(r"(?<!\d)(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?(?!\d)", text):
        year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
        if 1990 <= year <= 2035 and 1 <= month <= 12 and 1 <= day <= 31:
            return f"{year:04d}-{month:02d}-{day:02d}"
    return ""


def clean_snippet(text: str) -> str:
    text = re.sub(r'"\s*[}\]]{2,}.*$', "", text)
    text = re.sub(r'\b[A-Za-z][A-Za-z0-9_]*"\s*:\s*[^ ]*', " ", text)
    text = text.strip(" [](){}<>\"'.,:;|/\\-")
    if len(text) < 8 or not re.search(r"[\u4e00-\u9fffA-Za-z0-9]", text):
        return ""
    return re.sub(r"\s+", " ", text).strip()


def clean_baidu_snippet(snippet: str, title: str) -> str:
    snippet = re.sub(r"^[#\s]+", "", snippet)
    snippet = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", snippet)
    if title:
        snippet = snippet.replace(title, " ", 1)
    return clean_snippet(snippet)


# ---------------------------------------------------------------- HTTP 与 SSRF

class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def assert_public_url(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ValueError("只允许 http/https")
    host = (parts.hostname or "").lower()
    if not host:
        raise ValueError("URL 缺少 host")
    if ALLOW_PRIVATE:
        return
    if host == "localhost" or host.endswith(".local"):
        raise ValueError("禁止访问本地/内网地址")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise ValueError(f"禁止访问内网地址：{host} -> {ip}")


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        assert_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def direct_opener(
    cookie_jar: CookieJar | None = None,
    safe_redirect: bool = False,
    allow_proxy: bool = False,
) -> urllib.request.OpenerDirector:
    if allow_proxy and WEBSEARCH_PROXY and proxy_available():
        proxy_handler = urllib.request.ProxyHandler({"http": WEBSEARCH_PROXY, "https": WEBSEARCH_PROXY})
    else:
        proxy_handler = urllib.request.ProxyHandler({})
    handlers: list[Any] = [proxy_handler]
    if cookie_jar is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(cookie_jar))
    if safe_redirect:
        handlers.append(SafeRedirectHandler())
    return urllib.request.build_opener(*handlers)


def browser_headers(lang: str = "zh-CN") -> dict[str, str]:
    return {
        "User-Agent": UA_CHROME,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": f"{lang},zh;q=0.9,en;q=0.8",
        "Accept-Encoding": "gzip, deflate",
        "Referer": "https://www.baidu.com/",
    }


def _decompress_body(raw: bytes, headers: dict[str, str], max_bytes: int) -> bytes:
    enc = ""
    for k, v in headers.items():
        if k.lower() == "content-encoding":
            enc = (v or "").lower()
            break
    if "gzip" in enc:
        try:
            return gzip.decompress(raw)[:max_bytes]
        except (OSError, EOFError, zlib.error):
            return raw[:max_bytes]
    if "deflate" in enc:
        for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
            try:
                return zlib.decompress(raw, wbits)[:max_bytes]
            except zlib.error:
                continue
        return raw[:max_bytes]
    return raw[:max_bytes]


def http_get(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: float = REQUEST_TIMEOUT,
    cookie_jar: CookieJar | None = None,
    max_bytes: int = MAX_PAGE_BYTES,
    safe_redirect: bool = False,
    allow_proxy: bool = False,
) -> tuple[int, str, dict[str, str], bytes]:
    req = urllib.request.Request(url, headers=headers or {})
    opener = direct_opener(cookie_jar, safe_redirect, allow_proxy=allow_proxy)
    try:
        with opener.open(req, timeout=timeout) as resp:
            hdrs = dict(resp.headers)
            raw = resp.read(max_bytes + 1)
            return resp.status, resp.geturl(), hdrs, _decompress_body(raw, hdrs, max_bytes)
    except urllib.error.HTTPError as exc:
        hdrs = dict(exc.headers or {})
        raw = exc.read(max_bytes + 1) if exc.fp else b""
        return exc.code, exc.geturl(), hdrs, _decompress_body(raw, hdrs, max_bytes)
