# nuaa-websearch MCP v4.0

专为南航同学打造的**零必需依赖、省额度、国内网络极致友好**的并发多引擎联网搜索与深度文档读取 MCP Server（`v4.0.0`）。

- **核心零依赖 + 可选豪华加速**：仅靠 Python 3.10+ 标准库即可运行（兼容 `python -I` 隔离模式）；检测到可选包（`curl_cffi`、`trafilatura`、`pymupdf4llm`、`ddgs`、`markitdown`、`charset-normalizer`）自动解锁顶级性能。
- **15 引擎智能路由与月额度均衡**：
  - 中文通用优先走 **WSL2 零冷启保活 `so360`**（保活后热响应 0.14~1.3s，自动过滤 `ai.so.com` 并在复杂布尔查询空返时精简重试）；
  - 学术场景走零验证码直连 **`openalex` + `arxiv`**（覆盖 IEEE/ACM/Springer、带引用数与 OA PDF 直链，不足补 `crossref`）；
  - 代码/排错走零验证码直连 **`github` + `stackexchange`**；
  - 海外/通用支持 **`ddg`（`ddgs` 多后端轮换）**、**`wikipedia`**，以及按月度剩余额度比例自动均衡调度的 BYOK 免费池（**`exa` / `serper` / `tavily`**）与校内网关 **`school`**（精准识别 HTTP 483 校外拦截并自动冷却）；
  - `backend="cache"` 通过 **SQLite FTS5 `trigram`** 毫秒级离线全文回查已读网页库。
- **混合重排与去噪**：RRF × 域名质量加权 × BM25 覆盖度 × 时效衰减 + 3-gram Jaccard 跨站搬运去重 + 单域名多样性上限（默认每域名最多 2 条，防单站霸屏）。
- **四级深度网页与多格式文档读取**：
  - **L0 零开销直读**：GitHub `blob`→`raw`、GitHub Repo 根目录→直读 `README.md`、arXiv `abs`→官方 HTML、请求头携带 `Accept: text/markdown` 享受现代文档站原生 Markdown；
  - **L1 隐身传输**：优先 `curl_cffi` Chrome TLS 指纹伪装（逐跳手动重定向 SSRF 校验）+ 自适应双轨代理自动反切 + `ETag/Last-Modified` 304 续期 + Singleflight 并发合并；
  - **L2 高保真解析**：`trafilatura`（含表格 + 覆盖率不足二级 `favor_recall=True`）、`pymupdf4llm`（保多栏与表格）、**零依赖内置 `.docx` / `.xlsx` / `.pptx` 解析器**、自动提取页面 `## Attachments` 附件直链、章节感知（带标题路径）BM25 抽段；
  - **L3 安全无头兜底**：仅在原始 HTML 文本 `< 400` 字时触发本机 Edge/Chrome，严格透传 `deadline`、WAF 拦截检测、超时 `taskkill /T /F` 清理整棵进程树。
- **现代 MCP 2025/2026 并发与纵深安全**：非阻塞多线程 JSON-RPC 分发（`ping` 与取消通知秒回）、完整 `Tool Annotations`、随机 Nonce `<untrusted_web_content_*>` 防闭合标签逃逸、零宽字符与隐藏 DOM 清理、IPv4-mapped IPv6 SSRF 拦截。

---

## 3 分钟快速开始

### 1. 克隆与可选加速包

```bash
git clone https://github.com/LucyMerrill/nuaa-websearch.git
cd nuaa-websearch
# 可选：解锁 curl_cffi / trafilatura / pymupdf4llm / ddgs
pip install -r requirements-optional.txt
```

### 2. 一键体检与黄金基准评测

```bash
python -I -u server.py --doctor
python -I -u server.py --bench
```

### 3. 双端统一配置模板（Antigravity & ZCode）

```json
{
  "SEARXNG_URL": "http://127.0.0.1:8889",
  "SEARXNG_AUTOSTART": "1",
  "SEARXNG_START_CMD": "wsl.exe -d Ubuntu -u root -e systemctl start searxng",
  "SEARXNG_IDLE_STOP_SECONDS": "0",
  "SEARXNG_KEEPALIVE_IDLE_SECONDS": "600",
  "WEBSEARCH_PROXY_MODE": "auto"
}
```

> Key 可通过环境变量（`NUAA_API_KEY`、`TAVILY_API_KEY`、`EXA_API_KEY`、`SERPER_API_KEY`、`GITHUB_TOKEN`）或同目录文件（`key.txt`、`tavily_key.txt`、`exa_key.txt`、`serper_key.txt`、`github_token.txt`，均已 `.gitignore`）配置。

---

## 工具说明（保持 3 个精简工具，不膨胀上下文）

| 工具 | 用途 | 关键参数 |
|---|---|---|
| `web_search` | 多引擎并发检索 + 混合重排 + FTS5 离线缓存回查 | `queries`/`query`、`scope=auto\|docs\|code\|academic\|official`、`freshness=all\|day\|week\|month\|year`、`site`、`max_per_host`（默认 2）、`backend=auto\|free\|school\|cache`、`format=markdown\|compact\|json` |
| `web_read` | 四级网页/PDF/DOCX/XLSX/PPTX 正文读取、附件清单、TOC 分页与章节感知抽段 | `urls`（最多 5 个）/`url`、`start`、`max_chars`、`question`、`render=auto\|http\|browser`、`main_only`、`refresh`、`url_timeout`（默认 25s）、`use_proxy` |
| `web_status` | 查看 15 引擎健康度、半开熔断冷却、24h P50/P90 延迟、月度额度、FTS5 缓存与 WSL 保活状态 | 无参数 |

---

## 本地测试

```bash
python -m unittest discover -s . -p "test_*.py" -v
```

36 个离线单元测试覆盖全链路解析、安全、并发取消、FTS5 与路由逻辑，零公网/Docker 依赖。

## License

[MIT](LICENSE)
