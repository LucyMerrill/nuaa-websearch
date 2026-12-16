#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""nuaa-websearch v4.0 配置、通用辅助、自适应代理与 HTTP/SSRF 基础层。"""

from __future__ import annotations

import gzip
import html as html_lib
import ipaddress
import os
import re
import secrets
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
SERVER_VERSION = "4.0.0"
FALLBACK_PROTOCOL = "2025-06-18"

REQUEST_TIMEOUT = float(os.environ.get("NUAA_TIMEOUT", "20"))
MAX_ATTEMPTS = max(1, int(os.environ.get("NUAA_RETRIES", "3")))
UPSTREAM_COUNT = 10  # 校内网关要求 count >= 10，且最多返回 10 条

SEARXNG_URL = os.environ.get("SEARXNG_URL", "http://127.0.0.1:8888").rstrip("/")
SEARXNG_CONTAINER = os.environ.get("SEARXNG_CONTAINER", "searxng")
SEARXNG_AUTOSTART = os.environ.get("SEARXNG_AUTOSTART", "1").strip().lower() not in ("0", "false", "no", "")
SEARXNG_IDLE_STOP = float(os.environ.get("SEARXNG_IDLE_STOP_SECONDS", "900"))
SEARXNG_START_TIMEOUT = float(os.environ.get("SEARXNG_START_TIMEOUT", "30"))
# 通用启动/停止命令：用于非 Docker 部署（如 WSL 原生 systemd 服务）。
# 例：SEARXNG_START_CMD=wsl.exe -d Ubuntu -u root -e systemctl start searxng
SEARXNG_START_CMD = os.environ.get("SEARXNG_START_CMD", "").strip()
SEARXNG_STOP_CMD = os.environ.get("SEARXNG_STOP_CMD", "").strip()
# WSL2 保活句柄闲置回收秒数（0 表示禁用保活；默认 600s，避免每次查询冷启 WSL2 耗 6~9s）
SEARXNG_KEEPALIVE_IDLE = float(os.environ.get("SEARXNG_KEEPALIVE_IDLE_SECONDS", "600"))

CACHE_PATH = Path(os.environ.get("WEBSEARCH_CACHE", str(Path(__file__).with_name("cache.db"))))
SEARCH_CACHE_TTL = float(os.environ.get("WEBSEARCH_SEARCH_TTL", "600"))
PAGE_CACHE_TTL = float(os.environ.get("WEBSEARCH_PAGE_TTL", "86400"))
MAX_CONCURRENCY = max(1, int(os.environ.get("WEBSEARCH_MAX_CONCURRENCY", "8")))
CALL_DEADLINE = float(os.environ.get("WEBSEARCH_CALL_DEADLINE", "50"))
READ_DEADLINE = float(os.environ.get("WEBSEARCH_READ_DEADLINE", "60"))
# 单个 URL 的时间预算：避免一个卡住的页面把整批 web_read 拖过客户端超时
READ_URL_TIMEOUT = float(os.environ.get("WEBSEARCH_READ_URL_TIMEOUT", "25"))
MAX_PAGE_BYTES = int(os.environ.get("WEBSEARCH_MAX_BYTES", str(20 * 1024 * 1024)))
ALLOW_PRIVATE = os.environ.get("WEBSEARCH_ALLOW_PRIVATE", "0").strip().lower() in ("1", "true", "yes")
WEBSEARCH_PROXY = os.environ.get("WEBSEARCH_PROXY", "http://127.0.0.1:7897").strip()
WEBSEARCH_PROXY_MODE = os.environ.get("WEBSEARCH_PROXY_MODE", "auto").strip().lower()
BROWSER_PATH = os.environ.get("WEBSEARCH_BROWSER_PATH", "").strip()
ADAPTIVE_PROXY_RETRY = os.environ.get("WEBSEARCH_ADAPTIVE_PROXY", "1").strip().lower() not in ("0", "false", "no")

MONTHLY_QUOTAS: dict[str, int] = {
    "tavily": int(os.environ.get("TAVILY_MONTHLY_QUOTA", "1000")),
    "exa": int(os.environ.get("EXA_MONTHLY_QUOTA", "2000")),
    "serper": int(os.environ.get("SERPER_MONTHLY_QUOTA", "2500")),
}

UA_CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
UA_IPHONE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
)
_CONTACT_EMAIL = os.environ.get("WEBSEARCH_CONTACT_EMAIL", "").strip()
UA_ACADEMIC = (
    f"{SERVER_NAME}/{SERVER_VERSION} (mailto:{_CONTACT_EMAIL})"
    if _CONTACT_EMAIL
    else f"{SERVER_NAME}/{SERVER_VERSION} (+https://github.com/LucyMerrill/nuaa-websearch)"
)

SCOPE_DOMAINS: dict[str, list[str]] = {
    "code": [
        "github.com",
        "stackoverflow.com",
        "gitee.com",
        "pypi.org",
    ],
}

ALL_ENGINE_NAMES = [
    "so360",
    "ddg",
    "tavily",
    "exa",
    "serper",
    "openalex",
    "crossref",
    "github",
    "stackexchange",
    "wikipedia",
    "quark",
    "baidu",
    "sogou",
    "school",
    "arxiv",
]

TOOLS = [
    {
        "name": "web_search",
        "description": (
            "多引擎联网搜索与离线缓存检索（广度）。queries 每项可单独指定 count/engines；"
            "数量按任务定：事实 3-5，对比 8-12，调研 15-20。"
            "自动按场景智能路由并省额度：中文优先走免费保活 so360（不足时按月余量补 exa/serper/tavily/school）；"
            "scope=academic 走 openalex+arxiv（零验证码直连）；scope=code 走 github+stackexchange+海外池；"
            "scope=docs/英文在代理在线时优先免费 ddg(多后端)/wikipedia，未开代理或不足时按额度均衡走 exa/serper/tavily；"
            "backend=cache 可用 SQLite FTS5 秒级离线检索已读网页库。"
            "内置 RRF+BM25+域名质量+时效混合重排、SimHash 去重与单域名多样性上限。"
        ),
        "annotations": {
            "title": "Web Search",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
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
                            "count": {
                                "minimum": 1,
                                "maximum": 20,
                                "description": "这条查询要多少条结果（整数；也接受数字字符串，服务端会转换）",
                            },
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
                "count": {
                    "minimum": 1,
                    "maximum": 20,
                    "default": 8,
                    "description": "整数；也接受数字字符串，服务端会转换",
                },
                "engines": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ALL_ENGINE_NAMES,
                    },
                    "description": (
                        "可选显式指定引擎：so360/ddg/openalex/crossref/github/stackexchange/wikipedia(免费)、"
                        "tavily/exa/serper/school(API)、arxiv(预印本)、quark/baidu/sogou(低频)"
                    ),
                },
                "freshness": {
                    "type": "string",
                    "enum": ["all", "day", "week", "month", "year"],
                    "default": "all",
                    "description": "时效过滤；so360/tavily/exa/serper/ddg/openalex/github 支持，并在重排中加权新日期",
                },
                "scope": {
                    "type": "string",
                    "enum": ["auto", "docs", "code", "academic", "official"],
                    "default": "auto",
                    "description": "场景预设：auto 自动路由；docs 官方文档；code 代码/问答(github+stackexchange)；academic 学术(openalex+arxiv)；official 中文官方",
                },
                "site": {"type": "string", "description": "限定站点，如 nuaa.edu.cn；会透传给各引擎并放开单域名条数上限"},
                "lang": {"type": "string", "description": "语言，如 zh、en；SearXNG/Wikipedia 等支持"},
                "page": {"type": "integer", "minimum": 1, "default": 1, "description": "翻页"},
                "max_total_results": {"type": "integer", "minimum": 1, "maximum": 200, "default": 60},
                "max_requests": {"type": "integer", "minimum": 1, "maximum": 40, "default": 12},
                "max_snippet_chars": {"type": "integer", "minimum": 80, "maximum": 1000, "default": 300},
                "max_per_host": {
                    "minimum": 0,
                    "maximum": 20,
                    "default": 2,
                    "description": "单条查询同一域名最多保留条数（0 不限；指定 site 时自动不限）",
                },
                "fusion": {"type": "string", "enum": ["rrf", "none"], "default": "rrf"},
                "backend": {
                    "type": "string",
                    "enum": ["free", "school", "auto", "cache"],
                    "default": "auto",
                    "description": "auto=免费为主按需补API；free=仅免费引擎；school=仅校内网关；cache=SQLite FTS5离线检索已读缓存",
                },
                "format": {"type": "string", "enum": ["markdown", "compact", "json"], "default": "markdown"},
            },
            "required": [],
        },
    },
    {
        "name": "web_read",
        "description": (
            "读取网页、PDF 与 Office 附件正文（深度）。支持批量并发（最多 5 个）、单页独立超时、分页（start/max_chars）、"
            "章节感知按问题抽段（question）。四级管道：GitHub Raw/Repo README/arXiv HTML/原生 Markdown 协商 → "
            "curl_cffi TLS 伪装 + ETag/304 + 自适应代理重试 → Trafilatura(含表格与二级召回)/PyMuPDF4LLM/零依赖 DOCX&XLSX → "
            "Edge 无头兜底（带 WAF 拦截与进程树清理）。自动列出页面附件（PDF/DOCX/XLSX）直链。"
        ),
        "annotations": {
            "title": "Web Read",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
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
                "question": {"type": "string", "description": "可选：超长正文时只返回带章节标题上下文的最相关段落"},
                "render": {"type": "string", "enum": ["auto", "http", "browser"], "default": "auto"},
                "main_only": {"type": "boolean", "default": True, "description": "尽量只保留正文"},
                "refresh": {"type": "boolean", "default": False, "description": "跳过缓存重新抓（会尝试 ETag/304 条件刷新）"},
                "url_timeout": {
                    "minimum": 5,
                    "maximum": 120,
                    "default": 25,
                    "description": "单个 URL 的时间预算（秒）。卡住的页面超时会单独报错并清理进程，不拖垮整批",
                },
                "use_proxy": {
                    "type": "boolean",
                    "default": False,
                    "description": "本次调用对海外站点强制走 WEBSEARCH_PROXY（即使 WEBSEARCH_PROXY_MODE=off）；国内站点仍直连",
                },
                "format": {"type": "string", "enum": ["markdown", "json"], "default": "markdown"},
            },
            "required": [],
        },
    },
    {
        "name": "web_status",
        "description": "查看各引擎健康状态、半开熔断冷却、24h 成功率与 P50/P90 延迟、月度额度、FTS5 缓存与代理/WSL 保活状态。",
        "annotations": {
            "title": "Web Status",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
]

ENGINE_LIMITS: dict[str, dict[str, float]] = {
    "so360": {"min_interval": 0.6, "capacity": 30, "refill_per_min": 30},
    "ddg": {"min_interval": 3.0, "capacity": 5, "refill_per_min": 5},
    "tavily": {"min_interval": 0.5, "capacity": 20, "refill_per_min": 20},
    "exa": {"min_interval": 0.5, "capacity": 20, "refill_per_min": 20},
    "serper": {"min_interval": 0.5, "capacity": 20, "refill_per_min": 20},
    "openalex": {"min_interval": 0.3, "capacity": 40, "refill_per_min": 40},
    "crossref": {"min_interval": 0.5, "capacity": 30, "refill_per_min": 30},
    "github": {"min_interval": 2.0, "capacity": 9, "refill_per_min": 9},
    "stackexchange": {"min_interval": 0.5, "capacity": 20, "refill_per_min": 20},
    "wikipedia": {"min_interval": 0.5, "capacity": 30, "refill_per_min": 30},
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
    "exa": 15.0,
    "serper": 12.0,
    "openalex": 12.0,
    "crossref": 12.0,
    "github": 12.0,
    "stackexchange": 12.0,
    "wikipedia": 10.0,
    "quark": 6.0,
    "baidu": 10.0,
    "sogou": 10.0,
    "school": REQUEST_TIMEOUT,
    "arxiv": 12.0,
}
FAST_ENGINES = {
    "so360",
    "tavily",
    "exa",
    "serper",
    "openalex",
    "crossref",
    "github",
    "stackexchange",
    "wikipedia",
    "quark",
    "school",
    "arxiv",
}
DEFAULT_ENGINES = ("so360",)
FREE_ENGINES = {
    "so360",
    "ddg",
    "openalex",
    "crossref",
    "github",
    "stackexchange",
    "wikipedia",
    "arxiv",
    "quark",
    "baidu",
    "sogou",
}
ENGINE_LABELS = {
    "so360": "360(SearXNG)",
    "ddg": "DDG/多后端",
    "tavily": "Tavily",
    "exa": "Exa(语义)",
    "serper": "Serper(Google)",
    "openalex": "OpenAlex(学术)",
    "crossref": "Crossref(DOI)",
    "github": "GitHub",
    "stackexchange": "StackOverflow",
    "wikipedia": "Wikipedia",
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


def _load_secret(env_name: str, file_name: str) -> str:
    key = os.environ.get(env_name, "").strip()
    if key:
        return key
    try:
        return Path(__file__).with_name(file_name).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def load_key() -> str:
    return _load_secret("NUAA_API_KEY", "key.txt")


def load_tavily_key() -> str:
    return _load_secret("TAVILY_API_KEY", "tavily_key.txt")


def load_exa_key() -> str:
    return _load_secret("EXA_API_KEY", "exa_key.txt")


def load_serper_key() -> str:
    return _load_secret("SERPER_API_KEY", "serper_key.txt")


def load_github_token() -> str:
    return _load_secret("GITHUB_TOKEN", "github_token.txt")


# ---------------------------------------------------------------- 自适应代理路由

_PROXY_CACHE: dict[str, Any] = {"ts": 0.0, "ok": False, "url": ""}
_PROXY_LOCK = threading.Lock()
# host -> (ts, prefer_proxy) 短期路由健康缓存（15 分钟）
_HOST_ROUTE_CACHE: dict[str, tuple[float, bool]] = {}
_HOST_ROUTE_LOCK = threading.Lock()
_HOST_ROUTE_TTL = 900.0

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
    "weixin.qq.com",
    "weibo.com",
    "douban.com",
    "oschina.net",
    "runoob.com",
    "segmentfault.com",
    "infoq.cn",
    "aliyun.com",
    "tencent.com",
    "huaweicloud.com",
    "chsi.com.cn",
    "neea.edu.cn",
    "book118.com",
    "doc88.com",
    "docin.com",
)


def proxy_tcp_reachable(force: bool = False) -> bool:
    """探测 WEBSEARCH_PROXY 端口是否监听（无视 WEBSEARCH_PROXY_MODE，用于 use_proxy 与诊断）。"""
    if not WEBSEARCH_PROXY:
        return False
    now = time.monotonic()
    with _PROXY_LOCK:
        if (
            not force
            and _PROXY_CACHE["url"] == WEBSEARCH_PROXY
            and _PROXY_CACHE["ts"] > 0.0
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
        with socket.create_connection((host, port), timeout=0.08):
            ok = True
    except OSError:
        ok = False
    with _PROXY_LOCK:
        _PROXY_CACHE["ts"] = now
        _PROXY_CACHE["ok"] = ok
        _PROXY_CACHE["url"] = WEBSEARCH_PROXY
    return ok


def proxy_available(force: bool = False) -> bool:
    if not WEBSEARCH_PROXY or WEBSEARCH_PROXY_MODE == "off":
        return False
    if WEBSEARCH_PROXY_MODE == "always":
        return True
    return proxy_tcp_reachable(force=force)


def proxy_status_text() -> str:
    if not WEBSEARCH_PROXY:
        return "unconfigured"
    if WEBSEARCH_PROXY_MODE == "off":
        tcp = "reachable" if proxy_tcp_reachable(force=True) else "offline"
        return f"off ({WEBSEARCH_PROXY} {tcp}; use_proxy=true available)"
    if WEBSEARCH_PROXY_MODE == "always":
        return f"{WEBSEARCH_PROXY} (mode=always)"
    state = "online" if proxy_tcp_reachable(force=True) else "offline -> fallback direct"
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


def choose_proxy_route(url: str, force_proxy: bool = False) -> bool:
    """结合国内外域名与 15 分钟主机健康缓存决定是否走代理。"""
    if is_domestic_host(url):
        return False
    if force_proxy:
        return bool(WEBSEARCH_PROXY)
    host = extract_host(url)
    if host:
        now = time.monotonic()
        with _HOST_ROUTE_LOCK:
            cached = _HOST_ROUTE_CACHE.get(host)
            if cached and now - cached[0] < _HOST_ROUTE_TTL:
                prefer_proxy = cached[1]
                if prefer_proxy and proxy_available():
                    return True
                if not prefer_proxy:
                    return False
    return proxy_available()


def record_host_route(url: str, used_proxy: bool) -> None:
    host = extract_host(url)
    if not host or is_domestic_host(host):
        return
    with _HOST_ROUTE_LOCK:
        if len(_HOST_ROUTE_CACHE) > 512:
            _HOST_ROUTE_CACHE.clear()
        _HOST_ROUTE_CACHE[host] = (time.monotonic(), bool(used_proxy))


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


def detect_html_meta_charset(raw: bytes) -> str:
    head = raw[:4096].decode("ascii", errors="ignore")
    m = re.search(r"<meta[^>]+charset\s*=\s*[\"']?\s*([A-Za-z0-9_.:-]+)", head, re.I)
    if m:
        declared = m.group(1).strip().lower()
        return "gb18030" if declared in ("gb2312", "gbk") else declared
    return ""


def decode_body(raw: bytes, content_type: str = "") -> str:
    candidates: list[str] = []
    if content_type:
        m = re.search(r"charset\s*=\s*[\"']?([A-Za-z0-9_.:-]+)", content_type, re.I)
        if m:
            declared = m.group(1).strip().lower()
            if declared in ("gb2312", "gbk"):
                declared = "gb18030"
            candidates.append(declared)
    meta_enc = detect_html_meta_charset(raw)
    if meta_enc and meta_enc not in candidates:
        candidates.append(meta_enc)
    if "utf-8" not in candidates:
        candidates.append("utf-8")
    for enc in candidates:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    # 可选 charset_normalizer 精准探测（解决无声明的 GBK/Big5/Shift-JIS 老旧网页）
    try:
        from charset_normalizer import from_bytes  # type: ignore

        best = from_bytes(raw[:65536]).best()
        if best and best.encoding:
            enc = "gb18030" if best.encoding.lower() in ("gb2312", "gbk") else best.encoding
            try:
                return raw.decode(enc)
            except (UnicodeDecodeError, LookupError):
                pass
    except Exception:
        pass
    try:
        return raw.decode("gb18030")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


def text_of(s: str) -> str:
    s = re.sub(r"<script.*?</script>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<style.*?</style>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<!--.*?-->", " ", s, flags=re.S)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html_lib.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def clamp_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def clamp_float(value: Any, default: float, low: float, high: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


_TRACKING_PARAMS = {
    "spm",
    "scm",
    "fbclid",
    "gclid",
    "msclkid",
    "mc_cid",
    "mc_eid",
    "igshid",
    "ref_src",
    "ref_url",
    "vd_source",
}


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
            if not key.lower().startswith("utm_") and key.lower() not in _TRACKING_PARAMS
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


# ---------------------------------------------------------------- 提示词注入防护

_INVISIBLE_CHARS_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
_UNTRUSTED_TAG_RE = re.compile(r"(</?\s*untrusted_web_content\b)", re.I)


def sanitize_untrusted_text(text: str) -> str:
    """移除零宽/方向覆盖隐蔽字符，并转义任何试图闭合隔离边界的标签。"""
    cleaned = _INVISIBLE_CHARS_RE.sub("", text or "")
    cleaned = _UNTRUSTED_TAG_RE.sub(lambda m: "&lt;" + m.group(1)[1:], cleaned)
    return cleaned


def wrap_untrusted_content(text: str, source: str = "") -> tuple[str, str]:
    """用带随机 nonce 的边界标签包裹外部不可信网页数据，防止标签逃逸注入。"""
    nonce = secrets.token_hex(4)
    tag = f"untrusted_web_content_{nonce}"
    safe_body = sanitize_untrusted_text(text) or "(无正文)"
    attr = f' source="{source}"' if source else ""
    return f"<{tag}{attr}>\n{safe_body}\n</{tag}>", tag


# ---------------------------------------------------------------- HTTP 与 SSRF


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def assert_public_url(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ValueError("只允许 http/https")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise ValueError("URL 缺少 host")
    if ALLOW_PRIVATE:
        return
    if (
        host == "localhost"
        or host.endswith(".local")
        or host.endswith(".internal")
        or host == "metadata.google.internal"
    ):
        raise ValueError("禁止访问本地/内网地址")
    # 直接 IP 字面量快速校验
    try:
        literal_ip = ipaddress.ip_address(host)
        if _is_forbidden_ip(literal_ip):
            raise ValueError(f"禁止访问内网地址：{host}")
        return
    except ValueError as exc:
        if "禁止访问内网地址" in str(exc):
            raise
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if _is_forbidden_ip(ip):
            raise ValueError(f"禁止访问内网地址：{host} -> {ip}")


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        assert_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def direct_opener(
    cookie_jar: CookieJar | None = None,
    safe_redirect: bool = False,
    allow_proxy: bool = False,
    force_proxy: bool = False,
) -> urllib.request.OpenerDirector:
    if WEBSEARCH_PROXY and (force_proxy or (allow_proxy and proxy_available())):
        proxy_handler = urllib.request.ProxyHandler({"http": WEBSEARCH_PROXY, "https": WEBSEARCH_PROXY})
    else:
        proxy_handler = urllib.request.ProxyHandler({})
    handlers: list[Any] = [proxy_handler]
    if cookie_jar is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(cookie_jar))
    if safe_redirect:
        handlers.append(SafeRedirectHandler())
    return urllib.request.build_opener(*handlers)


def browser_headers(lang: str = "zh-CN", accept_markdown: bool = False) -> dict[str, str]:
    accept = (
        "text/markdown, text/html;q=0.9, application/xhtml+xml;q=0.8, */*;q=0.7"
        if accept_markdown
        else "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8"
    )
    return {
        "User-Agent": UA_CHROME,
        "Accept": accept,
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


def _curl_cffi_get(
    url: str,
    headers: dict[str, str],
    timeout: float,
    max_bytes: int,
    safe_redirect: bool,
    use_proxy: bool,
    cancel_event: threading.Event | None = None,
) -> tuple[int, str, dict[str, str], bytes]:
    """用 curl_cffi 伪装 Chrome TLS 指纹，并手动逐跳重定向以严格执行 SSRF 校验。"""
    from curl_cffi import requests as c_req  # type: ignore

    proxies = {"http": WEBSEARCH_PROXY, "https": WEBSEARCH_PROXY} if (use_proxy and WEBSEARCH_PROXY) else None
    current_url = url
    req_headers = {k: v for k, v in headers.items() if k.lower() != "accept-encoding"}
    deadline = time.monotonic() + timeout

    for _hop in range(9):
        if cancel_event is not None and cancel_event.is_set():
            raise TimeoutError("请求已取消")
        if safe_redirect:
            assert_public_url(current_url)
        rem = deadline - time.monotonic()
        if rem <= 0.1:
            raise TimeoutError("HTTP 请求超时")
        resp = c_req.get(
            current_url,
            headers=req_headers,
            proxies=proxies,
            impersonate="chrome",
            timeout=rem,
            allow_redirects=False,
            stream=True,
        )
        try:
            status = int(resp.status_code)
            hdrs = {str(k): str(v) for k, v in resp.headers.items()}
            if status in (301, 302, 303, 307, 308):
                loc = ""
                for hk, hv in hdrs.items():
                    if hk.lower() == "location":
                        loc = hv.strip()
                        break
                if loc:
                    next_url = urllib.parse.urljoin(current_url, loc)
                    current_url = next_url
                    continue
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=65536):
                if cancel_event is not None and cancel_event.is_set():
                    raise TimeoutError("请求已取消")
                if not chunk:
                    continue
                if total + len(chunk) > max_bytes:
                    chunks.append(chunk[: max_bytes - total])
                    break
                chunks.append(chunk)
                total += len(chunk)
                if time.monotonic() > deadline:
                    raise TimeoutError("HTTP 正文读取超时")
            return status, current_url, hdrs, b"".join(chunks)
        finally:
            try:
                resp.close()
            except Exception:
                pass
    raise RuntimeError("HTTP 重定向次数过多（> 8 跳）")


def http_get(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: float = REQUEST_TIMEOUT,
    cookie_jar: CookieJar | None = None,
    max_bytes: int = MAX_PAGE_BYTES,
    safe_redirect: bool = False,
    allow_proxy: bool = False,
    force_proxy: bool = False,
    impersonate: bool = False,
    cancel_event: threading.Event | None = None,
) -> tuple[int, str, dict[str, str], bytes]:
    if cancel_event is not None and cancel_event.is_set():
        raise TimeoutError("请求已取消")
    use_proxy = bool(WEBSEARCH_PROXY and (force_proxy or (allow_proxy and proxy_available())))
    if impersonate and cookie_jar is None:
        try:
            return _curl_cffi_get(
                url,
                headers=headers or {},
                timeout=timeout,
                max_bytes=max_bytes,
                safe_redirect=safe_redirect,
                use_proxy=use_proxy,
                cancel_event=cancel_event,
            )
        except ImportError:
            pass
        except (ValueError, TimeoutError):
            raise
        except Exception as exc:
            # 常见网络错误直接抛给上层自适应代理逻辑处理，其余非网络错误可回退 urllib
            exc_name = type(exc).__name__.lower()
            if any(k in exc_name for k in ("timeout", "connection", "proxy", "ssl", "curl")):
                raise OSError(f"{type(exc).__name__}: {exc}") from exc

    req = urllib.request.Request(url, headers=headers or {})
    opener = direct_opener(cookie_jar, safe_redirect, allow_proxy=allow_proxy, force_proxy=force_proxy)
    try:
        with opener.open(req, timeout=timeout) as resp:
            hdrs = dict(resp.headers)
            raw = resp.read(max_bytes + 1)
            return resp.status, resp.geturl(), hdrs, _decompress_body(raw, hdrs, max_bytes)
    except urllib.error.HTTPError as exc:
        hdrs = dict(exc.headers or {})
        raw = exc.read(max_bytes + 1) if exc.fp else b""
        return exc.code, exc.geturl(), hdrs, _decompress_body(raw, hdrs, max_bytes)
