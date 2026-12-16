#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v4.0 四级网页与文档读取管道：协议直读、curl_cffi 伪装、Trafilatura/PDF/DOCX/XLSX、附件清单、章节感知抽段与安全无头兜底。"""

from __future__ import annotations

import contextlib
import html as html_lib
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from cache import Singleflight
from config import (
    ADAPTIVE_PROXY_RETRY,
    BROWSER_PATH,
    MAX_PAGE_BYTES,
    PAGE_CACHE_TTL,
    REQUEST_TIMEOUT,
    WEBSEARCH_PROXY,
    WEBSEARCH_PROXY_MODE,
    assert_public_url,
    browser_headers,
    canonical_url,
    choose_proxy_route,
    decode_body,
    extract_date,
    http_get,
    is_domestic_host,
    log,
    proxy_available,
    proxy_tcp_reachable,
    record_host_route,
    rewrite_github_raw_url,
    text_of,
)
from fusion import weighted_query_terms

_PAGE_SINGLEFLIGHT = Singleflight()

# ---------------------------------------------------------------- HTML 解析与元数据/附件抽取

_ATTACHMENT_EXTS = (".pdf", ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt", ".zip", ".rar", ".7z", ".csv")


def strip_hidden_html(body: str) -> str:
    """移除 HTML 注释与明显不可见的隐藏节点，降低隐蔽 Prompt Injection 风险。"""
    cleaned = re.sub(r"<!--.*?-->", " ", body, flags=re.S)
    cleaned = re.sub(
        r"<(div|span|p|section)\b[^>]*style\s*=\s*[\"'][^\"']*(?:display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0\b)[^\"']*[\"'][^>]*>.*?</\1>",
        " ",
        cleaned,
        flags=re.S | re.I,
    )
    return cleaned


def extract_page_metadata(body: str, base_url: str) -> dict[str, Any]:
    """提取 OpenGraph/meta 作者与发布日期，以及页面中的 PDF/Office 附件下载直链。"""
    meta: dict[str, Any] = {"author": "", "published": "", "attachments": []}
    for m in re.finditer(r"<meta\b([^>]+)>", body[:60000], re.S | re.I):
        attrs = m.group(1)
        name_m = re.search(r'(?:name|property)\s*=\s*["\']([^"\']+)["\']', attrs, re.I)
        val_m = re.search(r'content\s*=\s*["\']([^"\']+)["\']', attrs, re.I)
        if not name_m or not val_m:
            continue
        key = name_m.group(1).strip().lower()
        val = html_lib.unescape(val_m.group(1)).strip()
        if not val:
            continue
        if not meta["author"] and key in ("author", "article:author", "dc.creator"):
            meta["author"] = val[:80]
        if not meta["published"] and key in (
            "article:published_time",
            "og:updated_time",
            "pubdate",
            "publishdate",
            "date",
            "dc.date",
            "datepublished",
        ):
            meta["published"] = extract_date(val) or val[:20]

    seen_att: set[str] = set()
    attachments: list[dict[str, str]] = []
    for m in re.finditer(r"<a\b([^>]*)>(.*?)</a>", body, re.S | re.I):
        attrs, inner = m.group(1), m.group(2)
        href_m = re.search(r'href\s*=\s*["\']([^"\']+)["\']', attrs, re.I)
        if not href_m:
            continue
        raw_href = html_lib.unescape(href_m.group(1)).strip()
        if not raw_href or raw_href.startswith(("#", "javascript:", "mailto:")):
            continue
        abs_url = urllib.parse.urljoin(base_url, raw_href)
        path_lower = urllib.parse.urlsplit(abs_url).path.lower()
        if not any(path_lower.endswith(ext) for ext in _ATTACHMENT_EXTS):
            continue
        canon = canonical_url(abs_url)
        if canon in seen_att:
            continue
        seen_att.add(canon)
        label = text_of(inner)[:100] or Path(urllib.parse.urlsplit(abs_url).path).name
        attachments.append({"title": label, "url": abs_url})
        if len(attachments) >= 12:
            break
    meta["attachments"] = attachments
    return meta


class MarkdownExtractor(HTMLParser):
    # 注意：input 是 void 元素，没有 </input>；放进 SKIP 会让 skip_depth 永远减不回去。
    SKIP = {"script", "style", "noscript", "svg", "iframe", "nav", "footer", "aside", "form", "button", "select"}
    BLOCKS = {"p", "div", "section", "article", "main", "header", "blockquote", "ul", "ol"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0
        self.title = ""
        self.in_title = False
        self.in_pre = False
        self.href_stack: list[str] = []
        self.in_table = False
        self.table_rows: list[list[str]] = []
        self.current_row: list[str] | None = None
        self.current_cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in self.SKIP:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        attrs_map = dict(attrs)
        if tag == "title":
            self.in_title = True
            return
        if tag == "table":
            self.in_table = True
            self.table_rows = []
            return
        if self.in_table:
            if tag == "tr":
                self.current_row = []
                return
            if tag in ("td", "th"):
                self.current_cell = []
                return
            if tag == "br" and self.current_cell is not None:
                self.current_cell.append(" ")
                return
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
            lang = ""
            cls = attrs_map.get("class") or ""
            lm = re.search(r"(?:language|lang)-([a-z0-9_+#.-]+)", cls, re.I)
            if lm:
                lang = lm.group(1)
            self.parts.append(f"\n```{lang}\n")
            self.in_pre = True
        elif tag == "code" and self.in_pre:
            cls = attrs_map.get("class") or ""
            lm = re.search(r"(?:language|lang)-([a-z0-9_+#.-]+)", cls, re.I)
            if lm and self.parts and self.parts[-1] == "\n```\n":
                self.parts[-1] = f"\n```{lm.group(1)}\n"
        elif tag == "a":
            href = attrs_map.get("href") or ""
            self.href_stack.append(href)
            if href:
                self.parts.append("[")
        elif tag == "img":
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
            return
        if tag == "table" and self.in_table:
            self.in_table = False
            self._flush_table()
            return
        if self.in_table:
            if tag in ("td", "th") and self.current_cell is not None:
                cell_text = re.sub(r"\s+", " ", "".join(self.current_cell)).strip().replace("|", "\\|")
                if self.current_row is not None:
                    self.current_row.append(cell_text)
                self.current_cell = None
            elif tag == "tr" and self.current_row is not None:
                if any(self.current_row):
                    self.table_rows.append(self.current_row)
                self.current_row = None
            return
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6", "li") or tag in self.BLOCKS:
            self.parts.append("\n")
        elif tag == "pre":
            self.parts.append("\n```\n")
            self.in_pre = False
        elif tag == "a":
            href = self.href_stack.pop() if self.href_stack else ""
            if href:
                self.parts.append(f"]({href})")

    def _flush_table(self) -> None:
        if not self.table_rows:
            return
        ncols = max(len(r) for r in self.table_rows)
        if ncols <= 0:
            return
        padded = [r + [""] * (ncols - len(r)) for r in self.table_rows]
        md_lines = [
            "",
            "| " + " | ".join(padded[0]) + " |",
            "| " + " | ".join(["---"] * ncols) + " |",
        ]
        for row in padded[1:]:
            md_lines.append("| " + " | ".join(row) + " |")
        md_lines.append("")
        self.parts.append("\n".join(md_lines))
        self.table_rows = []

    def handle_data(self, data: str) -> None:
        if self.skip_depth:
            return
        if self.in_title:
            self.title += data
            return
        if self.in_table:
            if self.current_cell is not None:
                self.current_cell.append(data)
            return
        if self.in_pre:
            self.parts.append(data)
        else:
            self.parts.append(re.sub(r"\s+", " ", data))

    def get_text(self) -> str:
        if self.in_table:
            self._flush_table()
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


_BLOCK_MARKERS = (
    "当前访问疑似攻击行为",
    "访问被拦截",
    "访问被禁止",
    "403 Forbidden",
    "Access Denied",
    "Just a moment",
    "Checking your browser",
    "Attention Required! | Cloudflare",
    "人机验证",
    "请输入验证码",
    "请完成安全验证",
    "captcha",
)


def looks_blocked(text: str) -> bool:
    """浏览器兜底或 HTTP 抓取撞上 WAF/验证码拦截页时识别出来，避免覆盖真实正文或污染缓存。"""
    head = (text or "")[:800].lower()
    return any(marker.lower() in head for marker in _BLOCK_MARKERS)


def extract_html(
    raw: bytes | str,
    url: str,
    main_only: bool = True,
    content_type: str = "",
) -> tuple[str, str, str]:
    body = raw if isinstance(raw, str) else decode_body(raw, content_type)
    title_match = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
    title = text_of(title_match.group(1)) if title_match else ""
    clean_body = strip_hidden_html(body)

    if main_only:
        try:
            import trafilatura  # type: ignore

            plain_len = len(text_of(clean_body))
            extracted = trafilatura.extract(
                clean_body,
                url=url,
                include_links=True,
                include_formatting=True,
                include_tables=True,
                output_format="markdown",
            )
            if extracted and len(extracted) > 200:
                if plain_len < 3000 or len(extracted) >= plain_len * 0.12:
                    return title, extracted.strip(), "trafilatura"
            # 二级高质量召回：覆盖率不足时先用 favor_recall=True（保留编号条目与表格），仍不足再回退 builtin
            recalled = trafilatura.extract(
                clean_body,
                url=url,
                include_links=True,
                include_formatting=True,
                include_tables=True,
                favor_recall=True,
                output_format="markdown",
            )
            if recalled and len(recalled) > 200:
                if plain_len < 3000 or len(recalled) >= plain_len * 0.12:
                    return title, recalled.strip(), "trafilatura/recall"
        except Exception:
            pass

        for pattern in (r"<article\b[^>]*>(.*?)</article>", r"<main\b[^>]*>(.*?)</main>"):
            match = re.search(pattern, clean_body, re.S | re.I)
            if match and len(text_of(match.group(1))) > 300:
                clean_body = match.group(1)
                break
    else:
        plain = text_of(clean_body)
        return title, plain, "plain"

    parser = MarkdownExtractor()
    parser.feed(clean_body)
    content = parser.get_text()
    return title or parser.title.strip(), content, "builtin"


# ---------------------------------------------------------------- 多格式文档解析（PDF / DOCX / XLSX / PPTX）


def _import_pymupdf() -> Any:
    try:
        import pymupdf  # type: ignore

        return pymupdf
    except ImportError:
        import fitz  # type: ignore

        return fitz


def extract_pdf(raw: bytes) -> tuple[str, str, str]:
    # 1) 优先 pymupdf4llm：保留多栏排版、标题层级与 Markdown 表格
    try:
        fitz = _import_pymupdf()
        import pymupdf4llm  # type: ignore

        doc = fitz.open(stream=raw, filetype="pdf")
        try:
            meta_title = ((doc.metadata or {}).get("title") or "").strip()
            pages_list = list(range(min(len(doc), 30)))
            with contextlib.redirect_stdout(sys.stderr):
                md = pymupdf4llm.to_markdown(doc, pages=pages_list)
            if md and len(md.strip()) >= 80:
                return meta_title, md.strip(), "pymupdf4llm"
        finally:
            doc.close()
    except Exception:
        pass

    # 2) 次选 pymupdf / fitz
    try:
        fitz = _import_pymupdf()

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

    # 3) 兜底 pypdf
    try:
        from pypdf import PdfReader  # type: ignore
    except Exception as exc:
        raise RuntimeError(
            "PDF 需要 pymupdf4llm / pymupdf 或 pypdf：`pip install pymupdf4llm` / `pip install pymupdf`"
        ) from exc
    reader = PdfReader(io.BytesIO(raw))
    pages = []
    for page in reader.pages[:30]:
        try:
            pages.append(page.extract_text() or "")
        except Exception:
            continue
    return "", "\n\n".join(pages).strip(), "pypdf"


def extract_docx(raw: bytes) -> tuple[str, str, str]:
    """零依赖解析 .docx（保留标题层级、段落与完整 Markdown 表格）。"""
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        if "word/document.xml" not in zf.namelist():
            raise RuntimeError("无效的 DOCX 文件：缺少 word/document.xml")
        title = ""
        if "docProps/core.xml" in zf.namelist():
            try:
                core_root = ET.fromstring(zf.read("docProps/core.xml"))
                for elem in core_root.iter():
                    if elem.tag.endswith("}title") and elem.text:
                        title = elem.text.strip()
                        break
            except Exception:
                pass
        root = ET.fromstring(zf.read("word/document.xml"))
        body = root.find("w:body", ns)
        if body is None:
            return title, "", "docx_builtin"
        blocks: list[str] = []
        for child in body:
            local = child.tag.rsplit("}", 1)[-1]
            if local == "p":
                pstyle = ""
                ppr = child.find("w:pPr", ns)
                if ppr is not None:
                    ps = ppr.find("w:pStyle", ns)
                    if ps is not None:
                        pstyle = ps.attrib.get(f"{{{ns['w']}}}val", "")
                texts = [t.text for t in child.findall(".//w:t", ns) if t.text]
                line = "".join(texts).strip()
                if not line:
                    continue
                hm = re.match(r"^(?:Heading|标题)\s*(\d)$", pstyle, re.I)
                if hm:
                    lvl = max(1, min(4, int(hm.group(1))))
                    blocks.append("#" * lvl + " " + line)
                else:
                    blocks.append(line)
            elif local == "tbl":
                rows: list[list[str]] = []
                for tr in child.findall("w:tr", ns):
                    cells: list[str] = []
                    for tc in tr.findall("w:tc", ns):
                        c_parts = [
                            "".join(t.text for t in p.findall(".//w:t", ns) if t.text).strip()
                            for p in tc.findall("w:p", ns)
                        ]
                        cell_str = " ".join(p for p in c_parts if p).replace("|", "\\|")
                        cells.append(cell_str)
                    if any(cells):
                        rows.append(cells)
                if rows:
                    ncols = max(len(r) for r in rows)
                    padded = [r + [""] * (ncols - len(r)) for r in rows]
                    tbl_md = [
                        "| " + " | ".join(padded[0]) + " |",
                        "| " + " | ".join(["---"] * ncols) + " |",
                    ]
                    for r in padded[1:]:
                        tbl_md.append("| " + " | ".join(r) + " |")
                    blocks.append("\n".join(tbl_md))
        return title, "\n\n".join(blocks).strip(), "docx_builtin"


def _col_to_index(cell_ref: str) -> int:
    col = re.sub(r"[^A-Za-z]", "", cell_ref).upper()
    idx = 0
    for ch in col:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def extract_xlsx(raw: bytes) -> tuple[str, str, str]:
    """零依赖解析 .xlsx（提取全部工作表并转为 Markdown 表格）。"""
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            sroot = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in sroot:
                if si.tag.endswith("}si"):
                    texts = [el.text for el in si.iter() if el.tag.endswith("}t") and el.text]
                    shared.append("".join(texts))

        sheet_names: list[str] = []
        if "xl/workbook.xml" in zf.namelist():
            wroot = ET.fromstring(zf.read("xl/workbook.xml"))
            for el in wroot.iter():
                if el.tag.endswith("}sheet") and el.attrib.get("name"):
                    sheet_names.append(el.attrib["name"])

        sheet_files = sorted(
            n for n in zf.namelist() if re.match(r"^xl/worksheets/sheet\d+\.xml$", n)
        )
        sections: list[str] = []
        for idx, sfile in enumerate(sheet_files[:10]):
            sname = sheet_names[idx] if idx < len(sheet_names) else f"Sheet{idx + 1}"
            sroot = ET.fromstring(zf.read(sfile))
            rows: list[list[str]] = []
            for row_el in sroot.iter():
                if not row_el.tag.endswith("}row"):
                    continue
                row_map: dict[int, str] = {}
                for c_el in row_el:
                    if not c_el.tag.endswith("}c"):
                        continue
                    c_idx = _col_to_index(c_el.attrib.get("r", "A1"))
                    c_type = c_el.attrib.get("t", "")
                    val = ""
                    if c_type == "inlineStr":
                        val = "".join(t.text for t in c_el.iter() if t.tag.endswith("}t") and t.text)
                    else:
                        v_el = next((ch for ch in c_el if ch.tag.endswith("}v")), None)
                        if v_el is not None and v_el.text is not None:
                            if c_type == "s":
                                try:
                                    val = shared[int(v_el.text)]
                                except (ValueError, IndexError):
                                    val = v_el.text
                            else:
                                val = v_el.text
                    row_map[c_idx] = val.strip().replace("\n", " ").replace("|", "\\|")
                if row_map:
                    max_c = min(30, max(row_map.keys()) + 1)
                    row_list = [row_map.get(i, "") for i in range(max_c)]
                    if any(row_list):
                        rows.append(row_list)
                if len(rows) >= 200:
                    break
            if rows:
                ncols = max(len(r) for r in rows)
                padded = [r + [""] * (ncols - len(r)) for r in rows]
                md = [
                    f"## {sname}",
                    "",
                    "| " + " | ".join(padded[0]) + " |",
                    "| " + " | ".join(["---"] * ncols) + " |",
                ]
                for r in padded[1:]:
                    md.append("| " + " | ".join(r) + " |")
                sections.append("\n".join(md))
        return "", "\n\n".join(sections).strip(), "xlsx_builtin"


def extract_pptx(raw: bytes) -> tuple[str, str, str]:
    """零依赖解析 .pptx（逐页提取幻灯片文本）。"""
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        slides = sorted(
            (n for n in zf.namelist() if re.match(r"^ppt/slides/slide\d+\.xml$", n)),
            key=lambda p: int(re.search(r"(\d+)", p).group(1)),  # type: ignore[union-attr]
        )
        parts: list[str] = []
        for idx, sfile in enumerate(slides[:60], 1):
            root = ET.fromstring(zf.read(sfile))
            texts = [el.text.strip() for el in root.iter() if el.tag.endswith("}t") and el.text and el.text.strip()]
            if texts:
                parts.append(f"## Slide {idx}\n\n" + "\n".join(texts))
        return "", "\n\n".join(parts).strip(), "pptx_builtin"


def extract_office_or_markitdown(raw: bytes, ext: str) -> tuple[str, str, str]:
    if ext == ".docx":
        try:
            return extract_docx(raw)
        except Exception:
            pass
    elif ext == ".xlsx":
        try:
            return extract_xlsx(raw)
        except Exception:
            pass
    elif ext == ".pptx":
        try:
            return extract_pptx(raw)
        except Exception:
            pass
    # 可选 markitdown 兜底（处理老旧格式或其他支持格式）
    try:
        from markitdown import MarkItDown  # type: ignore

        md = MarkItDown()
        with tempfile.NamedTemporaryFile(suffix=ext or ".bin", delete=False) as tf:
            tf.write(raw)
            tmp_path = tf.name
        try:
            with contextlib.redirect_stdout(sys.stderr):
                res = md.convert(tmp_path)
            text = (getattr(res, "text_content", "") or "").strip()
            title = (getattr(res, "title", "") or "").strip()
            if text:
                return title, text, "markitdown"
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    except Exception:
        pass
    raise RuntimeError(f"无法解析文档格式 {ext}（可检查文件是否损坏）")


# ---------------------------------------------------------------- TOC 与章节感知抽段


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


def _split_section_blocks(content: str) -> list[tuple[str, str]]:
    """按段落切块并记录每个块所属的 Markdown 标题路径，避免抽段时丢掉上级标题前提。"""
    heading_stack: list[tuple[int, str]] = []
    blocks: list[tuple[str, str]] = []
    buf: list[str] = []
    in_fence = False

    def flush() -> None:
        text = "\n".join(buf).strip()
        buf.clear()
        if len(text) >= 15:
            path = " > ".join(h for _, h in heading_stack)
            blocks.append((path, text))

    for line in content.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            buf.append(line)
            continue
        if not in_fence:
            hm = re.match(r"^(#{1,4})\s+(.+?)\s*$", stripped)
            if hm:
                flush()
                lvl = len(hm.group(1))
                htitle = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", hm.group(2)).strip(" #")
                while heading_stack and heading_stack[-1][0] >= lvl:
                    heading_stack.pop()
                if htitle:
                    heading_stack.append((lvl, htitle[:60]))
                continue
            if not line.strip():
                flush()
                continue
        buf.append(line)
    flush()
    return blocks


def select_passages(content: str, question: str, max_passages: int = 5) -> str:
    # 阈值 15 字：保留通知/公告里的短编号条目（"（1）全国大学英语六级成绩总分480分及以上；"）
    blocks = _split_section_blocks(content)
    if not blocks:
        return content
    terms = weighted_query_terms(question)
    if not terms:
        return "\n\n---\n\n".join(text for _, text in blocks[:max_passages])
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
    scored: list[tuple[float, int, str, str]] = []
    for idx, (heading_path, paragraph) in enumerate(blocks):
        combined = f"{heading_path}\n{paragraph}".lower()
        matched_weight = 0.0
        freq_score = 0.0
        for term, weight in terms.items():
            cnt = combined.count(term)
            if cnt > 0:
                matched_weight += weight
                freq_score += weight * min(cnt, 3)
        if freq_score <= 0.0:
            continue
        coverage = 0.5 + 0.5 * (matched_weight / total_weight)
        penalty = 0.15 if any(marker in paragraph for marker in boilerplate) else 1.0
        penalty /= 1.0 + paragraph.count("](") * 0.15
        score = freq_score * coverage * penalty / (len(paragraph) ** 0.45)
        scored.append((score, idx, heading_path, paragraph))
    scored.sort(key=lambda item: item[0], reverse=True)
    top = scored[:max_passages]
    if not top:
        return "\n\n---\n\n".join(text for _, text in blocks[:max_passages])
    # 按原文出现顺序重排，并附带所属章节标题路径，阅读连贯且不丢前提
    top.sort(key=lambda item: item[1])
    out_chunks: list[str] = []
    for _, _, hpath, para in top:
        if hpath:
            out_chunks.append(f"[{hpath}]\n{para}")
        else:
            out_chunks.append(para)
    return "\n\n---\n\n".join(out_chunks)


# ---------------------------------------------------------------- 无头浏览器兜底（真超时 + 进程树清理）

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


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """Windows 下杀掉整棵 Edge 进程树，避免孤儿浏览器进程残留吃内存。"""
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def browser_dom(
    url: str,
    force_proxy: bool = False,
    timeout: float = 15.0,
    cancel_event: threading.Event | None = None,
) -> str:
    browser = find_browser()
    if not browser:
        raise RuntimeError("未找到 Edge/Chrome；可用 WEBSEARCH_BROWSER_PATH 指定")
    effective_timeout = max(3.0, min(20.0, float(timeout)))
    virtual_budget_ms = int(min(8000, max(2000, (effective_timeout - 2.0) * 1000)))
    with _BROWSER_SEM:
        with tempfile.TemporaryDirectory(prefix="websearch-browser-") as profile:
            command = [
                browser,
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                f"--user-data-dir={profile}",
                f"--virtual-time-budget={virtual_budget_ms}",
                "--dump-dom",
            ]
            no_sandbox = os.environ.get("WEBSEARCH_BROWSER_NO_SANDBOX", "").strip().lower() in ("1", "true", "yes")
            if no_sandbox or getattr(os, "geteuid", lambda: -1)() == 0:
                command.append("--no-sandbox")
            if not is_domestic_host(url) and (force_proxy or proxy_available()):
                command.append(f"--proxy-server={WEBSEARCH_PROXY}")
            command.append(url)
            popen_kwargs: dict[str, Any] = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.Popen(command, **popen_kwargs)
            deadline = time.monotonic() + effective_timeout
            stdout_chunks: list[bytes] = []
            stderr_chunks: list[bytes] = []
            try:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        _kill_process_tree(proc)
                        raise TimeoutError("浏览器渲染已取消")
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        _kill_process_tree(proc)
                        raise TimeoutError(f"无头浏览器渲染超时（>{effective_timeout:.1f}s）")
                    try:
                        out, err = proc.communicate(timeout=min(0.25, rem))
                        stdout_chunks.append(out or b"")
                        stderr_chunks.append(err or b"")
                        break
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                if proc.poll() is None:
                    _kill_process_tree(proc)
                    try:
                        proc.wait(timeout=2)
                    except Exception:
                        pass
            raw = b"".join(stdout_chunks)
            stderr = b"".join(stderr_chunks).decode("utf-8", errors="replace")
    text = decode_body(raw) if isinstance(raw, bytes) else (raw or "")
    if not text:
        raise RuntimeError(f"浏览器无输出：{stderr[:200]}")
    return text


# ---------------------------------------------------------------- L0 协议直读辅助


def _try_github_repo_readme(url: str, timeout: float, use_proxy: bool, force_proxy: bool) -> tuple[str, str, str] | None:
    """对 https://github.com/<owner>/<repo> 根目录尝试直接拉取 README.md（零噪声、极速）。"""
    m = re.match(r"^https?://github\.com/([^/]+)/([^/?#]+)/?$", (url or "").strip(), re.I)
    if not m:
        return None
    owner, repo = m.groups()
    if owner.lower() in ("topics", "explore", "marketplace", "search", "settings", "orgs", "features"):
        return None
    for branch in ("main", "master"):
        raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/README.md"
        try:
            st, _final, _hdrs, data = http_get(
                raw_url,
                headers={"User-Agent": browser_headers()["User-Agent"]},
                timeout=min(timeout, 6.0),
                max_bytes=MAX_PAGE_BYTES,
                safe_redirect=True,
                allow_proxy=use_proxy,
                force_proxy=force_proxy,
                impersonate=False,
            )
            if st == 200 and len(data) >= 80:
                return f"{owner}/{repo} README.md", decode_body(data), "github_readme"
        except Exception:
            continue
    return None


def _rewrite_arxiv_html_url(url: str) -> str:
    m = re.match(r"^https?://arxiv\.org/abs/([0-9]+\.[0-9]+(?:v\d+)?)(?:[?#].*)?$", (url or "").strip(), re.I)
    if not m:
        return ""
    return f"https://arxiv.org/html/{m.group(1)}"


def _get_header(headers: dict[str, str], key: str) -> str:
    low = key.lower()
    for hk, hv in headers.items():
        if hk.lower() == low:
            return (hv or "").strip()
    return ""


# ---------------------------------------------------------------- 主入口：fetch_page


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
    force_proxy: bool = False,
    cancel_event: threading.Event | None = None,
) -> dict:
    if cancel_event is not None and cancel_event.is_set():
        raise TimeoutError("web_read 已取消")
    if deadline is not None and time.time() > deadline:
        raise TimeoutError("web_read 总时间超限")

    fetch_url = rewrite_github_raw_url(url)
    is_github_raw = fetch_url != url
    assert_public_url(fetch_url)
    page_cache_key = f"{canonical_url(url)}|main={int(main_only)}"

    cached = None if (refresh or cache is None) else cache.get_page(page_cache_key, PAGE_CACHE_TTL)
    stale_cached = None
    if cached is None and cache is not None:
        stale_cached = cache.get_page(page_cache_key, PAGE_CACHE_TTL, allow_stale=True)
    if cached and render == "browser" and not (cached.get("extractor") or "").startswith("browser/"):
        cached = None

    def _do_fetch() -> dict:
        if cached:
            return {
                "title": cached["title"],
                "content": cached["content"],
                "extractor": cached["extractor"],
                "status": cached["status"],
                "content_type": cached["content_type"],
                "final_url": cached.get("final_url") or fetch_url,
                "meta": cached.get("meta") or {},
            }

        domestic = is_domestic_host(fetch_url)
        use_proxy = (not domestic) and (force_proxy or (proxy_available() and choose_proxy_route(fetch_url, force_proxy=False)))
        http_timeout = REQUEST_TIMEOUT
        if deadline is not None:
            http_timeout = max(2.0, min(REQUEST_TIMEOUT, deadline - time.time()))

        # L0a: GitHub Repo 主页优先直读 README.md
        if (not is_github_raw) and render != "browser":
            readme_hit = _try_github_repo_readme(fetch_url, http_timeout, use_proxy, force_proxy and not domestic)
            if readme_hit is not None:
                r_title, r_content, r_ext = readme_hit
                if cache is not None and len(r_content.strip()) >= 100:
                    cache.set_page(page_cache_key, 200, "text/markdown", r_title, r_content, r_ext, final_url=fetch_url)
                return {
                    "title": r_title,
                    "content": r_content,
                    "extractor": r_ext,
                    "status": 200,
                    "content_type": "text/markdown",
                    "final_url": fetch_url,
                    "meta": {},
                }

        # L0b: arXiv abs -> 优先尝试官方 HTML 全文版
        target_fetch_url = fetch_url
        arxiv_html_url = _rewrite_arxiv_html_url(fetch_url) if (not is_github_raw and render != "browser") else ""

        req_headers = browser_headers(accept_markdown=(not is_github_raw))
        if stale_cached and not is_github_raw:
            if stale_cached.get("etag"):
                req_headers["If-None-Match"] = stale_cached["etag"]
            if stale_cached.get("last_modified"):
                req_headers["If-Modified-Since"] = stale_cached["last_modified"]

        def _fetch_once(target: str, px: bool, fp: bool, hdrs: dict[str, str], t_budget: float) -> tuple[int, str, dict[str, str], bytes]:
            return http_get(
                target,
                headers=hdrs,
                timeout=t_budget,
                max_bytes=MAX_PAGE_BYTES,
                safe_redirect=True,
                allow_proxy=px,
                force_proxy=fp,
                impersonate=(not is_github_raw),
                cancel_event=cancel_event,
            )

        actual_used_proxy = use_proxy
        try:
            if arxiv_html_url:
                try:
                    st_a, fn_a, hd_a, rw_a = _fetch_once(arxiv_html_url, use_proxy, force_proxy and not domestic, req_headers, min(http_timeout, 10.0))
                    if st_a == 200 and len(rw_a) > 2000:
                        status, final_url, headers, raw = st_a, fn_a, hd_a, rw_a
                        target_fetch_url = arxiv_html_url
                    else:
                        status, final_url, headers, raw = _fetch_once(target_fetch_url, use_proxy, force_proxy and not domestic, req_headers, http_timeout)
                except Exception:
                    status, final_url, headers, raw = _fetch_once(target_fetch_url, use_proxy, force_proxy and not domestic, req_headers, http_timeout)
            else:
                status, final_url, headers, raw = _fetch_once(target_fetch_url, use_proxy, force_proxy and not domestic, req_headers, http_timeout)
            record_host_route(target_fetch_url, actual_used_proxy)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            # 自适应双轨反切：海外站点直连失败且代理可达时自动补走代理；或代理失败时自动回退直连
            can_retry = (
                ADAPTIVE_PROXY_RETRY
                and (not domestic)
                and (not force_proxy)
                and (cancel_event is None or not cancel_event.is_set())
                and (deadline is None or (deadline - time.time()) > 4.0)
            )
            retried_ok = False
            if can_retry:
                alt_proxy = not use_proxy
                if (not alt_proxy) or (proxy_available() and proxy_tcp_reachable()):
                    rem_t = REQUEST_TIMEOUT if deadline is None else max(3.0, min(REQUEST_TIMEOUT, deadline - time.time()))
                    try:
                        log(f"adaptive proxy fallback ({'direct->proxy' if alt_proxy else 'proxy->direct'}) for {url}")
                        status, final_url, headers, raw = _fetch_once(
                            target_fetch_url, alt_proxy, alt_proxy, req_headers, rem_t
                        )
                        actual_used_proxy = alt_proxy
                        record_host_route(target_fetch_url, alt_proxy)
                        retried_ok = True
                    except Exception:
                        retried_ok = False
            if not retried_ok:
                if force_proxy and not domestic:
                    raise RuntimeError(
                        f"{type(exc).__name__}: {exc}（已强制走代理 {WEBSEARCH_PROXY}，请确认该代理正在运行）"
                    ) from exc
                if (not domestic) and (not use_proxy) and WEBSEARCH_PROXY:
                    px_up = proxy_available() and proxy_tcp_reachable()
                    hint = (
                        f"本地代理 {WEBSEARCH_PROXY} "
                        + (f"在线（mode={WEBSEARCH_PROXY_MODE}），可加 use_proxy=true 重试" if px_up else "未开启，可开启代理后重试，或本次调用加 use_proxy=true")
                    )
                    raise RuntimeError(f"{type(exc).__name__}: {exc}（海外站点直连失败；{hint}）") from exc
                raise

        # 304 Not Modified：直接复用缓存正文并续期
        if status == 304 and stale_cached is not None:
            new_etag = _get_header(headers, "etag")
            new_lm = _get_header(headers, "last-modified")
            if cache is not None:
                cache.touch_page(page_cache_key, etag=new_etag, last_modified=new_lm)
            return {
                "title": stale_cached["title"],
                "content": stale_cached["content"],
                "extractor": f"{stale_cached['extractor']}(304)",
                "status": 200,
                "content_type": stale_cached["content_type"],
                "final_url": stale_cached.get("final_url") or final_url,
                "meta": stale_cached.get("meta") or {},
            }

        content_type = _get_header(headers, "content-type").lower()
        etag = _get_header(headers, "etag")
        last_modified = _get_header(headers, "last-modified")
        url_ext = Path(urllib.parse.urlsplit(final_url or fetch_url).path).suffix.lower()

        title = ""
        content = ""
        extractor = "none"
        meta: dict[str, Any] = {}

        is_pdf = "pdf" in content_type or raw.startswith(b"%PDF-") or url_ext == ".pdf"
        is_docx = (
            "wordprocessingml" in content_type
            or url_ext == ".docx"
        ) and raw.startswith(b"PK")
        is_xlsx = (
            "spreadsheetml" in content_type
            or url_ext == ".xlsx"
        ) and raw.startswith(b"PK")
        is_pptx = (
            "presentationml" in content_type
            or url_ext == ".pptx"
        ) and raw.startswith(b"PK")
        is_native_md = (
            (not is_pdf)
            and (not is_github_raw)
            and ("text/markdown" in content_type or "text/x-markdown" in content_type)
        )
        is_html = (
            (not is_pdf)
            and (not is_docx)
            and (not is_xlsx)
            and (not is_pptx)
            and (not is_native_md)
            and ("html" in content_type or b"<html" in raw[:2000].lower() or b"<!doctype html" in raw[:2000].lower())
        )

        if is_pdf:
            title, content, extractor = extract_pdf(raw)
        elif is_docx:
            title, content, extractor = extract_office_or_markitdown(raw, ".docx")
        elif is_xlsx:
            title, content, extractor = extract_office_or_markitdown(raw, ".xlsx")
        elif is_pptx:
            title, content, extractor = extract_office_or_markitdown(raw, ".pptx")
        elif is_native_md:
            content = decode_body(raw, content_type)
            hm = re.search(r"^#\s+(.+)$", content, re.M)
            title = hm.group(1).strip() if hm else Path(urllib.parse.urlsplit(final_url).path).name
            extractor = "native_markdown"
        elif is_html:
            decoded_html = decode_body(raw, content_type)
            meta = extract_page_metadata(decoded_html, final_url or fetch_url)
            title, content, extractor = extract_html(decoded_html, final_url, main_only=main_only, content_type=content_type)
        else:
            content = decode_body(raw, content_type)
            if is_github_raw:
                extractor = "github_raw"
                title = Path(urllib.parse.urlsplit(fetch_url).path).name
            else:
                extractor = "raw"

        is_soft_404 = status >= 400 or "404" in (title or "") or "not found" in (title or "").lower()
        page_is_ok = (not is_soft_404) and not looks_blocked(content)
        rem_for_browser = 15.0 if deadline is None else (deadline - time.time() - 1.5)
        raw_text_len = len(text_of(decode_body(raw, content_type))) if is_html else 0
        if (
            is_html
            and (not is_github_raw)
            and render in ("auto", "browser")
            and (not is_soft_404)
            and rem_for_browser >= 3.5
            and (cancel_event is None or not cancel_event.is_set())
            and (render == "browser" or raw_text_len < 400)
        ):
            try:
                dom = browser_dom(
                    final_url or fetch_url,
                    force_proxy=force_proxy or actual_used_proxy,
                    timeout=rem_for_browser,
                    cancel_event=cancel_event,
                )
                browser_title, browser_content, browser_extractor = extract_html(
                    dom, final_url or fetch_url, main_only=main_only
                )
                if looks_blocked(browser_content):
                    log(f"browser result looks blocked (WAF/验证页)，保留 HTTP 抓取结果：{url}")
                elif len(browser_content) > len(content):
                    title = browser_title or title
                    content = browser_content
                    extractor = "browser/" + browser_extractor
                    meta = extract_page_metadata(dom, final_url or fetch_url)
                    page_is_ok = True
            except Exception as exc:
                log(f"browser fallback failed for {url}: {exc}")

        # 若已超过外层 deadline 或已取消，绝不污染缓存
        not_expired = (deadline is None or time.time() <= deadline + 0.5) and (
            cancel_event is None or not cancel_event.is_set()
        )
        if cache is not None and page_is_ok and not_expired and len(content.strip()) >= 100:
            cache.set_page(
                page_cache_key,
                status,
                content_type,
                title,
                content,
                extractor,
                etag=etag,
                last_modified=last_modified,
                final_url=final_url,
                meta=meta,
            )
        return {
            "title": title,
            "content": content,
            "extractor": extractor,
            "status": status,
            "content_type": content_type,
            "final_url": final_url,
            "meta": meta,
        }

    # Singleflight 并发合并（仅当非刷新且非强刷浏览器时合并相同 URL）
    if not refresh and render != "browser":
        fetched, _shared = _PAGE_SINGLEFLIGHT.do(page_cache_key, _do_fetch)
    else:
        fetched = _do_fetch()

    content = fetched["content"]
    # 只有正文超过 max_chars 时才按问题抽段；页面本来读得完时绝不丢掉短编号硬指标
    if question and len(content) > max_chars:
        content = select_passages(content, question)
    toc = extract_markdown_toc(content)
    chunk = content[start : start + max_chars]
    truncated = len(content) > start + max_chars
    meta = fetched.get("meta") or {}
    return {
        "url": url,
        "final_url": fetched["final_url"],
        "status": fetched["status"],
        "content_type": fetched["content_type"],
        "title": fetched["title"],
        "extractor": fetched["extractor"],
        "author": meta.get("author") or "",
        "published": meta.get("published") or "",
        "attachments": meta.get("attachments") or [],
        "chars": len(content),
        "truncated": truncated,
        "next_start": start + len(chunk) if truncated else None,
        "toc": toc,
        "content": chunk,
    }
