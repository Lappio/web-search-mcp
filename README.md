<div align="center">

![web-search-mcp banner](./assets/banner.jpg)

# web-search-mcp

**4-Layer Hybrid Web Search & Page Extraction MCP Server (Stateless Streamable HTTP)**

**English** · [简体中文](./README_ZH.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-emerald.svg)](./LICENSE)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB.svg?logo=python&logoColor=white)](https://www.python.org/)
[![MCP Streamable HTTP](https://img.shields.io/badge/MCP-Streamable%20HTTP-6366F1.svg)](https://modelcontextprotocol.io/)
[![Docker Compose](https://img.shields.io/badge/Docker-Compose-2496ED.svg?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![Co-Created with Antigravity](https://img.shields.io/badge/Co--Created%20with-Antigravity%20%26%20Gemini-4285F4.svg?logo=googlegemini&logoColor=white)](#co-creation--credits)

*Built for **Claude Code** (Desktop & CLI) and MCP clients running non-Anthropic models through third-party gateways (such as DeepSeek, Qwen, or OpenCode Go). Replaces Anthropic's unavailable server-side `WebSearch` with a single self-hosted endpoint orchestrating 5 search backends and a 3-stage Markdown page fetcher.*

[Architecture](#4-layer-5-engine-architecture) · [MCP Tools](#exposed-mcp-tools) · [Quick Start](#quick-start-docker-compose) · [Claude Code Setup](#connecting-claude-code-desktop--cli) · [Troubleshooting](#troubleshooting)

</div>

---

## Why This Project?

When routing **Claude Code** through a third-party API gateway to models like DeepSeek, the built-in `WebSearch` tool breaks—because native `WebSearch` is an Anthropic **server-side tool** that third-party gateways and external models cannot execute.

`web-search-mcp` deploys a **stateless Streamable HTTP MCP server** on your VPS via Docker Compose, turning web search and webpage extraction into standard client-side MCP tool calls:

- **Single Unified Endpoint**: Configure just **1 remote MCP server** in your client. All outbound search traffic exits from your VPS—no local proxy juggling and no scattered API keys on your laptop.
- **Zero Session Drops**: Powered by `FastMCP(stateless_http=True)`, so laptop sleep/wake cycles and network transitions never trigger `Session not found` errors.
- **Anti-Filler Auto-Fallback**: Built-in bilingual (EN + CJK) token-overlap scoring and YouTube filler anomaly detection automatically escalate empty or low-relevance L1 results to the L2 Tavily fallback layer.
- **Multi-Key Rotation & Cooldown Pool**: Supports comma-separated key pools for both TinyFish and Tavily. Automatically cools down keys for 60s on HTTP `429` or 24h on `401/402/403`/quota errors while transparently failing over to healthy keys.
- **Unified Usage Logging & Security Hardening**: Logs every backend call to a standard CSV usage log; enforces Bearer Token auth, DNS rebinding host allowlists, and SSRF private-IP blocking on `web_fetch`.

---

## 4-Layer, 5-Engine Architecture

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

| Layer | Engine | Best For & Routing Behavior | Quota / Keys |
| :--- | :--- | :--- | :--- |
| **L1 Default Primary** | **TinyFish** + **Self-Hosted SearXNG** | Precise keyword queries (entities, errors, docs, EN/ZH) + batch page/X-tweet Markdown fetching (with JS rendering). Falls back seamlessly to private SearXNG when TinyFish hits soft rate limits or has no key configured. | TinyFish free tier: 30 searches/min, 150 fetches/min (multi-key ready); SearXNG: unlimited, no key needed |
| **L2 Exact Fallback** | **Tavily** (Multi-Key Pool) | Triggered automatically when L1 returns empty, errors out, or fails relevance/anti-filler checks; also available explicitly for dual-engine cross-verification. | Free tier: 1,000 credits/month per key; comma-separated rotation |
| **L3 Semantic & Graph** | **Exa** (`mcp.exa.ai/mcp`) | Semantic retrieval, vague recall, person/technology relationship graphs, and `web_fetch_exa` page extraction backup. | Built-in anonymous free tier; optional `EXA_API_KEY` for higher limits |
| **L4 Freshness & Synthesis** | **Parallel** (`search.parallel.ai/mcp`) | Breaking news, official primary sources, and multi-query synthesis. | Built-in anonymous free tier |
| **Last-Resort Fetch** | **Direct Fetch** (`httpx` + `trafilatura`) | Local Markdown extraction on the VPS if both TinyFish Fetch and Exa `web_fetch_exa` fail. | Free, no key required, SSRF-protected |

---

## Exposed MCP Tools

The interface is intentionally streamlined into **3 clean tools** to minimize tool-selection overhead for LLMs, paired with built-in MCP `instructions` encoding the routing matrix and 7 search quality guardrails (recency timestamp gate, constraint checklist, source-type matrix, confidence grading, dual-engine convergence, etc.):

| Tool | Key Parameters | Description |
| :--- | :--- | :--- |
| `web_search` | `query`, `engine="auto"\|"tinyfish"\|"searxng"\|"tavily"\|"exa"\|"parallel"`, `max_results`, `depth`, `topic`, `time_range`, `queries` | Default `auto` runs `TinyFish / SearXNG -> relevance check -> Tavily fallback`; any engine can also be targeted directly |
| `web_fetch` | `urls` (single URL or list of up to 5), `engine="auto"\|"tinyfish"\|"exa"\|"direct"`, `max_chars_per_url` | Batch-fetches webpages and X/Twitter full tweets as clean Markdown with character-budget truncation |
| `search_status` | *(none)* | Returns live health of all 5 backends, key pool status/cooldowns, cache hit rates, and today/month usage counts |

---

## Quick Start (Docker Compose)

### 1. Clone and Prepare Config Templates

```bash
git clone https://github.com/Lappio/web-search-mcp.git
cd web-search-mcp

cp .env.example .env
cp searxng/settings.yml.example searxng/settings.yml
chmod 600 .env
```

### 2. Generate Secrets & Configure `.env`

Generate strong random values for `MCP_AUTH_TOKEN` and `SEARXNG_SECRET_KEY`:

```bash
# Generate MCP Bearer Token
openssl rand -base64 32 | tr '+/' '-_' | tr -d '='

# Generate SearXNG Secret Key (put in both .env and searxng/settings.yml)
openssl rand -hex 32
```

Edit `.env` (**even without external API keys, the stack runs out of the box using self-hosted SearXNG + Exa/Parallel free tiers + local Trafilatura**):

```dotenv
MCP_AUTH_TOKEN=<generated-random-token>
SEARXNG_SECRET_KEY=<generated-64-char-hex>

# L1 Primary (comma-separated for multi-key rotation; free tier needs no credit card)
TINYFISH_API_KEYS=sk-tinyfish-key1,sk-tinyfish-key2

# L2 Fallback (comma-separated for multi-key rotation)
TAVILY_API_KEYS=tvly-key1,tvly-key2

# L3 / L4 Remote MCPs (leave blank to use official anonymous free tiers)
EXA_MCP_URL=https://mcp.exa.ai/mcp
EXA_API_KEY=
PARALLEL_MCP_URL=https://search.parallel.ai/mcp
PARALLEL_API_KEY=

# Allowed Host headers (add your Tailscale hostname or reverse proxy domain)
MCP_ALLOWED_HOSTS=your-vps.tailnet.ts.net,127.0.0.1,localhost
```

Also replace `secret_key` in `searxng/settings.yml` with your generated hex secret.

### 3. Start Services

```bash
mkdir -p data && sudo chown -R 10001:10001 data
docker compose up -d --build
docker compose ps
```

Verify the local health check:

```bash
curl -s http://127.0.0.1:8765/health
# Expected: {"status":"ok"}
```

### 4. Expose Over HTTPS (Recommended: Tailscale Serve)

Both containers bind strictly to `127.0.0.1` by default. The cleanest way to expose trusted HTTPS with zero public port exposure (and without conflicting with existing public `:443` services) is **Tailscale Serve**:

```bash
sudo tailscale serve --bg --https=8444 http://127.0.0.1:8765
tailscale serve status
```

*(You can also reverse-proxy `http://127.0.0.1:8765` via Caddy, Nginx, or Cloudflare Tunnel—just add your hostname to `MCP_ALLOWED_HOSTS` in `.env`.)*

---

## Connecting Claude Code (Desktop & CLI)

### 1. Register the Remote MCP Server

```bash
claude mcp add --scope user --transport http vps-search \
  https://your-vps.tailnet.ts.net:8444/mcp \
  --header "Authorization: Bearer <YOUR_MCP_AUTH_TOKEN>"
```

Or merge manually into `~/.claude.json`:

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

### 2. Disable Built-in `WebSearch` & Auto-Allow This MCP

Merge the following into `~/.claude/settings.json` (optionally add `"WebFetch"` to `deny` as well if you want all page & X-tweet fetches routed through your VPS):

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

Restart Claude Code and run `/mcp`—once `vps-search` shows as connected with `web_search`, `web_fetch`, and `search_status`, you are ready to go.

---

## Troubleshooting

- **Local proxy software (Clash / Surge / etc.) blocks Tailscale access**: Add `*.ts.net` and `100.64.0.0/10` to your proxy bypass/direct list, then verify `https://<your-vps>.ts.net:8444/health` returns `{"status":"ok"}` in your browser.
- **Model still prefers built-in `WebFetch`**: Set `"deny": ["WebSearch", "WebFetch"]` in `~/.claude/settings.json` so webpage and tweet extraction also go through `vps-search`.
- **Adding or rotating API keys**: Update `TINYFISH_API_KEYS` or `TAVILY_API_KEYS` in `.env` and run `docker compose up -d --force-recreate search-mcp`.

---

## Development & Testing

Run the full unit test suite inside the container (covering multi-key rotation, 429 cooldown failover, sliding-window rate limits, anti-filler detection, Tavily/SearXNG fallbacks, fetch cascading, and CSV usage logging):

```bash
docker exec search-mcp-server python3 -m pytest -v
```

### Project Structure

```text
web-search-mcp/
├── assets/
│   └── banner.jpg                  # Hero architecture banner
├── docker-compose.yml              # SearXNG + search-mcp orchestration
├── .env.example                    # Environment configuration template
├── searxng/
│   └── settings.yml.example        # Sanitized private SearXNG config template
├── data/
│   └── .gitkeep                    # Runtime CSV usage.log lives here (gitignored)
├── README.md                       # English documentation (homepage)
├── README_ZH.md                    # Chinese documentation
└── mcp_server/
    ├── Dockerfile
    ├── requirements.txt
    ├── app/
    │   ├── config.py               # Environment config loader
    │   ├── key_pool.py             # Multi-key rotation, cooldowns & sliding-window limits
    │   ├── cache.py                # In-memory TTL LRU cache
    │   ├── usage_log.py            # Thread-safe CSV usage logger & summaries
    │   ├── router.py               # 4-layer router, relevance checks & fetch cascade
    │   ├── server.py               # FastMCP Stateless HTTP, Bearer auth & instructions
    │   └── providers/
    │       ├── tinyfish.py         # TinyFish Search & Batch Fetch
    │       ├── searxng.py          # Local SearXNG JSON API client
    │       ├── tavily.py           # Tavily Search API with KeyPool rotation
    │       ├── remote_mcp.py       # Streamable HTTP proxy for Exa & Parallel MCPs
    │       └── direct_fetch.py     # Local httpx + Trafilatura with SSRF protection
    └── tests/
        └── test_core.py            # Core routing, pooling, fallback & logging tests
```

---

## Co-Creation & Credits

Co-designed, engineered, and documented by **[Lappio](https://github.com/Lappio)** and **Antigravity (Gemini)**:

- **Architecture, Multi-Engine Routing & Engineering**: Lappio & Antigravity (Gemini)
- **Upstream Search & Extraction Ecosystem**: [Model Context Protocol (MCP)](https://modelcontextprotocol.io/), [SearXNG](https://github.com/searxng/searxng), [TinyFish](https://www.tinyfish.ai/), [Tavily](https://tavily.com/), [Exa](https://exa.ai/), [Parallel](https://parallel.ai/), [Trafilatura](https://github.com/adbar/trafilatura)

---

## License

Released under the [MIT License](./LICENSE).
