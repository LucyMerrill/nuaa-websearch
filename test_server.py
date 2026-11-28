#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""nuaa-websearch v3.5.0 离线单元测试套件（不依赖真实公网/SearXNG/本机路径）。"""

from __future__ import annotations

import gzip
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

# 隔离测试缓存，不污染生产 cache.db
_TMP_DIR = tempfile.TemporaryDirectory(prefix="nuaa-websearch-test-")
os.environ["WEBSEARCH_CACHE"] = str(Path(_TMP_DIR.name) / "test_cache.db")
os.environ["SEARXNG_IDLE_STOP_SECONDS"] = "0"

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import config  # noqa: E402
import engines  # noqa: E402
import reader  # noqa: E402
import server  # noqa: E402


def tearDownModule() -> None:
    try:
        server.CACHE.conn.close()
    except Exception:
        pass
    try:
        _TMP_DIR.cleanup()
    except Exception:
        pass


class NuaaWebSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.orig_cache = server.CACHE
        self.tmp = tempfile.TemporaryDirectory(prefix="nuaa-case-")
        self.db_path = Path(self.tmp.name) / "case.db"
        server.CACHE = server.Cache(self.db_path)
        config._PROXY_CACHE["ts"] = 0.0
        config._PROXY_CACHE["url"] = ""
        engines._SEARXNG_HINT_CACHE["ts"] = None
        for name in server.STATES:
            st = server.STATES[name]
            with st.lock:
                st.cooldown_until = 0.0
                st.failures = 0
                st.captchas = 0
                st.requests = 0
                st.consecutive_empty = 0
                st.last_ok = 0.0
                st.last_error = ""
                st.bucket.tokens = st.bucket.capacity
                st.bucket.last_request = None

    def tearDown(self) -> None:
        try:
            server.CACHE.conn.close()
        except Exception:
            pass
        server.CACHE = self.orig_cache
        self.tmp.cleanup()

    def test_01_html_parser_fixtures(self) -> None:
        baidu_html = (
            '<div class="result c-container" mu="https://docs.example.com/filter">'
            '<h3><a href="https://www.baidu.com/link?url=abc">数字滤波器设计指南</a></h3>'
            '<script>{"summary":"数字滤波器包括FIR和IIR两种常见结构，用于信号频域整形。"}</script>'
            "</div>"
        ).encode("utf-8")
        quark_html = (
            '<a class="qk-link-wrapper" href="https://example.org/dsp-filter">数字滤波器基础教程</a>'
            '<div class="qk-paragraph">详细讲解数字滤波器原理与系数设计方法。</div>'
        ).encode("utf-8")
        sogou_html = (
            '<h3><a href="https://example.net/sogou-filter">数字滤波器入门与实现</a></h3>'
            '<p class="summary">数字滤波器是离散时间信号处理中的核心组件。</p>'
        ).encode("utf-8")

        cases = [
            ("baidu_pc", "https://www.baidu.com/s?wd=test", server.baidu_search, baidu_html),
            ("quark", "https://quark.sm.cn/s?q=test", server.quark_search, quark_html),
            ("sogou", "https://www.sogou.com/web?query=test", server.sogou_search, sogou_html),
        ]
        for fname, url, fn, raw in cases:
            with mock.patch.object(engines, "warmup"), \
                 mock.patch.object(engines, "resolve_baidu_url", side_effect=lambda u, **kw: u), \
                 mock.patch.object(engines, "http_get", return_value=(200, url, {}, raw)):
                results = fn("数字滤波器", 5)
            self.assertGreater(len(results), 0, f"{fname} 应至少解析出 1 条结果")
            self.assertTrue(all(r.get("title") and r.get("url") and r.get("snippet") for r in results))

    def test_02_extract_html_preserves_title_and_trafilatura(self) -> None:
        article_body = (
            "<p>Digital signal processing relies on FIR and IIR filters to shape frequency response. "
            "Finite impulse response filters are inherently stable and easily achieve linear phase.</p>\n"
            "<p>Infinite impulse response filters achieve sharper roll-off with lower filter order, "
            "typically designed via bilinear transform from Butterworth or Chebyshev prototypes.</p>\n"
            "<p>When implementing on STM32 or DSP hardware, fixed-point quantization and overflow "
            "must be carefully verified across all cascaded second-order sections.</p>"
        )
        html = f"""
        <html>
          <head><title>数字滤波器设计与实现指南 - 测试站点</title></head>
          <body>
            <nav><a href="/home">首页</a> | <a href="/about">关于</a></nav>
            <main>
              <article>
                <h1>数字滤波器设计与实现</h1>
                {article_body}
              </article>
            </main>
            <footer>版权声明：未经允许禁止转载</footer>
          </body>
        </html>
        """
        has_trafilatura = importlib.util.find_spec("trafilatura") is not None
        title, content, extractor = server.extract_html(html, "https://example.com/dsp", main_only=True)
        self.assertIn("数字滤波器设计与实现指南", title)
        self.assertEqual(extractor, "trafilatura" if has_trafilatura else "builtin")
        self.assertIn("FIR and IIR filters", content)
        self.assertNotIn("未经允许禁止转载", content)

        # builtin 回退也必须保留 <head> 里的 <title>
        with mock.patch.dict(sys.modules, {"trafilatura": None}):
            b_title, b_content, b_ext = server.extract_html(html, "https://example.com/dsp", main_only=True)
        self.assertEqual(b_ext, "builtin")
        self.assertIn("数字滤波器设计与实现指南", b_title)
        self.assertIn("FIR and IIR filters", b_content)

    def test_03_extract_pdf_pymupdf(self) -> None:
        with mock.patch.dict(sys.modules, {"fitz": None, "pypdf": None}):
            with self.assertRaises(RuntimeError) as exc_ctx:
                server.extract_pdf(b"%PDF-1.4")
        self.assertIn("pymupdf", str(exc_ctx.exception))

        if importlib.util.find_spec("fitz") is None:
            return
        import fitz  # type: ignore

        doc = fitz.open()
        doc.set_metadata({"title": "Digital Filter Handbook"})
        page = doc.new_page()
        page.insert_text((50, 72), "Digital Signal Processing\nFIR and IIR Filter Design\nSampling theorem and FFT.")
        # insert_htmlbox 支持常见系统字体渲染中文
        page.insert_htmlbox(
            fitz.Rect(50, 140, 500, 260),
            "<p>数字滤波器设计：采用双线性变换法将模拟滤波器转换为数字 IIR 滤波器。</p>",
        )
        pdf_bytes = doc.tobytes()
        doc.close()

        title, text, extractor = server.extract_pdf(pdf_bytes)
        self.assertEqual(extractor, "pymupdf")
        self.assertEqual(title, "Digital Filter Handbook")
        self.assertIn("Digital Signal Processing", text)
        self.assertIn("数字滤波器", text)

    def test_04_dedupe_title_variants_host_and_date(self) -> None:
        group1 = [
            {
                "title": "数字滤波器——分析､设计与信号处理应用",
                "url": "https://www.example.edu.cn/book/123?utm_source=test",
                "snippet": "2024年9月21日 - 电子工业出版社数字滤波器教材简介。",
                "engine": "so360",
                "published": "",
            },
            {
                "title": "Python asyncio TaskGroup 实战指南",
                "url": "https://docs.python.org/3/library/asyncio-task.html",
                "snippet": "Updated on 2025-03-14. Structured concurrency with TaskGroup.",
                "engine": "so360",
                "published": "",
            },
        ]
        group2 = [
            {
                "title": "数字滤波器――分析、设计与信号处理应用",
                "url": "https://mirror.example.org/book/123",
                "snippet": "2024年9月21日 - 电子工业出版社数字滤波器教材简介，包含MATLAB仿真与DSP实现章节。",
                "engine": "school",
                "published": "",
            }
        ]
        fused = server.rrf_fuse([group1, group2], limit=10)
        self.assertEqual(len(fused), 2)
        book = fused[0]
        self.assertIn("so360", book["engine"])
        self.assertIn("school", book["engine"])
        self.assertEqual(book["host"], "example.edu.cn")
        self.assertEqual(book["published"], "2024-09-21")
        self.assertEqual(book["date_confidence"], "extracted")

        kept = server.dedupe_keep_order([group1, group2], limit=10)
        self.assertEqual(len(kept), 2)
        self.assertEqual(kept[1]["host"], "docs.python.org")
        self.assertEqual(kept[1]["published"], "2025-03-14")

    def test_05_select_passages_prefers_technical_over_boilerplate(self) -> None:
        content = "\n\n".join(
            [
                "本文为博主原创文章，遵循 CC 4.0 BY-SA 版权声明，转载请附上原文出处链接和本声明。点赞收藏关注公众号获取更多数字滤波器是什么怎么实现的资料，扫码登录后展开全文查看。",
                "数字滤波器（Digital Filter）是对离散时间信号进行频域整形的线性时不变系统，主要分为有限脉冲响应（FIR）和无限脉冲响应（IIR）两类结构。",
                "相关推荐阅读详情：[数字滤波器入门](https://a.test) [MATLAB教程](https://b.test) [Verilog代码](https://c.test) [点击查看更多](https://d.test) 点赞收藏分享。",
            ]
        )
        out = server.select_passages(content, "数字滤波器是什么？怎么进行结构分类的", max_passages=1)
        self.assertIn("线性时不变系统", out)
        self.assertNotIn("版权声明", out)

    def test_06_ssrf_blocks_private_and_non_http(self) -> None:
        for bad in (
            "http://localhost:8888/config",
            "http://127.0.0.1:8080/admin",
            "http://192.168.1.1/",
            "http://169.254.169.254/latest/meta-data/",
            "file:///C:/Windows/System32/drivers/etc/hosts",
        ):
            with self.assertRaises(ValueError, msg=f"应拦截 {bad}"):
                server.assert_public_url(bad)

        with mock.patch.object(config.socket, "getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 0))]):
            server.assert_public_url("https://example.com/article")

    def test_07_web_search_survives_slow_engine_timeout(self) -> None:
        def fake_so360(query, count, page=1, freshness="all", site="", lang="", timeout=10.0):
            return [
                {
                    "title": "快速引擎返回结果一条",
                    "url": "https://example.com/fast",
                    "snippet": "2025-01-10 快速引擎摘要内容完整。",
                    "engine": "so360",
                    "rank": 1,
                    "published": "",
                    "score": 0.0,
                }
            ]

        def fake_arxiv(query, count, timeout=10.0):
            time.sleep(1.5)
            return []

        with mock.patch.dict(server.ENGINE_FUNCS, {"so360": fake_so360, "arxiv": fake_arxiv}), \
             mock.patch.object(server, "CALL_DEADLINE", 0.35):
            res = server.web_search(
                {
                    "queries": [{"query": "digital filter", "count": 5, "engines": ["so360", "arxiv"]}],
                    "backend": "free",
                    "format": "json",
                }
            )
        self.assertFalse(res["isError"])
        payload = json.loads(res["content"][0]["text"])
        self.assertEqual(len(payload["queries"][0]["results"]), 1)
        self.assertEqual(payload["queries"][0]["results"][0]["url"], "https://example.com/fast")
        self.assertTrue(any("timeout" in s for s in payload["engine_status"]["arxiv"]))

    def test_08_site_propagation_and_arxiv_note(self) -> None:
        seen_queries: dict[str, list[str]] = {}

        def make_stub(name: str):
            def _fn(q, *args, **kwargs):
                seen_queries.setdefault(name, []).append(q)
                return []
            return _fn

        with mock.patch.dict(
                 server.ENGINE_FUNCS,
                 {
                     "so360": make_stub("so360"),
                     "baidu": make_stub("baidu"),
                     "sogou": make_stub("sogou"),
                     "quark": make_stub("quark"),
                     "school": make_stub("school"),
                     "arxiv": make_stub("arxiv"),
                 },
             ):
            # 1) 不重复拼 site:
            server.run_engine("so360", "STM32 site:st.com", 5, 1, "all", "st.com", "")
            # 2) 其他引擎都拿到 site:
            for eng in ("baidu", "sogou", "quark", "school"):
                server.run_engine(eng, "STM32 PWM", 5, 1, "all", "st.com", "")
            # 3) arxiv 保持原 query 且提示忽略 site
            arx_out = server.run_engine("arxiv", "neural network", 5, 1, "all", "st.com", "")

        self.assertEqual(seen_queries["so360"][0], "STM32 site:st.com")
        for eng in ("baidu", "sogou", "quark", "school"):
            self.assertEqual(seen_queries[eng][0], "STM32 PWM site:st.com")
        self.assertEqual(seen_queries["arxiv"][0], "neural network")
        self.assertIn("忽略 site", arx_out["message"])

    def test_09_cooldown_persistence_and_24h_stats(self) -> None:
        server.STATES["quark"].on_error("captcha triggered", captcha=True)
        server.STATES["so360"].on_success()
        server.CACHE.record_call("so360", "q1", 0.45, "ok", 0, 0)
        server.CACHE.record_call("quark", "q1", 0.30, "captcha", 0, 0)

        # 模拟重启：清空内存 STATES，从 SQLite 重新加载
        with server.STATES["quark"].lock:
            server.STATES["quark"].cooldown_until = 0.0
            server.STATES["quark"].captchas = 0
        server.load_persisted_states()

        ready, rem = server.STATES["quark"].ready()
        self.assertFalse(ready)
        self.assertGreater(rem, 800)
        self.assertEqual(server.STATES["quark"].captchas, 1)

        status_text = server.web_status()["content"][0]["text"]
        self.assertIn("cooling", status_text)
        self.assertIn("24h=1 (100% ok", status_text)
        self.assertIn("24h=1 (0% ok", status_text)

    def test_10_fetch_page_cache_isolation_and_no_browser_on_pdf_or_raw(self) -> None:
        long_text = "A" * 450 + " digital filter content block"
        html_bytes = f"<html><head><title>Page</title></head><body><main><p>{long_text}</p></main></body></html>".encode(
            "utf-8"
        )
        with mock.patch.object(reader, "assert_public_url"), \
             mock.patch.object(reader, "browser_dom", side_effect=AssertionError("long html should not call browser")), \
             mock.patch.object(
                 reader,
                 "http_get",
                 return_value=(200, "https://example.com/a", {"Content-Type": "text/html; charset=utf-8"}, html_bytes),
             ) as m_get:
            r_true = server.fetch_page("https://example.com/a", main_only=True)
            r_false = server.fetch_page("https://example.com/a", main_only=False)
            # 再次请求应命中各自的缓存
            server.fetch_page("https://example.com/a", main_only=True)
            server.fetch_page("https://example.com/a", main_only=False)
        self.assertEqual(m_get.call_count, 2)
        self.assertNotEqual(r_true["extractor"], r_false["extractor"])

        # 薄 HTML 在 render=auto 下应触发 browser_dom 兜底（mock 隔离，不真实拉起浏览器）
        thin_html = b"<html><head><title>SPA</title></head><body><div id='app'>Loading...</div></body></html>"
        rendered_html = (
            "<html><head><title>SPA Rendered</title></head><body><main><p>"
            + ("Rendered single-page application content for digital filter design. " * 10)
            + "</p></main></body></html>"
        )
        with mock.patch.object(reader, "assert_public_url"), \
             mock.patch.object(reader, "http_get", return_value=(200, "https://example.com/spa", {"Content-Type": "text/html"}, thin_html)), \
             mock.patch.object(reader, "browser_dom", return_value=rendered_html) as m_browser:
            r_spa = server.fetch_page("https://example.com/spa", render="auto")
            m_browser.assert_called_once()
        self.assertTrue(r_spa["extractor"].startswith("browser/"))
        self.assertIn("Rendered single-page application", r_spa["content"])

        # 软 404 不应写入缓存
        soft404 = b"<html><head><title>404 Not Found</title></head><body>missing page</body></html>"
        with mock.patch.object(reader, "assert_public_url"), \
             mock.patch.object(
                 reader,
                 "http_get",
                 return_value=(200, "https://example.com/missing", {"Content-Type": "text/html"}, soft404),
             ), \
             mock.patch.object(reader, "browser_dom") as m_browser:
            server.fetch_page("https://example.com/missing")
            m_browser.assert_not_called()
        self.assertIsNone(server.CACHE.get_page("https://example.com/missing|main=1", 86400))

        # 短纯文本和短 PDF 不应触发 browser_dom
        with mock.patch.object(reader, "assert_public_url"), \
             mock.patch.object(
                 reader,
                 "http_get",
                 return_value=(200, "https://example.com/short.txt", {"Content-Type": "text/plain"}, b"short text"),
             ), \
             mock.patch.object(reader, "browser_dom") as m_browser:
            res_txt = server.fetch_page("https://example.com/short.txt")
            m_browser.assert_not_called()
        self.assertEqual(res_txt["extractor"], "raw")

        with mock.patch.object(reader, "assert_public_url"), \
             mock.patch.object(
                 reader,
                 "http_get",
                 return_value=(200, "https://example.com/tiny.pdf", {"Content-Type": "application/pdf"}, b"%PDF-1.4"),
             ), \
             mock.patch.object(reader, "extract_pdf", return_value=("Tiny", "tiny pdf", "pymupdf")), \
             mock.patch.object(reader, "browser_dom") as m_browser:
            res_pdf = server.fetch_page("https://example.com/tiny.pdf")
            m_browser.assert_not_called()
        self.assertEqual(res_pdf["extractor"], "pymupdf")

    def test_11_compact_format_shorter_than_markdown(self) -> None:
        sample = [
            {
                "title": "STM32 HAL 定时器 PWM 输出配置教程",
                "url": "https://blog.example.com/stm32-pwm",
                "snippet": "2025-02-18 详细讲解 STM32 CubeMX 与 HAL 库定时器 PWM 占空比调节方法。",
                "engine": "so360",
                "rank": 1,
                "published": "",
                "score": 0.0,
            }
        ]
        with mock.patch.dict(server.ENGINE_FUNCS, {"so360": lambda *a, **kw: sample}), \
             mock.patch.object(engines, "searxng_ready_hint", return_value=True), \
             mock.patch.object(config, "proxy_available", return_value=False), \
             mock.patch.object(config, "load_tavily_key", return_value=""):
            md_res = server.web_search({"queries": [{"query": "STM32 PWM"}], "backend": "free", "format": "markdown"})
            cmp_res = server.web_search({"queries": [{"query": "STM32 PWM"}], "backend": "free", "format": "compact"})
        md_text = md_res["content"][0]["text"]
        cmp_text = cmp_res["content"][0]["text"]
        self.assertLess(len(cmp_text), len(md_text))
        self.assertIn("blog.example.com", cmp_text)
        self.assertIn("2025-02-18", cmp_text)
        self.assertIn("https://blog.example.com/stm32-pwm", cmp_text)

    def test_12_stdio_jsonrpc_isolated_mode(self) -> None:
        env = dict(os.environ)
        env["WEBSEARCH_CACHE"] = str(Path(self.tmp.name) / "stdio.db")
        env["SEARXNG_IDLE_STOP_SECONDS"] = "0"
        msgs = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "web_status", "arguments": {}}}),
            ]
        ) + "\n"
        proc = subprocess.run(
            [sys.executable, "-I", "-u", str(SERVER_DIR / "server.py")],
            input=msgs,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}")
        lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]["result"]["serverInfo"]["version"], server.SERVER_VERSION)
        tool_names = [t["name"] for t in lines[1]["result"]["tools"]]
        self.assertEqual(tool_names, ["web_search", "web_read", "web_status"])
        search_tool = lines[1]["result"]["tools"][0]
        self.assertIn("compact", search_tool["inputSchema"]["properties"]["format"]["enum"])
        status_out = lines[2]["result"]["content"][0]["text"]
        self.assertIn("## Engines", status_out)

    def test_13_doctor_cli_isolated_mode(self) -> None:
        env = dict(os.environ)
        env["WEBSEARCH_CACHE"] = str(Path(self.tmp.name) / "doctor.db")
        env["SEARXNG_IDLE_STOP_SECONDS"] = "0"
        env["NUAA_API_KEY"] = "sk-secret-do-not-print"
        env["TAVILY_API_KEY"] = "tvly-secret-do-not-print"
        proc = subprocess.run(
            [sys.executable, "-I", "-u", str(SERVER_DIR / "server.py"), "--doctor"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}")
        self.assertIn(f"nuaa-websearch v{server.SERVER_VERSION}", proc.stdout)
        self.assertIn("## Optional Dependencies", proc.stdout)
        self.assertIn("NUAA_API_KEY: configured", proc.stdout)
        self.assertIn("TAVILY_API_KEY: configured", proc.stdout)
        self.assertNotIn("sk-secret-do-not-print", proc.stdout)
        self.assertNotIn("tvly-secret-do-not-print", proc.stdout)

    def test_14_proxy_auto_detect_and_domestic_split(self) -> None:
        self.assertTrue(config.is_domestic_host("https://blog.csdn.net/foo"))
        self.assertTrue(config.is_domestic_host("https://a.nuaa.edu.cn/notice"))
        self.assertTrue(config.is_domestic_host("https://www.baidu.com/s"))
        self.assertFalse(config.is_domestic_host("https://docs.python.org/3/"))
        self.assertFalse(config.is_domestic_host("https://github.com/python/cpython"))

        self.assertTrue(config.is_english_query("STM32 HAL TIM PWM"))
        self.assertFalse(config.is_english_query("南航 数字滤波器 教材"))

        # 启动一个临时本地 TCP 监听端口，实测 proxy_available 在开/关/off 下的行为
        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(1)
        port = srv_sock.getsockname()[1]
        try:
            with mock.patch.object(config, "WEBSEARCH_PROXY", f"http://127.0.0.1:{port}"), \
                 mock.patch.object(config, "WEBSEARCH_PROXY_MODE", "auto"):
                self.assertTrue(config.proxy_available(force=True))
                # allow_proxy=False 时绝不走代理
                op_direct = config.direct_opener(allow_proxy=False)
                op_proxy = config.direct_opener(allow_proxy=True)
                ph_direct = [h for h in op_direct.handlers if isinstance(h, config.urllib.request.ProxyHandler)]
                ph_proxy = [h for h in op_proxy.handlers if isinstance(h, config.urllib.request.ProxyHandler)]
                self.assertEqual(ph_direct, [])
                self.assertEqual(len(ph_proxy), 1)
                self.assertIn("https", ph_proxy[0].proxies)

            with mock.patch.object(config, "WEBSEARCH_PROXY", f"http://127.0.0.1:{port}"), \
                 mock.patch.object(config, "WEBSEARCH_PROXY_MODE", "off"):
                self.assertFalse(config.proxy_available(force=True))
        finally:
            srv_sock.close()

        with mock.patch.object(config, "WEBSEARCH_PROXY", f"http://127.0.0.1:{port}"), \
             mock.patch.object(config, "WEBSEARCH_PROXY_MODE", "auto"):
            self.assertFalse(config.proxy_available(force=True))

    def test_15_ddg_parse_and_proxy_offline_fallback(self) -> None:
        ddg_html = """
        <div class="result">
          <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.python.org%2F3%2Flibrary%2Fasyncio.html&rut=1">asyncio — Asynchronous I/O</a>
          <a class="result__snippet">asyncio is a library to write concurrent code using the async/await syntax.</a>
        </div>
        <div class="result">
          <a class="result__a" href="https://duckduckgo.com/y.js?ad_provider=bing">Ad Result</a>
          <a class="result__snippet">Sponsored ad should be skipped.</a>
        </div>
        """
        parsed = engines.parse_ddg_html(ddg_html, count=5)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["url"], "https://docs.python.org/3/library/asyncio.html")
        self.assertEqual(parsed[0]["engine"], "ddg")

        with mock.patch.object(engines, "proxy_available", return_value=True), \
             mock.patch.dict(sys.modules, {"curl_cffi": None}), \
             mock.patch.object(
                 engines,
                 "http_get",
                 return_value=(202, "https://lite.duckduckgo.com/lite/", {}, b"anomaly.js challenge"),
             ):
            with self.assertRaises(engines.CaptchaError):
                engines.ddg_search("STM32 PWM", 5)

        if importlib.util.find_spec("curl_cffi") is not None:
            fake_resp = mock.Mock(status_code=202, text="anomaly.js challenge")
            with mock.patch.object(engines, "proxy_available", return_value=True), \
                 mock.patch("curl_cffi.requests.post", return_value=fake_resp):
                with self.assertRaises(engines.CaptchaError):
                    engines.ddg_search("STM32 PWM", 5)

        # 代理关闭时：显式请求 ddg 不记入失败惩罚，自动回退 so360 并给出非阻塞提醒
        sample_360 = [
            {
                "title": "STM32 PWM 中文备选结果",
                "url": "https://blog.csdn.net/example/article/details/1",
                "snippet": "2025-05-01 STM32 HAL 库定时器配置备选资料。",
                "engine": "so360",
                "rank": 1,
                "published": "",
                "score": 0.0,
            }
        ]
        with mock.patch.object(config, "proxy_available", return_value=False), \
             mock.patch.object(engines, "proxy_available", return_value=False), \
             mock.patch.object(engines, "searxng_ready_hint", return_value=True), \
             mock.patch.object(config, "load_tavily_key", return_value=""), \
             mock.patch.object(config, "WEBSEARCH_PROXY", "http://127.0.0.1:7897"), \
             mock.patch.object(config, "WEBSEARCH_PROXY_MODE", "auto"), \
             mock.patch.dict(server.ENGINE_FUNCS, {"so360": lambda *a, **kw: sample_360, "school": lambda *a, **kw: []}):
            res = server.web_search(
                {
                    "queries": [{"query": "STM32 HAL TIM PWM", "engines": ["ddg"]}],
                    "backend": "auto",
                    "format": "compact",
                }
            )
        txt = res["content"][0]["text"]
        self.assertEqual(server.STATES["ddg"].failures, 0)
        self.assertIn("proxy_offline", txt)
        self.assertIn("https://blog.csdn.net/example/article/details/1", txt)
        self.assertIn("7897 未开启", txt)

        # 中文查询走 so360 正常返回时，不弹代理提醒以免刷屏
        with mock.patch.object(config, "proxy_available", return_value=False), \
             mock.patch.object(engines, "proxy_available", return_value=False), \
             mock.patch.object(engines, "searxng_ready_hint", return_value=True), \
             mock.patch.object(config, "load_tavily_key", return_value=""), \
             mock.patch.dict(server.ENGINE_FUNCS, {"so360": lambda *a, **kw: sample_360, "school": lambda *a, **kw: []}):
            zh_res = server.web_search({"queries": [{"query": "南航 选课"}], "backend": "free", "format": "compact"})
        self.assertNotIn("7897 未开启", zh_res["content"][0]["text"])

    def test_16_so360_consecutive_empty_detection(self) -> None:
        with mock.patch.dict(server.ENGINE_FUNCS, {"so360": lambda *a, **kw: []}):
            out1 = server.run_engine("so360", "正常中文查询", 5, 1, "all", "", "")
            out2 = server.run_engine("so360", "第二个正常查询", 5, 1, "all", "", "")
        self.assertEqual(out1["status"], "ok")
        self.assertEqual(out2["status"], "empty")
        self.assertIn("连续 2 次空返", out2["message"])

        with mock.patch.dict(
            server.ENGINE_FUNCS,
            {"so360": lambda *a, **kw: [{"title": "恢复结果", "url": "https://a.cn/1", "snippet": "正常摘要信息内容。"}]},
        ):
            out3 = server.run_engine("so360", "第三个正常查询", 5, 1, "all", "", "")
        self.assertEqual(out3["status"], "ok")
        self.assertEqual(server.STATES["so360"].consecutive_empty, 0)

    def test_17_web_read_overseas_offline_hint(self) -> None:
        with mock.patch.object(reader, "assert_public_url"), \
             mock.patch.object(reader, "proxy_available", return_value=False), \
             mock.patch.object(reader, "WEBSEARCH_PROXY", "http://127.0.0.1:7897"), \
             mock.patch.object(reader, "WEBSEARCH_PROXY_MODE", "auto"), \
             mock.patch.object(reader, "http_get", side_effect=TimeoutError("timed out")):
            with self.assertRaises(RuntimeError) as ctx:
                server.fetch_page("https://docs.python.org/3/library/asyncio.html")
            self.assertIn("7897 未开启", str(ctx.exception))

            with self.assertRaises(TimeoutError):
                server.fetch_page("https://blog.csdn.net/demo/article/1")

    def test_18_tavily_quota_saving_and_monthly_stats(self) -> None:
        zh_results = [
            {"title": f"南航选课通知 {i}", "url": f"https://a.nuaa.edu.cn/{i}", "snippet": "教务处选课时间安排通知。", "engine": "so360"}
            for i in range(3)
        ]
        tavily_calls: list[str] = []
        school_calls: list[str] = []

        def fake_tavily(q, *args, **kwargs):
            tavily_calls.append(q)
            return [{"title": "Tavily fallback", "url": "https://example.org/t1", "snippet": "fallback content", "engine": "tavily"}]

        def fake_school(q, *args, **kwargs):
            school_calls.append(q)
            return []

        with mock.patch.object(config, "proxy_available", return_value=False), \
             mock.patch.object(engines, "searxng_ready_hint", return_value=True), \
             mock.patch.object(config, "load_tavily_key", return_value="tvly-test"), \
             mock.patch.object(config, "load_key", return_value="sk-test"), \
             mock.patch.dict(
                 server.ENGINE_FUNCS,
                 {"so360": lambda *a, **kw: zh_results, "tavily": fake_tavily, "school": fake_school},
             ):
            res_ok = server.web_search({"queries": [{"query": "南航 选课"}], "backend": "auto", "format": "compact"})
        self.assertFalse(res_ok["isError"])
        self.assertEqual(tavily_calls, [], "中文普通查询 so360 足够时不该消耗 Tavily 额度")

        # so360 不足 3 条时：优先补 Tavily，并计入 month=1/1000
        with mock.patch.object(config, "proxy_available", return_value=False), \
             mock.patch.object(engines, "searxng_ready_hint", return_value=True), \
             mock.patch.object(config, "load_tavily_key", return_value="tvly-test"), \
             mock.patch.object(config, "load_key", return_value="sk-test"), \
             mock.patch.dict(
                 server.ENGINE_FUNCS,
                 {"so360": lambda *a, **kw: [], "tavily": fake_tavily, "school": fake_school},
             ):
            res_fb = server.web_search({"queries": [{"query": "南航 微机原理"}], "backend": "auto", "format": "compact"})
            status_txt = server.web_status()["content"][0]["text"]
        self.assertEqual(len(tavily_calls), 1)
        self.assertIn("Tavily", res_fb["content"][0]["text"])
        self.assertIn("month=1/1000", status_txt)
        self.assertIn("month=1", status_txt)

    def test_19_tavily_native_params_and_scope(self) -> None:
        captured: list[dict] = []
        captured_headers: list[dict[str, str]] = []

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps(
                    {
                        "results": [
                            {
                                "title": "asyncio — Python Docs",
                                "url": "https://docs.python.org/3/library/asyncio.html",
                                "content": "Asyncio reference.",
                                "published_date": "2026-01-10",
                                "score": 0.9,
                            }
                        ]
                    }
                ).encode("utf-8")

        class _FakeOpener:
            def open(self, req, timeout=10):
                captured.append(json.loads(req.data.decode("utf-8")))
                captured_headers.append({k.lower(): v for k, v in req.header_items()})
                return _FakeResp()

        with mock.patch.object(config, "proxy_available", return_value=False), \
             mock.patch.object(config, "load_tavily_key", return_value="tvly-test"), \
             mock.patch.object(engines, "load_tavily_key", return_value="tvly-test"), \
             mock.patch.object(engines, "direct_opener", return_value=_FakeOpener()):
            res_code = server.web_search(
                {
                    "queries": [{"query": "Python asyncio TaskGroup"}],
                    "scope": "code",
                    "freshness": "week",
                    "backend": "free",
                    "format": "compact",
                }
            )
            res_docs = server.web_search(
                {
                    "queries": [{"query": "ROS 2 control documentation"}],
                    "scope": "docs",
                    "backend": "free",
                    "format": "compact",
                }
            )
            res_site = server.web_search(
                {
                    "queries": [{"query": "ROS 2 control"}],
                    "scope": "docs",
                    "site": "docs.ros.org",
                    "backend": "free",
                    "format": "compact",
                }
            )
        self.assertFalse(res_code["isError"])
        self.assertFalse(res_docs["isError"])
        self.assertFalse(res_site["isError"])
        self.assertEqual(len(captured), 3)
        self.assertNotIn("api_key", captured[0])
        self.assertEqual(captured_headers[0].get("authorization"), "Bearer tvly-test")
        self.assertEqual(captured[0]["time_range"], "week")
        self.assertEqual(captured[0]["include_domains"], config.SCOPE_DOMAINS["code"])
        self.assertNotIn("site:", captured[0]["query"])
        # scope=docs 不再用硬白名单误杀 docs.ros.org
        self.assertNotIn("include_domains", captured[1])
        self.assertEqual(captured[2]["include_domains"], ["docs.ros.org"])

    def test_20_github_raw_rewrite_and_markdown_toc(self) -> None:
        self.assertEqual(
            server.rewrite_github_raw_url("https://github.com/python/cpython/blob/main/README.rst?plain=1"),
            "https://raw.githubusercontent.com/python/cpython/main/README.rst",
        )
        self.assertEqual(
            server.rewrite_github_raw_url("https://github.com/python/cpython"),
            "https://github.com/python/cpython",
        )

        md = (
            "# Title One\n"
            "intro text\n\n"
            "```python\n"
            "# not a heading inside code\n"
            "x = 1\n"
            "```\n\n"
            "## Section Two\n"
            + ("body line " * 180)
        )
        toc = server.extract_markdown_toc(md)
        self.assertEqual([t["title"] for t in toc], ["Title One", "Section Two"])
        self.assertEqual(md[toc[1]["start"] : toc[1]["start"] + 14], "## Section Two")

        with mock.patch.object(reader, "assert_public_url"), \
             mock.patch.object(reader, "proxy_available", return_value=False), \
             mock.patch.object(
                 reader,
                 "http_get",
                 return_value=(200, "https://raw.githubusercontent.com/a/b/main/doc.md", {"Content-Type": "text/plain"}, md.encode("utf-8")),
             ):
            out = server.web_read(
                {"urls": ["https://github.com/a/b/blob/main/doc.md"], "max_chars": 1000, "render": "http"}
            )["content"][0]["text"]
        self.assertIn("提取: github_raw", out)
        self.assertIn("目录（按 start 跳转）:", out)
        self.assertIn("## Section Two (start=", out)

    def test_21_http_gzip_and_charset_decode(self) -> None:
        gb_bytes = "南航教务处通知".encode("gb18030")
        self.assertEqual(config.decode_body(gb_bytes, "text/html; charset=gb2312"), "南航教务处通知")

        gz_buf = io.BytesIO()
        with gzip.GzipFile(fileobj=gz_buf, mode="wb") as f:
            f.write("compressed body 内容".encode("utf-8"))
        gz_bytes = gz_buf.getvalue()

        class _GzResp:
            status = 200
            headers = {"Content-Encoding": "gzip", "Content-Type": "text/html; charset=utf-8"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def geturl(self):
                return "https://example.com/"

            def read(self, n=-1):
                return gz_bytes

        fake_opener = mock.Mock()
        fake_opener.open.return_value = _GzResp()
        with mock.patch.object(config, "direct_opener", return_value=fake_opener):
            st, _u, _h, body_bytes = config.http_get("https://example.com/")
        self.assertEqual(st, 200)
        self.assertEqual(body_bytes.decode("utf-8"), "compressed body 内容")

    def test_22_rrf_domain_quality_weighting(self) -> None:
        group = [
            {
                "title": "付费文库第一条结果标题",
                "url": "https://wenku.baidu.com/view/123",
                "snippet": "需要下载券查看全文。",
                "engine": "so360",
            },
            {
                "title": "官方文档第二条结果标题",
                "url": "https://docs.python.org/3/library/asyncio.html",
                "snippet": "Official documentation for asyncio.",
                "engine": "so360",
            },
        ]
        fused = server.rrf_fuse([group], limit=5)
        self.assertEqual(fused[0]["host"], "docs.python.org")
        self.assertGreater(fused[0]["score"], fused[1]["score"])
        self.assertEqual(server.domain_quality_weight("max.book118.com"), 0.4)
        self.assertEqual(server.domain_quality_weight("jwc.nuaa.edu.cn"), 1.25)

    def test_23_cache_prune_expired(self) -> None:
        old_ts = time.time() - 9 * 86400
        now_ts = time.time()
        with server.CACHE.lock:
            server.CACHE.conn.execute("INSERT INTO search_cache VALUES (?, ?, ?)", ("old_k", old_ts, "[]"))
            server.CACHE.conn.execute("INSERT INTO search_cache VALUES (?, ?, ?)", ("new_k", now_ts, "[]"))
            server.CACHE.conn.execute(
                "INSERT INTO page_cache VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("https://old.example|main=1", old_ts, 200, "text/html", "Old", "old", "builtin"),
            )
            server.CACHE.conn.execute(
                "INSERT INTO page_cache VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("https://new.example|main=1", now_ts, 200, "text/html", "New", "new", "builtin"),
            )
            server.CACHE.conn.commit()
        server.CACHE.prune_expired(max_age_sec=7 * 86400)
        with server.CACHE.lock:
            s_keys = [r[0] for r in server.CACHE.conn.execute("SELECT key FROM search_cache").fetchall()]
            p_urls = [r[0] for r in server.CACHE.conn.execute("SELECT url FROM page_cache").fetchall()]
        self.assertEqual(s_keys, ["new_k"])
        self.assertEqual(p_urls, ["https://new.example|main=1"])

    def test_24_v341_official_fallback_cache_and_4xx_fastfail(self) -> None:
        # 1) 4xx(非429) 快速失败，不再重试 3 次
        open_calls = 0

        class _ErrOpener:
            def open(self, req, timeout=10):
                nonlocal open_calls
                open_calls += 1
                raise config.urllib.error.HTTPError(req.full_url, 483, "Rejected", {}, None)

        with mock.patch.object(engines, "load_key", return_value="sk-test"), \
             mock.patch.object(engines, "direct_opener", return_value=_ErrOpener()):
            with self.assertRaises(RuntimeError) as ctx:
                engines.search_upstream("南航 自动化")
        self.assertEqual(open_calls, 1)
        self.assertIn("483", str(ctx.exception))

        # 2) scope=official: so360 空返 + school 失败时自动再补 tavily，且结果写入缓存
        tavily_hits = 0

        def fake_tavily(q, *args, **kwargs):
            nonlocal tavily_hits
            tavily_hits += 1
            return [
                {
                    "title": "南航自动化学院专业介绍",
                    "url": "https://cae.nuaa.edu.cn/intro",
                    "snippet": "南航自动化学院培养方案与专业方向。",
                    "engine": "tavily",
                }
            ]

        def fail_school(q, *args, **kwargs):
            raise RuntimeError("HTTP 483")

        with mock.patch.object(config, "proxy_available", return_value=False), \
             mock.patch.object(engines, "searxng_ready_hint", return_value=True), \
             mock.patch.object(config, "load_tavily_key", return_value="tvly-test"), \
             mock.patch.object(config, "load_key", return_value="sk-test"), \
             mock.patch.dict(
                 server.ENGINE_FUNCS,
                 {"so360": lambda *a, **kw: [], "school": fail_school, "tavily": fake_tavily},
             ):
            r1 = server.web_search(
                {"queries": [{"query": "南航 自动化 培养方案"}], "scope": "official", "backend": "auto", "format": "compact"}
            )
            r2 = server.web_search(
                {"queries": [{"query": "南航 自动化 培养方案"}], "scope": "official", "backend": "auto", "format": "compact"}
            )
        self.assertEqual(tavily_hits, 1, "第二次同查询应命中 fallback tavily 缓存")
        self.assertIn("cae.nuaa.edu.cn", r1["content"][0]["text"])
        self.assertIn("cache", r2["content"][0]["text"])

    def test_25_v350_per_query_fallback_and_no_docker_routing(self) -> None:
        # 1) 未配置 NUAA_API_KEY 时：auto 兜底跳过 school，不刷报错
        school_calls: list[str] = []
        with mock.patch.object(config, "proxy_available", return_value=False), \
             mock.patch.object(engines, "searxng_ready_hint", return_value=True), \
             mock.patch.object(config, "load_tavily_key", return_value=""), \
             mock.patch.object(config, "load_key", return_value=""), \
             mock.patch.dict(
                 server.ENGINE_FUNCS,
                 {
                     "so360": lambda *a, **kw: [],
                     "school": lambda q, *a, **kw: school_calls.append(q) or [],
                 },
             ):
            res_nokey = server.web_search({"queries": [{"query": "南航 空查询测试"}], "backend": "auto", "format": "json"})
        self.assertEqual(school_calls, [])
        self.assertNotIn("school", json.loads(res_nokey["content"][0]["text"])["engine_status"])

        # 2) 多查询按单条判断兜底：Q1 >= 3 条，Q2 = 0 条时，仅 Q2 触发 tavily 兜底
        q1_hits = [
            {"title": f"结果 {i}", "url": f"https://example.cn/{i}", "snippet": "正常结果摘要信息。", "engine": "so360"}
            for i in range(4)
        ]
        fb_queries: list[str] = []

        def fake_so360(q, *args, **kwargs):
            return q1_hits if "信号" in q else []

        def fake_tavily(q, *args, **kwargs):
            fb_queries.append(q)
            return [{"title": "Tavily Q2", "url": "https://example.org/q2", "snippet": "Q2 fallback", "engine": "tavily"}]

        with mock.patch.object(config, "proxy_available", return_value=False), \
             mock.patch.object(engines, "searxng_ready_hint", return_value=True), \
             mock.patch.object(config, "load_tavily_key", return_value="tvly-test"), \
             mock.patch.object(config, "load_key", return_value=""), \
             mock.patch.dict(server.ENGINE_FUNCS, {"so360": fake_so360, "tavily": fake_tavily}):
            res_multi = server.web_search(
                {
                    "queries": [{"query": "数字信号处理"}, {"query": "稀疏偏冷门查询"}],
                    "backend": "auto",
                    "format": "json",
                }
            )
        self.assertEqual(fb_queries, ["稀疏偏冷门查询"])
        payload_multi = json.loads(res_multi["content"][0]["text"])
        self.assertEqual(len(payload_multi["queries"][1]["results"]), 1)

        # 3) 无 Docker/SearXNG 且有 Tavily Key 时，中文默认查询自动切到 Tavily 并附带降级提示
        with mock.patch.object(config, "proxy_available", return_value=False), \
             mock.patch.object(engines, "searxng_ready_hint", return_value=False), \
             mock.patch.object(config, "load_tavily_key", return_value="tvly-test"), \
             mock.patch.object(config, "load_key", return_value=""), \
             mock.patch.dict(server.ENGINE_FUNCS, {"tavily": fake_tavily}):
            res_nodocker = server.web_search({"queries": [{"query": "自动控制原理"}], "backend": "auto", "format": "compact"})
        txt_nodocker = res_nodocker["content"][0]["text"]
        self.assertIn("https://example.org/q2", txt_nodocker)
        self.assertIn("自动切换至 Tavily", txt_nodocker)

    def test_26_v350_arxiv_query_builder_shared_meta_and_browser_which(self) -> None:
        self.assertEqual(
            engines._build_arxiv_query("transformer attention efficiency"),
            "all:transformer AND all:attention AND all:efficiency",
        )
        self.assertEqual(engines._build_arxiv_query('"digital filter"'), '"digital filter"')
        self.assertEqual(engines._build_arxiv_query("ti:Kalman AND all:filter"), "ti:Kalman AND all:filter")

        server.CACHE.set_meta("last_free_use", "12345.6")
        self.assertEqual(server.CACHE.get_meta("last_free_use"), "12345.6")
        self.assertEqual(server.CACHE.get_meta("missing_key", "fallback"), "fallback")

        with mock.patch.object(reader, "BROWSER_PATH", ""), \
             mock.patch.object(shutil, "which", side_effect=lambda cmd: r"D:\Apps\msedge.exe" if cmd == "msedge" else None):
            self.assertEqual(reader.find_browser(), r"D:\Apps\msedge.exe")

        with mock.patch.object(engines.time, "monotonic", return_value=5.0):
            bucket = engines.TokenBucket(30.0, 2, 2)
            self.assertEqual(bucket.try_acquire(wait_max=0.0), (True, 0.0))


if __name__ == "__main__":
    unittest.main()
