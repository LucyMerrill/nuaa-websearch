#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""查询分词、相关性过滤、RRF 融合、去重与结果元数据补全。"""

from __future__ import annotations

import re

from config import canonical_url, extract_date, extract_host, normalize_title

LOW_QUALITY_HOSTS = (
    "wenku.baidu.com",
    "wenku.so.com",
    "wenku.csdn.net",
    "book118.com",
    "max.book118.com",
    "doc88.com",
    "docin.com",
    "mbalib.com",
)
HIGH_QUALITY_HOSTS = (
    "docs.python.org",
    "developer.mozilla.org",
    "cppreference.com",
    "en.cppreference.com",
    "github.com",
    "arxiv.org",
    "stackoverflow.com",
    "st.com",
    "espressif.com",
    "pytorch.org",
    "numpy.org",
    "scipy.org",
    "learn.microsoft.com",
    "readthedocs.io",
    "ros.org",
    "freertos.org",
    "kernel.org",
    "qt.io",
    "arm.com",
    "ti.com",
    "nvidia.com",
)


def domain_quality_weight(host: str) -> float:
    h = (host or "").lower().strip()
    if not h:
        return 1.0
    if any(h == bad or h.endswith("." + bad) for bad in LOW_QUALITY_HOSTS):
        return 0.4
    if (
        h.endswith(".edu.cn")
        or h.endswith(".gov.cn")
        or h.endswith(".edu")
        or h.endswith(".gov")
        or h.startswith("docs.")
        or any(h == good or h.endswith("." + good) for good in HIGH_QUALITY_HOSTS)
    ):
        return 1.25
    return 1.0

STOPWORDS_ZH_CHARS = set("的了是在和与或有也都不这那为以到对把被从让给很更最就都而及着吗呢吧啊呀哦么什怎哪几谁")
STOPWORDS_ZH_BIGRAMS = {
    "什么", "怎么", "如何", "哪些", "为什么", "可以", "是否", "不是",
    "没有", "一个", "这个", "那个", "进行", "使用", "问题", "方法",
}
STOPWORDS_EN = {
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
    "what", "how", "why", "when", "where", "which", "who", "can", "will", "not",
    "you", "your", "into", "about", "using", "use", "have", "has",
}


def normalize_text(value: str) -> str:
    return re.sub(r"[\s\W_]+", "", value.lower())


def tokenize_query(query: str) -> set[str]:
    lowered = query.lower()
    latin = [t for t in re.findall(r"[a-z0-9_+.#-]{2,}", lowered) if t not in STOPWORDS_EN]
    cjk = re.findall(r"[\u4e00-\u9fff]", lowered)
    bigrams = [cjk[i] + cjk[i + 1] for i in range(len(cjk) - 1)]
    return set(latin + cjk + bigrams)


def weighted_query_terms(query: str) -> dict[str, float]:
    lowered = query.lower()
    terms: dict[str, float] = {}
    for token in re.findall(r"[a-z0-9_+.#-]{2,}", lowered):
        if token not in STOPWORDS_EN:
            terms[token] = max(terms.get(token, 0.0), 2.5)
    for run in re.findall(r"[\u4e00-\u9fff]+", lowered):
        for i in range(len(run) - 1):
            bg = run[i : i + 2]
            if bg in STOPWORDS_ZH_BIGRAMS:
                continue
            if bg[0] in STOPWORDS_ZH_CHARS and bg[1] in STOPWORDS_ZH_CHARS:
                continue
            terms[bg] = max(terms.get(bg, 0.0), 2.5)
        for ch in run:
            if ch not in STOPWORDS_ZH_CHARS:
                terms.setdefault(ch, 0.5)
    return terms


def is_relevant(query: str, text: str) -> bool:
    """百度/搜狗/夸克被降级时会返回只含部分关键词的垃圾结果；宁可丢掉。"""
    query_norm = normalize_text(query)
    text_norm = normalize_text(text)
    if not query_norm:
        return True
    if query_norm in text_norm:
        return True
    segments = [segment for segment in re.split(r"[\s,，。;；、/|]+", query) if len(segment) >= 3]
    if segments:
        return all(normalize_text(segment) in text_norm for segment in segments)
    tokens = tokenize_query(query)
    if not tokens:
        return True
    matched = sum(1 for token in tokens if token in text_norm)
    return matched / len(tokens) >= 0.4


def _enrich_result_metadata(item: dict) -> dict:
    item["host"] = extract_host(item.get("url") or "")
    published = (item.get("published") or "").strip()
    if published:
        iso = extract_date(published)
        item["published"] = iso or published[:10]
        item["date_confidence"] = "upstream"
    else:
        guessed = extract_date(f"{item.get('snippet') or ''} {item.get('title') or ''}")
        item["published"] = guessed
        item["date_confidence"] = "extracted" if guessed else ""
    return item


def _merge_duplicate_item(current: dict, incoming: dict, index: int) -> None:
    current["engines"].append(incoming.get("engine", ""))
    current["ranks"][incoming.get("engine", "")] = index
    cur_url = current.get("url") or ""
    inc_url = incoming.get("url") or ""
    if "baidu.com/link?" in cur_url.lower() and inc_url and "baidu.com/link?" not in inc_url.lower():
        current["url"] = inc_url
    if len(incoming.get("snippet") or "") > len(current.get("snippet") or ""):
        current["snippet"] = incoming.get("snippet")
    if len(incoming.get("title") or "") > len(current.get("title") or ""):
        current["title"] = incoming.get("title")
    if incoming.get("published") and not current.get("published"):
        current["published"] = incoming.get("published")


def rrf_fuse(result_groups: list[list[dict]], limit: int) -> list[dict]:
    scores: dict[str, float] = {}
    merged: dict[str, dict] = {}
    title_to_key: dict[str, str] = {}
    for group in result_groups:
        for index, item in enumerate(group, 1):
            url_key = canonical_url(item.get("url", ""))
            if not url_key:
                continue
            t_key = normalize_title(item.get("title") or "")
            if url_key in merged:
                target_key = url_key
            elif len(t_key) >= 8 and t_key in title_to_key:
                target_key = title_to_key[t_key]
            else:
                target_key = url_key
                if len(t_key) >= 8:
                    title_to_key[t_key] = target_key
            scores[target_key] = scores.get(target_key, 0.0) + 1.0 / (60.0 + index)
            if target_key not in merged:
                copy_item = dict(item)
                copy_item["engines"] = [item.get("engine", "")]
                copy_item["ranks"] = {item.get("engine", ""): index}
                copy_item["_fuse_key"] = target_key
                merged[target_key] = copy_item
            else:
                _merge_duplicate_item(merged[target_key], item, index)
    weighted_scores: dict[str, float] = {}
    for fuse_key, item in merged.items():
        host = extract_host(item.get("url") or "")
        weighted_scores[fuse_key] = scores[fuse_key] * domain_quality_weight(host)
    ordered = sorted(merged.values(), key=lambda item: weighted_scores[item["_fuse_key"]], reverse=True)
    for item in ordered:
        fuse_key = item.pop("_fuse_key")
        item["score"] = round(weighted_scores[fuse_key], 6)
        item["engine"] = "+".join(sorted(set(item.get("engines") or [])))
        _enrich_result_metadata(item)
    return ordered[:limit]


def dedupe_keep_order(result_groups: list[list[dict]], limit: int) -> list[dict]:
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    output: list[dict] = []
    for group in result_groups:
        for item in group:
            key = canonical_url(item.get("url", ""))
            if not key or key in seen_urls:
                continue
            t_key = normalize_title(item.get("title") or "")
            if len(t_key) >= 8 and t_key in seen_titles:
                continue
            seen_urls.add(key)
            if len(t_key) >= 8:
                seen_titles.add(t_key)
            copy_item = dict(item)
            _enrich_result_metadata(copy_item)
            output.append(copy_item)
            if len(output) >= limit:
                return output
    return output
