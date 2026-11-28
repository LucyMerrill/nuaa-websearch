#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""网页正文抽取、PDF 解析、加权抽段与无头浏览器兜底。"""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from config import (
    BROWSER_PATH,
    MAX_PAGE_BYTES,
    PAGE_CACHE_TTL,
    REQUEST_TIMEOUT,
    WEBSEARCH_PROXY,
    WEBSEARCH_PROXY_MODE,
    assert_public_url,
    browser_headers,
    canonical_url,
    decode_body,
    http_get,
    is_domestic_host,
    log,
    proxy_available,
    rewrite_github_raw_url,
    text_of,
)
from fusion import weighted_query_terms


class MarkdownExtractor(HTMLParser):
    # 注意：input 是 void 元素，没有 </input>；放进 SKIP 会让 skip_depth 永远减不回去。
    SKIP = {"script", "style", "noscript", "svg", "iframe", "nav", "footer", "aside", "form", "button", "select"}
    BLOCKS = {"p", "div", "section", "article", "main", "header", "tr", "blockquote", "ul", "ol", "table"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0
        self.title = ""
        self.in_title = False
        self.in_pre = False
        self.href_stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in self.SKIP:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if tag == "title":
            self.in_title = True
            return
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self.parts.append("\n" + "#" * int(tag[1]) + " ")
        elif tag in self.BLOCKS:
            self.parts.append("\n")
        elif tag == "br":
            self.parts.append("\n")
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag == "pre":
            self.parts.append("\n```\n")
            self.in_pre = True
        elif tag == "a":
            href = dict(attrs).get("href") or ""
            self.href_stack.append(href)
            if href:
                self.parts.append("[")
        elif tag == "img":
            attrs_map = dict(attrs)
            alt = attrs_map.get("alt") or ""
            src = attrs_map.get("src") or ""
            if src:
                self.parts.append(f"![{alt}]({src})")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self.SKIP:
            if self.skip_depth:
                self.skip_depth -= 1
            return
        if self.skip_depth:
            return
        if tag == "title":
            self.in_title = False
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6", "li") or tag in self.BLOCKS:
            self.parts.append("\n")
        elif tag == "pre":
            self.parts.append("\n```\n")
            self.in_pre = False
        elif tag == "a":
            href = self.href_stack.pop() if self.href_stack else ""
            if href:
                self.parts.append(f"]({href})")

    def handle_data(self, data: str) -> None:
        if self.skip_depth:
            return
        if self.in_title:
            self.title += data
        if self.in_pre:
            self.parts.append(data)
        else:
            self.parts.append(re.sub(r"\s+", " ", data))

    def get_text(self) -> str:
        text = "".join(self.parts)
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()


def fragment_text(fragment: str) -> str:
    """从 HTML 片段里取可见文本；属性里的 JSON 不会被当成正文。"""
    parser = MarkdownExtractor()
    try:
        parser.feed(fragment)
    except Exception:
        return text_of(fragment)
    text = parser.get_text()
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def extract_html(
    raw: bytes | str,
    url: str,
    main_only: bool = True,
    content_type: str = "",
) -> tuple[str, str, str]:
    body = raw if isinstance(raw, str) else decode_body(raw, content_type)
    title_match = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
    title = text_of(title_match.group(1)) if title_match else ""

    if main_only:
        try:
            import trafilatura  # type: ignore

            extracted = trafilatura.extract(
                body,
                url=url,
                include_links=True,
                include_formatting=True,
                output_format="markdown",
            )
            if extracted and len(extracted) > 200:
                return title, extracted.strip(), "trafilatura"
        except Exception:
            pass

        for pattern in (r"<article\b[^>]*>(.*?)</article>", r"<main\b[^>]*>(.*?)</main>"):
            match = re.search(pattern, body, re.S | re.I)
            if match and len(text_of(match.group(1))) > 300:
                body = match.group(1)
                break
    else:
        plain = text_of(body)
        return title, plain, "plain"

    parser = MarkdownExtractor()
    parser.feed(body)
    content = parser.get_text()
    return title or parser.title.strip(), content, "builtin"


def extract_markdown_toc(content: str, max_entries: int = 25) -> list[dict]:
    if not content:
        return []
    toc: list[dict] = []
    offset = 0
    in_fence = False
    for line in content.splitlines(keepends=True):
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            offset += len(line)
            continue
        if not in_fence:
            m = re.match(r"^(#{1,4})\s+(.+?)\s*$", stripped)
            if m:
                heading = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", m.group(2)).strip(" #")
                if heading:
                    toc.append({"level": len(m.group(1)), "title": heading[:80], "start": offset})
                    if len(toc) >= max_entries:
                        break
        offset += len(line)
    return toc


def extract_pdf(raw: bytes) -> tuple[str, str, str]:
    try:
        import fitz  # type: ignore

        doc = fitz.open(stream=raw, filetype="pdf")
        try:
            meta_title = ((doc.metadata or {}).get("title") or "").strip()
            pages: list[str] = []
            for idx in range(min(len(doc), 30)):
                try:
                    pages.append(doc[idx].get_text("text") or "")
                except Exception:
                    continue
            return meta_title, "\n\n".join(pages).strip(), "pymupdf"
        finally:
            doc.close()
    except Exception:
        pass

    try:
        from pypdf import PdfReader  # type: ignore
    except Exception as exc:
        raise RuntimeError(
            "PDF 需要 pymupdf 或 pypdf：`pip install pymupdf` / `pip install pypdf`"
        ) from exc
    reader = PdfReader(io.BytesIO(raw))
    pages = []
    for page in reader.pages[:30]:
        try:
            pages.append(page.extract_text() or "")
        except Exception:
            continue
    return "", "\n\n".join(pages).strip(), "pypdf"


def select_passages(content: str, question: str, max_passages: int = 5) -> str:
    paragraphs = [p.strip() for p in re.split(r"\n{2,}", content) if len(p.strip()) >= 40]
    if not paragraphs:
        return content
    terms = weighted_query_terms(question)
    if not terms:
        return "\n\n---\n\n".join(paragraphs[:max_passages])
    total_weight = sum(terms.values()) or 1.0
    boilerplate = (
        "版权声明",
        "相关推荐",
        "阅读详情",
        "扫码",
        "关注公众号",
        "点赞",
        "收藏",
        "分享",
        "转载请注明",
        "本文为博主原创",
        "登录后",
        "展开全文",
    )
    scored: list[tuple[float, str]] = []
    for paragraph in paragraphs:
        lowered = paragraph.lower()
        matched_weight = 0.0
        freq_score = 0.0
        for term, weight in terms.items():
            cnt = lowered.count(term)
            if cnt > 0:
                matched_weight += weight
                freq_score += weight * min(cnt, 3)
        if freq_score <= 0.0:
            continue
        coverage = 0.5 + 0.5 * (matched_weight / total_weight)
        penalty = 0.15 if any(marker in paragraph for marker in boilerplate) else 1.0
        penalty /= 1.0 + paragraph.count("](") * 0.15
        scored.append((freq_score * coverage * penalty / (len(paragraph) ** 0.5), paragraph))
    scored.sort(key=lambda item: item[0], reverse=True)
    selected = [paragraph for _, paragraph in scored[:max_passages]] or paragraphs[:max_passages]
    return "\n\n---\n\n".join(selected)


_BROWSER_SEM = threading.Semaphore(2)


def find_browser() -> str:
    if BROWSER_PATH:
        return BROWSER_PATH
    for cmd in (
        "msedge",
        "microsoft-edge",
        "microsoft-edge-stable",
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
        "chrome",
    ):
        found = shutil.which(cmd)
        if found:
            return found
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/usr/bin/google-chrome",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    ]
    for candidate in candidates:
        if Path(candidate).exists():
            return candidate
    return ""


def browser_dom(url: str) -> str:
    browser = find_browser()
    if not browser:
        raise RuntimeError("未找到 Edge/Chrome；可用 WEBSEARCH_BROWSER_PATH 指定")
    with _BROWSER_SEM:
        with tempfile.TemporaryDirectory(prefix="websearch-browser-") as profile:
            command = [
                browser,
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                f"--user-data-dir={profile}",
                "--virtual-time-budget=8000",
                "--dump-dom",
            ]
            no_sandbox = os.environ.get("WEBSEARCH_BROWSER_NO_SANDBOX", "").strip().lower() in ("1", "true", "yes")
            if no_sandbox or getattr(os, "geteuid", lambda: -1)() == 0:
                command.append("--no-sandbox")
            if not is_domestic_host(url) and proxy_available():
                command.append(f"--proxy-server={WEBSEARCH_PROXY}")
            command.append(url)
            proc = subprocess.run(command, capture_output=True, timeout=15)
            raw = proc.stdout
    if isinstance(raw, bytes):
        text = decode_body(raw)
    else:
        text = raw or ""
    if not text:
        stderr = proc.stderr
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        raise RuntimeError(f"浏览器无输出：{(stderr or '')[:200]}")
    return text


def fetch_page(
    url: str,
    max_chars: int = 12000,
    start: int = 0,
    question: str = "",
    render: str = "auto",
    main_only: bool = True,
    refresh: bool = False,
    deadline: float | None = None,
    cache: Any = None,
) -> dict:
    if deadline is not None and time.time() > deadline:
        raise TimeoutError("web_read 总时间超限")
    fetch_url = rewrite_github_raw_url(url)
    is_github_raw = fetch_url != url
    assert_public_url(fetch_url)
    page_cache_key = f"{canonical_url(url)}|main={int(main_only)}"
    cached = None if (refresh or cache is None) else cache.get_page(page_cache_key, PAGE_CACHE_TTL)
    if cached and render == "browser" and not (cached.get("extractor") or "").startswith("browser/"):
        cached = None
    if cached:
        title = cached["title"]
        content = cached["content"]
        extractor = cached["extractor"]
        status = cached["status"]
        content_type = cached["content_type"]
        final_url = fetch_url
    else:
        domestic = is_domestic_host(fetch_url)
        use_proxy = (not domestic) and proxy_available()
        try:
            status, final_url, headers, raw = http_get(
                fetch_url,
                headers=browser_headers(),
                timeout=REQUEST_TIMEOUT,
                max_bytes=MAX_PAGE_BYTES,
                safe_redirect=True,
                allow_proxy=use_proxy,
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if (not domestic) and (not use_proxy) and WEBSEARCH_PROXY and WEBSEARCH_PROXY_MODE != "off":
                raise RuntimeError(
                    f"{type(exc).__name__}: {exc}（海外站点直连失败，当前本地代理 {WEBSEARCH_PROXY} 未开启；如需读取可开启代理后重试）"
                ) from exc
            raise
        content_type = ""
        for header_name, header_value in headers.items():
            if header_name.lower() == "content-type":
                content_type = (header_value or "").lower()
                break
        title = ""
        content = ""
        extractor = "none"
        is_pdf = "pdf" in content_type or raw.startswith(b"%PDF-")
        is_html = (not is_pdf) and ("html" in content_type or b"<html" in raw[:2000].lower())
        if is_pdf:
            title, content, extractor = extract_pdf(raw)
        elif is_html:
            title, content, extractor = extract_html(raw, final_url, main_only=main_only, content_type=content_type)
        else:
            content = decode_body(raw, content_type)
            if is_github_raw:
                extractor = "github_raw"
                title = Path(urllib.parse.urlsplit(fetch_url).path).name
            else:
                extractor = "raw"
        page_is_ok = status < 400 and "404" not in (title or "") and "not found" not in (title or "").lower()
        has_browser_time = deadline is None or time.time() < deadline - 2
        if (
            is_html
            and (not is_github_raw)
            and render in ("auto", "browser")
            and page_is_ok
            and has_browser_time
            and (render == "browser" or len(content) < 400)
        ):
            try:
                dom = browser_dom(final_url or fetch_url)
                browser_title, browser_content, browser_extractor = extract_html(
                    dom, final_url or fetch_url, main_only=main_only
                )
                if len(browser_content) > len(content):
                    title = browser_title or title
                    content = browser_content
                    extractor = "browser/" + browser_extractor
            except Exception as exc:
                log(f"browser fallback failed for {url}: {exc}")
        if cache is not None and page_is_ok and len(content.strip()) >= 100:
            cache.set_page(page_cache_key, status, content_type, title, content, extractor)

    if question:
        content = select_passages(content, question)
    toc = extract_markdown_toc(content)
    chunk = content[start : start + max_chars]
    truncated = len(content) > start + max_chars
    return {
        "url": url,
        "final_url": final_url,
        "status": status,
        "content_type": content_type,
        "title": title,
        "extractor": extractor,
        "chars": len(content),
        "truncated": truncated,
        "next_start": start + len(chunk) if truncated else None,
        "toc": toc,
        "content": chunk,
    }
