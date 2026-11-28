# nuaa-websearch MCP

专为南航同学打造的**零必需依赖、省积分、国内网络友好**的多引擎联网搜索与网页正文读取 MCP Server（`v3.5.0`）。

- **核心零依赖**：仅靠 Python 3.10+ 标准库即可运行，兼容 `python -I` 隔离模式。
- **省积分智能路由**：日常中文搜索优先走免费本地引擎（`so360`），仅单条查询结果不足 3 条时才按需补 `tavily`（每月 1000 免费额度）或 `school`（南航校内网关）。
- **内外网智能分流**：国内域名强制直连，海外站点与 `ddg` / `tavily` / `arxiv` 自动探测本地代理；代理未开时自动回退，不阻塞主流程。
- **深度网页/PDF 读取**：自动支持 GitHub `blob` → `raw` 直读、`trafilatura` 正文抽取、`pymupdf` / `pypdf` 解析 PDF、长文 Markdown 目录 `start=` 分页跳转、本机 Edge/Chrome 无头浏览器兜底 SPA。
- **工程化防护**：SQLite WAL 共享缓存（搜索 10 分钟 / 页面 24 小时）、引擎冷却持久化与 24h/月度统计、SSRF 内网防护、`<untrusted_web_content>` 提示词注入隔离。

---

## 省积分智能路由

```mermaid
flowchart TD
    Q["web_search(queries, scope, backend)"] --> E{"显式指定 engines 或 backend=school?"}
    E -- 是 --> RUN["按指定引擎执行"]
    E -- 否 --> S{"scope 分类"}
    S -- academic --> ARX["arxiv (+ 英文且有 Key 时加 tavily)"]
    S -- docs / code --> DC{"本地代理在线且 ddg 未冷却?"}
    DC -- 是 --> DDG1["ddg"]
    DC -- 否 --> TV1{"有 TAVILY_API_KEY?"}
    TV1 -- 是 --> TVR["tavily (原生 include_domains)"]
    TV1 -- 否 --> FB0
    S -- official --> FB0{"SearXNG/Docker 可用?"}
    S -- auto --> LANG{"英文查询或海外 site:?"}
    LANG -- 是 --> EN{"本地代理在线?"}
    EN -- 是 --> DDG2["ddg (+ SearXNG 可用时加 so360)"]
    EN -- 否 --> TV2{"有 TAVILY_API_KEY?"}
    TV2 -- 是 --> TVR
    TV2 -- 否 --> FB0
    LANG -- 否 --> FB0
    FB0 -- 是 --> SO["so360 (Docker SearXNG, 零积分)"]
    FB0 -- 否 --> NODOCK["自动降级: Tavily -> 校内网关"]
    SO --> CHK{"单条 query 去重结果 < 3?"}
    DDG1 --> CHK
    DDG2 --> CHK
    CHK -- 否 --> OUT["RRF 融合 + 域名质量加权输出"]
    CHK -- 是 --> BACK["按 query 逐条补齐: tavily / school (各最多 2 条)"] --> OUT
```

---

## 3 分钟快速开始

### 1. 克隆仓库

```bash
git clone https://github.com/LucyMerrill/nuaa-websearch.git
cd nuaa-websearch
```

（可选）安装增强解析依赖，不装也能正常运行：

```bash
pip install -r requirements-optional.txt
```

### 2. 选择运行模式

#### 模式 A：极速零 Docker（推荐新手先跑通）

只需 Python 3.10+，以及至少一个 Key：
- 南航校内 AI 网关 Key：`NUAA_API_KEY`（对应接口 `NUAA_API_URL`，默认 `https://token.nuaa.edu.cn/v1/tools/web-search`）
- （可选）Tavily 免费 Key：`TAVILY_API_KEY`（每月 1000 次免费检索，国内直连可达）

> 未部署 Docker/SearXNG 时，系统会自动跳过 `so360` 并无缝切换至 Tavily 或校内网关。

#### 模式 B：完整省积分版（推荐重度使用）

本地跑一个极简 SearXNG 容器只启用 `360search`，日常中文检索零消耗校内积分与 Tavily 额度，闲置 15 分钟后还会自动 `docker stop` 释放内存：

```bash
cd searxng
cp settings.yml.example settings.yml
# 生成随机 secret_key 并替换 settings.yml 中的 CHANGE_ME_TO_A_RANDOM_64_HEX_STRING
python -c "import secrets; print(secrets.token_hex(32))"
docker compose up -d
```

验证容器返回 JSON：`curl --noproxy '*' "http://127.0.0.1:8888/search?q=test&format=json"`。

### 3. 一键体检（`--doctor`）

```bash
python -I -u server.py --doctor
```

会输出 Python 版本、可选依赖安装情况、Key 是否就绪（不打印明文）、SearXNG/Docker/代理/无头浏览器状态。

---

## 客户端 MCP 配置模板

将下方路径替换为你本地仓库的绝对路径，Key 推荐写在 `env` 中（也可以在脚本同目录放 `key.txt` / `tavily_key.txt`，已被 `.gitignore` 忽略）。

### Antigravity / Claude Desktop / Cursor（`mcpServers` 格式）

```json
{
  "mcpServers": {
    "nuaa-websearch": {
      "command": "python",
      "args": ["-I", "-u", "/path/to/nuaa-websearch/server.py"],
      "env": {
        "NUAA_API_KEY": "your-nuaa-api-key",
        "TAVILY_API_KEY": "your-tavily-api-key"
      }
    }
  }
}
```

### ZCode（`mcp.servers` 格式）

```json
{
  "mcp": {
    "servers": {
      "nuaa-websearch": {
        "type": "stdio",
        "command": "D:\\tools\\python\\python.exe",
        "args": ["-I", "-u", "D:\\projects\\nuaa-websearch\\server.py"],
        "env": {
          "NUAA_API_KEY": "your-nuaa-api-key",
          "TAVILY_API_KEY": "your-tavily-api-key"
        },
        "timeoutMs": 120000
      }
    }
  }
}
```

---

## 工具说明

| 工具 | 用途 | 关键参数 |
|---|---|---|
| `web_search` | 多查询并发搜索 + RRF 融合 + 域名质量加权 | `queries` / `query`、`scope=auto\|docs\|code\|academic\|official`、`freshness=all\|day\|week\|month\|year`、`site`、`format=markdown\|compact\|json`、`backend=auto\|free\|school` |
| `web_read` | 并发抓取网页/PDF 正文、Markdown TOC 分页、按问题抽段 | `urls`（最多 5 个）/ `url`、`start`、`max_chars`、`question`、`render=auto\|http\|browser`、`main_only`、`refresh` |
| `web_status` | 查看各引擎健康度、冷却剩余时间、24h/月度统计与代理状态 | 无参数 |

---

## 常用环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `NUAA_API_KEY` | 读取 `key.txt` | 南航校内网关 API Key |
| `NUAA_API_URL` | `https://token.nuaa.edu.cn/v1/tools/web-search` | 校内网关地址，可按需覆盖 |
| `TAVILY_API_KEY` | 读取 `tavily_key.txt` | Tavily API Key（走 `Authorization: Bearer` 请求头） |
| `WEBSEARCH_PROXY` | `http://127.0.0.1:7897` | 本地 HTTP 代理地址（仅海外站点与 `ddg`/`tavily`/`arxiv` 使用） |
| `WEBSEARCH_PROXY_MODE` | `auto` | `auto`（50ms TCP 探测）/ `always` / `off` |
| `SEARXNG_URL` | `http://127.0.0.1:8888` | 本地 SearXNG 地址 |
| `SEARXNG_AUTOSTART` | `1` | `1` 时容器未启动自动执行 `docker start` |
| `SEARXNG_IDLE_STOP_SECONDS` | `900` | 闲置超时自动停容器秒数（`0` 禁用，多客户端通过共享 SQLite 同步时间戳） |
| `WEBSEARCH_BROWSER_PATH` | 自动探测 | 手动指定 Edge/Chrome/Chromium 可执行文件路径 |
| `WEBSEARCH_CACHE` | 同目录 `cache.db` | SQLite 缓存与调用遥测数据库路径 |
| `WEBSEARCH_ALLOW_PRIVATE` | `0` | 设为 `1` 允许访问内网地址（默认严格拦截） |

---

## 安全与信任边界

- **SSRF 防护**：`web_read` 与百度跳转解跳会校验协议（仅 `http`/`https`）和目标 IP，禁止访问 `localhost`、`.local`、私网/环回/链路本地/云 metadata IP，并对 HTTP 重定向逐跳校验。
  - **边界说明**：当通过本地 HTTP 代理访问海外站点或调用本机无头浏览器（`browser_dom`）渲染页面时，网络出口由代理或浏览器进程接管；请勿在不可信公网环境下将本服务直接暴露给未知用户。
- **提示词注入隔离**：`web_read` 返回的正文统一包裹在 `<untrusted_web_content>` 标签内，并提示调用方将其视为不可信外部资料而非指令。
- **凭据安全**：`.gitignore` 已默认屏蔽 `key.txt`、`tavily_key.txt`、`.env*`、`cache.db*` 与 `searxng/settings.yml`。请勿把真实密钥提交到仓库。

---

## 本地测试

```bash
python -m unittest discover -s . -p "test_*.py" -v
```

离线单元测试套件不依赖公网、Docker 或本机绝对路径，可在 Linux 与 Windows 上直接运行。

## License

[MIT](LICENSE)
