<div align="center">

![web-search-mcp banner](./assets/banner.jpg)

# web-search-mcp

**四层混合联网搜索与网页正文提取 MCP 服务器（Stateless Streamable HTTP）**

[English](https://github.com/Lappio/web-search-mcp) · **简体中文**

[![License: MIT](https://img.shields.io/badge/License-MIT-emerald.svg)](./LICENSE)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB.svg?logo=python&logoColor=white)](https://www.python.org/)
[![MCP Streamable HTTP](https://img.shields.io/badge/MCP-Streamable%20HTTP-6366F1.svg)](https://modelcontextprotocol.io/)
[![Docker Compose](https://img.shields.io/badge/Docker-Compose-2496ED.svg?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![Co-Created with Antigravity](https://img.shields.io/badge/Co--Created%20with-Antigravity%20%26%20Gemini-4285F4.svg?logo=googlegemini&logoColor=white)](#co-creation--credits)

*专为接入第三方网关 / 非 Anthropic 模型（如 DeepSeek、Qwen、OpenCode Go 等）的 **Claude Code** 与各类 MCP 客户端打造，替代不可用的服务端内置 `WebSearch`，以单入口统一调度 5 个搜索引擎与 3 级网页抓取链路。*

[四层架构](#四层五引擎架构) · [MCP 工具](#暴露的-mcp-工具) · [快速部署](#快速部署docker-compose) · [接入 Claude Code](#接入-claude-code桌面版--cli) · [常见问题](#常见问题troubleshooting)

</div>

---

## 为什么做这个项目？

当你在 **Claude Code 桌面版 / CLI** 中通过第三方网关使用 DeepSeek 等外部模型时，Claude Code 内置的 `WebSearch` 往往会失效——因为原生 `WebSearch` 是 Anthropic 的**服务端工具（server-side tool）**，第三方网关和外部模型无法在服务端执行它。

`web-search-mcp` 在你的 VPS 上以 Docker 一键部署一个**无状态 Streamable HTTP MCP 服务端**，把联网搜索与网页正文提取转为标准客户端 Tool Call：

- **单入口全托管**：客户端只需配置 **1 个 MCP 地址**，所有搜索流量从 VPS 发出，无需本机折腾代理或存放各家 API Key。
- **零断连设计**：启用 `FastMCP(stateless_http=True)`，笔记本休眠唤醒或网络切换不会出现 `Session not found`。
- **防“硬凑结果”自动兜底**：内置中英文分词相关性复核与 YouTube 异常填充检测，L1 免费层空结果或质量可疑时自动切到 L2 Tavily 兜底。
- **多 Key 轮换与冷却池**：支持 TinyFish 与 Tavily 逗号分隔多 Key 自动轮询；遇 `429` 冷却 60 秒、遇 `401/402/403` 或额度耗尽冷却 24 小时并自动排除重试。
- **统一 CSV 记账与安全防护**：全引擎自动写入标准 CSV 用量日志；强制 Bearer Token 鉴权、DNS Rebinding 白名单与 `web_fetch` SSRF 私有 IP 拦截。

---

## 四层五引擎架构

```mermaid
flowchart LR
    Client["MCP Client (Claude Code / DeepSeek)"]
    Proxy["HTTPS Reverse Proxy (Tailscale Serve / Caddy / Tunnel)"]
    Server["search-mcp (FastMCP Stateless HTTP :8765)"]
    Log["TTL Cache + CSV Usage Logger"]

    L1A["L1A: TinyFish API (Search + Batch Fetch)"]
    L1B["L1B: Self-Hosted SearXNG (:8080 JSON API)"]
    L2["L2: Tavily API (Multi-Key Rotation Pool)"]
    L3["L3: Exa Remote MCP (mcp.exa.ai/mcp)"]
    L4["L4: Parallel Remote MCP (search.parallel.ai/mcp)"]
    Direct["Fallback: Local httpx + Trafilatura"]

    Client -->|"HTTPS POST /mcp (Bearer Token)"| Proxy
    Proxy -->|"127.0.0.1:8765"| Server
    Server --> Log
    Server -->|"Default Primary"| L1A
    Server -->|"Unlimited Backup"| L1B
    Server -->|"Auto Fallback on Empty / Low Relevance"| L2
    Server -->|"Semantic & Entity Graph / Fetch Backup"| L3
    Server -->|"Fresh News & Multi-Query Synthesis"| L4
    Server -->|"Last-Resort Markdown Fetch"| Direct
```

| 层级 | 引擎 | 适用场景与触发策略 | 配额 / 密钥 |
| :--- | :--- | :--- | :--- |
| **L1 默认首选** | **TinyFish** + **自建 SearXNG** | 精确关键词搜索（中英文、报错、产品、实体）+ 批量网页抓取（支持 JS 渲染与 X 推文全文 Markdown）；TinyFish 触及软限流或未配 Key 时无缝降级至本地 SearXNG | TinyFish 免费层 30 搜/分、150 抓/分（支持多 Key）；SearXNG 自建零限额免 Key |
| **L2 精确兜底** | **Tavily**（多 Key 轮换池） | L1 返回空结果、报错、或启发式复核判定疑似“硬凑结果”时自动触发；也支持双引擎交叉验证 | 免费层 1000 credits/月/Key，支持逗号分隔多 Key 自动轮换 |
| **L3 语义与图谱** | **Exa**（`mcp.exa.ai/mcp`） | 模糊回忆、语义匹配、人物/技术关系链、以及 `web_fetch_exa` 抓取备选 | 官方远程 MCP 自带匿名免费层；可选填 `EXA_API_KEY` 提额 |
| **L4 时效与综述** | **Parallel**（`search.parallel.ai/mcp`） | 最新新闻、官方一手源、多 query 聚合综述 | 官方远程 MCP 自带匿名免费层 |
| **抓取最终兜底** | **Direct Fetch**（`httpx` + `trafilatura`） | TinyFish 与 Exa 均抓取失败时，由 VPS 本地直接提取干净 Markdown 正文 | 零成本、免 Key、内置 SSRF 防护 |

---

## 暴露的 MCP 工具

接口收敛为 3 个清晰工具，减轻模型选工具负担，同时通过 MCP `instructions` 自动下发四层选型策略与 7 条搜索质量防线（时间窗门禁、约束清单、来源类型矩阵、确定/疑似/未找到置信度分级、双引擎交叉验证等）：

| 工具名 | 核心参数 | 说明 |
| :--- | :--- | :--- |
| `web_search` | `query`, `engine="auto"\|"tinyfish"\|"searxng"\|"tavily"\|"exa"\|"parallel"`, `max_results`, `depth`, `topic`, `time_range`, `queries` | 默认 `auto` 执行 `TinyFish / SearXNG -> 质量检测 -> Tavily 自动兜底`，也支持按场景直指引擎 |
| `web_fetch` | `urls`（单 URL 或最多 5 个 URL 列表）, `engine="auto"\|"tinyfish"\|"exa"\|"direct"`, `max_chars_per_url` | 批量抓取网页与 X 推文全文，输出干净 Markdown 并按字符预算截断保护上下文 |
| `search_status` | 无 | 实时返回 5 个引擎连通性、多 Key 池可用/冷却状态、缓存命中率及今日/当月调用统计 |

---

## 快速部署（Docker Compose）

### 1. 克隆仓库并准备配置文件

```bash
git clone https://github.com/Lappio/web-search-mcp.git
cd web-search-mcp

cp .env.example .env
cp searxng/settings.yml.example searxng/settings.yml
chmod 600 .env
```

### 2. 生成密钥并填写 `.env`

生成随机 `MCP_AUTH_TOKEN` 与 `SEARXNG_SECRET_KEY`：

```bash
# 生成 MCP Bearer Token
openssl rand -base64 32 | tr '+/' '-_' | tr -d '='

# 生成 SearXNG Secret Key（同步填入 .env 与 searxng/settings.yml）
openssl rand -hex 32
```

编辑 `.env`（**即使暂不填外部 API Key，也能靠自建 SearXNG + Exa/Parallel 免费层 + 本地直抓立刻跑通**）：

```dotenv
MCP_AUTH_TOKEN=<刚才生成的随机 Token>
SEARXNG_SECRET_KEY=<刚才生成的 64 位 hex>

# L1 默认首选（支持逗号分隔多 Key 轮换，免费注册免绑卡）
TINYFISH_API_KEYS=sk-tinyfish-key1,sk-tinyfish-key2

# L2 精确兜底（支持逗号分隔多 Key 轮换）
TAVILY_API_KEYS=tvly-key1,tvly-key2

# L3 / L4 远程 MCP（留空即可走官方匿名免费层）
EXA_MCP_URL=https://mcp.exa.ai/mcp
EXA_API_KEY=
PARALLEL_MCP_URL=https://search.parallel.ai/mcp
PARALLEL_API_KEY=

# 允许访问的 Host 白名单（如你的 Tailscale 域名或反代域名）
MCP_ALLOWED_HOSTS=your-vps.tailnet.ts.net,127.0.0.1,localhost
```

同时将 `searxng/settings.yml` 中的 `secret_key` 替换为你生成的随机 hex。

### 3. 启动容器

```bash
mkdir -p data && sudo chown -R 10001:10001 data
docker compose up -d --build
docker compose ps
```

验证本地健康检查：

```bash
curl -s http://127.0.0.1:8765/health
# 期望输出: {"status":"ok"}
```

### 4. 安全暴露 HTTPS（推荐 Tailscale Serve）

本服务默认仅绑定 `127.0.0.1:8765`，不直接暴露公网端口。推荐通过 **Tailscale Serve** 提供仅 Tailnet 内网可访问的合法 HTTPS 证书（零公网暴露、不占用公网 443）：

```bash
sudo tailscale serve --bg --https=8444 http://127.0.0.1:8765
tailscale serve status
```

*(也可使用 Caddy、Nginx 或 Cloudflare Tunnel 反向代理到 `http://127.0.0.1:8765`，并将域名加入 `.env` 的 `MCP_ALLOWED_HOSTS`。)*

---

## 接入 Claude Code（桌面版 & CLI）

### 1. 注册远程 MCP

```bash
claude mcp add --scope user --transport http vps-search \
  https://your-vps.tailnet.ts.net:8444/mcp \
  --header "Authorization: Bearer <YOUR_MCP_AUTH_TOKEN>"
```

或手动合并到 `~/.claude.json`：

```json
{
  "mcpServers": {
    "vps-search": {
      "type": "http",
      "url": "https://your-vps.tailnet.ts.net:8444/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_MCP_AUTH_TOKEN>"
      }
    }
  }
}
```

### 2. 屏蔽失效的内置 `WebSearch` 并自动放行本 MCP

在 `~/.claude/settings.json` 中合并以下权限规则（如果希望抓网页也全走 TinyFish / Exa，可一并将 `"WebFetch"` 加入 `deny`）：

```json
{
  "permissions": {
    "deny": [
      "WebSearch"
    ],
    "allow": [
      "mcp__vps-search__*"
    ]
  }
}
```

重启 Claude Code 后执行 `/mcp`，看到 `vps-search` 显示已连接并列出 `web_search`、`web_fetch`、`search_status` 即可使用。

---

## 常见问题（Troubleshooting）

- **电脑开了代理软件（Clash / Surge 等）导致连不上 Tailscale 域名**：将 `*.ts.net` 与 `100.64.0.0/10` 加入代理直连/绕过规则后，在浏览器访问 `https://<your-vps>.ts.net:8444/health` 确认返回 `{"status":"ok"}`。
- **模型依然优先调用内置 `WebFetch`**：将 `~/.claude/settings.json` 中的 `permissions.deny` 设为 `["WebSearch", "WebFetch"]`，强制网页与 X 推文抓取也全部走 VPS 的 `web_fetch`。
- **更新或新增 API Key**：直接修改 `.env` 中的 `TINYFISH_API_KEYS` 或 `TAVILY_API_KEYS`（逗号分隔），然后执行 `docker compose up -d --force-recreate search-mcp` 即可生效。

---

## 开发与测试

在容器内运行完整单元测试（覆盖多 Key 轮换、429 冷却排除、滑动窗口限流、防硬凑检测、Tavily 自动兜底、SearXNG 降级、抓取级联与 CSV 记账）：

```bash
docker exec search-mcp-server python3 -m pytest -v
```

### 目录结构

```text
web-search-mcp/
├── assets/
│   └── banner.jpg                  # 项目封面架构图
├── docker-compose.yml              # SearXNG + search-mcp 编排
├── .env.example                    # 环境变量模板
├── searxng/
│   └── settings.yml.example        # 私有 SearXNG 脱敏配置模板
├── data/
│   └── .gitkeep                    # 运行期自动生成 usage.log（已 gitignore）
├── README.md                       # 英文主文档
├── README_ZH.md                    # 中文文档
└── mcp_server/
    ├── Dockerfile
    ├── requirements.txt
    ├── app/
    │   ├── config.py               # 环境变量配置
    │   ├── key_pool.py             # 多 Key 轮换池 + 冷却状态机 + 滑动窗口限流
    │   ├── cache.py                # 内存 TTL LRU 缓存
    │   ├── usage_log.py            # 统一 CSV 记账与统计
    │   ├── router.py               # 四层路由 + 防“硬凑结果”检测 + 级联抓取
    │   ├── server.py               # FastMCP Stateless HTTP + Bearer 鉴权 + 7 条 Hard Rules
    │   └── providers/
    │       ├── tinyfish.py         # TinyFish Search & Batch Fetch
    │       ├── searxng.py          # 本地 SearXNG JSON API
    │       ├── tavily.py           # Tavily Search 多 Key 轮换
    │       ├── remote_mcp.py       # Exa & Parallel 远程 Streamable HTTP MCP 代理
    │       └── direct_fetch.py     # 本地 httpx + Trafilatura（含 SSRF 校验）
    └── tests/
        └── test_core.py            # 核心路由、池化、降级与日志单元测试
```

---

## Co-Creation & Credits

本项目由 **[Lappio](https://github.com/Lappio)** 与 **Antigravity (Gemini)** 共同设计、构建并打磨开源文档：

- **Architecture, Multi-Engine Routing & Engineering**: Lappio & Antigravity (Gemini)
- **Upstream Search & Extraction Ecosystem**: [Model Context Protocol (MCP)](https://modelcontextprotocol.io/), [SearXNG](https://github.com/searxng/searxng), [TinyFish](https://www.tinyfish.ai/), [Tavily](https://tavily.com/), [Exa](https://exa.ai/), [Parallel](https://parallel.ai/), [Trafilatura](https://github.com/adbar/trafilatura)

---

## License

基于 [MIT License](./LICENSE) 开源。
