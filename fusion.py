#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""查询分词、相关性过滤、混合重排（RRF+BM25+域名质量+时效）、近重复去重与域名多样性控制。"""

from __future__ import annotations

import datetime
import math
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
    "renrendoc.com",
    "taodocs.com",
)
SPAM_AGGREGATOR_HOSTS = (
    "ai.so.com",
    "so.com",
)
HIGH_QUALITY_HOSTS = (
    "docs.python.org",
    "developer.mozilla.org",
    "cppreference.com",
    "en.cppreference.com",
    "github.com",
    "arxiv.org",
    "openalex.org",
    "doi.org",
    "ieee.org",
    "ieeexplore.ieee.org",
    "dl.acm.org",
    "springer.com",
    "sciencedirect.com",
    "nature.com",
    "stackoverflow.com",
    "stackexchange.com",
    "wikipedia.org",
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
    "cloudflare.com",
    "modelcontextprotocol.io",
)


def domain_quality_weight(host: str) -> float:
    h = (host or "").lower().strip()
    if not h:
        return 1.0
    if any(h == spam or h.endswith("." + spam) for spam in SPAM_AGGREGATOR_HOSTS):
        return 0.25
    if any(h == bad or h.endswith("." + bad) for bad in LOW_QUALITY_HOSTS):
        return 0.4
    if (
        h.endswith(".edu.cn")
        or h.endswith(".gov.cn")
        or h.endswith(".edu")
        or h.endswith(".gov")
        or h.startswith("docs.")
        or h.startswith("developer.")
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
    return re.sub(r"[\s\W_]+", "", (value or "").lower())


def tokenize_query(query: str) -> set[str]:
    lowered = (query or "").lower()
    latin = [t for t in re.findall(r"[a-z0-9_+.#-]{2,}", lowered) if t not in STOPWORDS_EN]
    cjk = re.findall(r"[\u4e00-\u9fff]", lowered)
    bigrams = [cjk[i] + cjk[i + 1] for i in range(len(cjk) - 1)]
    return set(latin + cjk + bigrams)


def weighted_query_terms(query: str) -> dict[str, float]:
    lowered = (query or "").lower()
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


def _shingles(text: str, k: int = 3) -> set[str]:
    norm = normalize_text(text)[:220]
    if len(norm) < k:
        return {norm} if norm else set()
    return {norm[i : i + k] for i in range(len(norm) - k + 1)}


def near_duplicate_similarity(item_a: dict, item_b: dict) -> float:
    """用 3-gram Jaccard 检测跨站搬运内容（标题微调、摘要几乎一致）。"""
    text_a = f"{item_a.get('title') or ''} {(item_a.get('snippet') or '')[:160]}"
    text_b = f"{item_b.get('title') or ''} {(item_b.get('snippet') or '')[:160]}"
    sa = _shingles(text_a)
    sb = _shingles(text_b)
    if len(sa) < 6 or len(sb) < 6:
        return 0.0
    inter = len(sa & sb)
    union = len(sa | sb)
    return inter / union if union else 0.0


def _bm25_query_boost(item: dict, query: str) -> float:
    """轻量 BM25/覆盖率加权：标题与摘要覆盖查询词越多，得分越高（范围 0.85 ~ 1.35）。"""
    if not query:
        return 1.0
    terms = weighted_query_terms(query)
    if not terms:
        return 1.0
    title = (item.get("title") or "").lower()
    snippet = (item.get("snippet") or "").lower()
    total_w = sum(terms.values()) or 1.0
    matched_w = 0.0
    title_hits = 0.0
    for term, w in terms.items():
        in_title = term in title
        in_snip = term in snippet
        if in_title or in_snip:
            matched_w += w
            if in_title:
                title_hits += w
    coverage = matched_w / total_w
    title_ratio = title_hits / total_w
    # 0.85 基础 + 最高 0.30 覆盖度 + 最高 0.20 标题精准命中
    return 0.85 + 0.30 * coverage + 0.20 * title_ratio


def _recency_boost(published: str, freshness: str, query: str) -> float:
    """在指定时效或查询含近期年份时，给近期发布的条目温和加权（1.0 ~ 1.18）。"""
    if not published:
        return 1.0
    want_fresh = (freshness and freshness != "all") or bool(re.search(r"\b202[4-9]\b", query or ""))
    if not want_fresh:
        return 1.0
    try:
        pub_date = datetime.date.fromisoformat(published[:10])
    except ValueError:
        return 1.0
    age_days = max(0, (datetime.date.today() - pub_date).days)
    # 30 天内 ~1.18，180 天内 ~1.10，一年以上逐渐衰减回 1.0
    return 1.0 + 0.18 * math.exp(-age_days / 240.0)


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
    cur_w = domain_quality_weight(extract_host(cur_url))
    inc_w = domain_quality_weight(extract_host(inc_url))
    if ("baidu.com/link?" in cur_url.lower() and inc_url and "baidu.com/link?" not in inc_url.lower()) or (
        inc_w > cur_w + 0.05 and inc_url
    ):
        current["url"] = inc_url
    if len(incoming.get("snippet") or "") > len(current.get("snippet") or ""):
        current["snippet"] = incoming.get("snippet")
    if len(incoming.get("title") or "") > len(current.get("title") or ""):
        current["title"] = incoming.get("title")
    if incoming.get("published") and not current.get("published"):
        current["published"] = incoming.get("published")


def _apply_domain_diversity(ordered: list[dict], limit: int, max_per_host: int) -> list[dict]:
    """限制同一域名在结果前排的占比，避免单站霸屏；不足 limit 时从溢出池按原顺序补齐。"""
    if max_per_host <= 0:
        return ordered[:limit]
    primary: list[dict] = []
    overflow: list[dict] = []
    host_counts: dict[str, int] = {}
    for item in ordered:
        host = item.get("host") or extract_host(item.get("url") or "")
        cnt = host_counts.get(host, 0)
        if not host or cnt < max_per_host:
            primary.append(item)
            if host:
                host_counts[host] = cnt + 1
        else:
            overflow.append(item)
        if len(primary) >= limit:
            return primary[:limit]
    return (primary + overflow)[:limit]


def rrf_fuse(
    result_groups: list[list[dict]],
    limit: int,
    query: str = "",
    freshness: str = "all",
    max_per_host: int = 0,
) -> list[dict]:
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
                # 跨站搬运近重复检测（只与已有条目对比，单查询通常 <= 40 条，耗时 < 1ms）
                target_key = ""
                for existing_key, existing_item in merged.items():
                    if near_duplicate_similarity(existing_item, item) >= 0.72:
                        target_key = existing_key
                        break
                if not target_key:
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
        _enrich_result_metadata(item)
        host = item.get("host") or ""
        score = scores[fuse_key] * domain_quality_weight(host)
        score *= _bm25_query_boost(item, query)
        score *= _recency_boost(item.get("published") or "", freshness, query)
        weighted_scores[fuse_key] = score

    ordered = sorted(merged.values(), key=lambda item: weighted_scores[item["_fuse_key"]], reverse=True)
    for item in ordered:
        fuse_key = item.pop("_fuse_key")
        item["score"] = round(weighted_scores[fuse_key], 6)
        item["engine"] = "+".join(sorted(set(e for e in (item.get("engines") or []) if e)))
    return _apply_domain_diversity(ordered, limit, max_per_host)


def dedupe_keep_order(result_groups: list[list[dict]], limit: int, max_per_host: int = 0) -> list[dict]:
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
            if any(near_duplicate_similarity(prev, item) >= 0.72 for prev in output):
                continue
            seen_urls.add(key)
            if len(t_key) >= 8:
                seen_titles.add(t_key)
            copy_item = dict(item)
            _enrich_result_metadata(copy_item)
            output.append(copy_item)
    return _apply_domain_diversity(output, limit, max_per_host)
