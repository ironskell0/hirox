# Hirox

> Python-based multi-gateway AI agent foundation with an interactive terminal TUI, 44+ OpenAI-compatible & OAuth providers, local agentic tools, persistent memory with secret redaction, and built-in diagnostics.

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![Security Policy](https://img.shields.io/badge/security-policy-green.svg)](SECURITY.md)
[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](CONTRIBUTING.md)

<p align="center">
  <img src="assets/hirox-demo.gif" alt="Hirox CLI and TUI Demo" width="800" />
</p>

---

## Table of Contents

- [Why Hirox](#why-hirox)
- [Key Features](#key-features)
- [Architecture](#architecture)
- [Quick Start](#quick-start)
- [CLI Reference](#cli-reference)
- [Supported Providers (44+)](#supported-providers-44)
- [Gateways](#gateways)
- [Agentic Tools & Permission Modes](#agentic-tools--permission-modes)
- [Memory & Session Persistence](#memory--session-persistence)
- [Security](#security)
- [Project Structure](#project-structure)
- [Development & Testing](#development--testing)
- [Contributing](#contributing)
- [License](#license)

---

## Why Hirox

Most AI agent frameworks lock you into a single provider SDK or a single chat interface. **Hirox** provides a lightweight, dependency-minimal Python foundation (`click` + `rich` + standard library) that unifies:

- **One runtime, many gateways**: Serve the same agent across CLI, HTTP Webhook, Telegram, Discord, Slack, WhatsApp, and Matrix.
- **One catalog, 44+ providers**: Switch seamlessly between cloud APIs, PKCE OAuth flows, and local inference servers (Ollama, LM Studio, vLLM, Jan, LocalAI).
- **Safe local execution**: Built-in permission modes (`read_only`, `ask`, `full_access`) and automatic secret redaction before writing to persistent memory.

---

## Key Features

- **Interactive Chat TUI (`hirox chat`)**: Rich terminal interface with slash commands, session history, live tool execution, and provider/model switching.
- **Interactive Config TUI (`hirox config`)**: Browse and configure providers, models, API keys, OAuth logins, and gateways without hand-editing JSON.
- **PKCE OAuth 2.0 Support**: Built-in local callback server and token refresh for `openai_codex_oauth`, `antigravity_oauth`, `gemini_oauth`, and `grok_oauth`.
- **Multi-Gateway Runtime (`hirox start`)**: Coordinates gateway lifecycles, health snapshots, and connected client tracking.
- **Environment Diagnostics (`hirox doctor`)**: Checks Python version, config validity, provider readiness, and gateway status (supports `--json` for automation).
- **Persistent Memory & Sessions**: Stores long-term context in `~/.hirox/` with automatic redaction of API keys, private keys, and tokens.
- **Streaming Responses**: Token-by-token SSE streaming with a live preview in the chat TUI (automatic fallback for providers without streaming).
- **Scheduled Tasks**: Cron-style jobs (`hirox schedule`, or just ask the agent) that run a prompt and deliver the result to Telegram, Discord, Slack and other gateways.
- **MCP Client**: Connect any stdio [Model Context Protocol](https://modelcontextprotocol.io) server; its tools appear to the agent as `mcp__<server>__<tool>`.
- **Long-Term Recall**: SQLite FTS5 index over past conversations, searchable by the agent (`memory_search`), `/recall` and `hirox recall`.
- **Sub-Agents**: `spawn_subagent` delegates self-contained tasks to a fresh-context agent, keeping the main context small.
- **Images, Documents & Voice**: Telegram/Discord/Matrix/Signal/webhook/TUI attachments are passed to vision models; text/PDF files are extracted and voice notes transcribed.
- **Usage & Budgets**: Per-day, per-model token and cost tracking (`hirox usage`) with daily token/cost limits that warn and then stop the agent.
- **Per-Sender Roles & Sessions**: Each gateway sender gets their own persistent conversation and can be assigned `read_only`, `ask` or `full_access`.

---

## Fallback, Summaries, Voice & Termux

```bash
# Try these (provider:model) in order when the active provider errors or hits its quota
hirox config set agent.fallback_providers "groq:llama-3.3-70b-versatile,openrouter:openai/gpt-4o-mini"

# Voice replies on Telegram, Discord, Matrix, Signal and webhook (needs a provider with an OpenAI-compatible /audio/speech endpoint)
hirox config set agent.tts_model tts-1
hirox config set agent.tts_mode voice      # voice = answer voice with voice, always, off

# Termux: start at boot (Termux:Boot app); notifications need the Termux:API app
hirox termux install-boot
```

- Old turns are summarized instead of dropped (`agent.summarize_history`, default on; costs an extra LLM call now and then).
- On Termux, `hirox start` takes a wake lock and scheduled tasks post a notification when they finish.
- Fallback providers receive the same conversation, so list only providers you trust with it.

---

## Architecture

```text
                  +-----------------------------------+
                  |         Gateways (7)              |
                  | CLI | Webhook | Telegram | Discord|
                  | Slack | WhatsApp | Matrix         |
                  +-----------------+-----------------+
                                    |
                                    v
                  +-----------------------------------+
                  |          HiroxRuntime             |
                  |  - GatewayRegistry & Health       |
                  |  - Dynamic System Prompt Builder  |
                  |  - Session & Memory Persistence   |
                  +--------+-----------------+--------+
                           |                 |
                           v                 v
        +------------------------+   +------------------------+
        |   Provider Catalog     |   |   Agentic Tool Engine  |
        |  - 44+ OpenAI-Compat   |   |  - read_only / ask /   |
        |  - PKCE OAuth 2.0      |   |    full_access modes   |
        |  - Local (Ollama/vLLM) |   |  - list/read/write/sh  |
        +------------------------+   +------------------------+
```

---

## Quick Start

**Prerequisites**: Python 3.11 or higher.

### 1. Clone and Install

```bash
git clone https://github.com/ironskell0/hirox.git
cd hirox
pip install -e .
```

### 2. Initialize Configuration & Run Diagnostics

```bash
hirox config init
hirox doctor
```

### 3. Configure a Provider

Set an API key via environment variable or launch the interactive Config TUI:

```bash
export OPENAI_API_KEY="your-api-key"
# or open the interactive Config TUI:
hirox config
```

### 4. Start Chatting or Run Gateways

```bash
# Launch interactive terminal chat
hirox chat

# Or start the multi-gateway runtime (dry-run first to inspect)
hirox start --dry-run
hirox start
```

---

## CLI Reference

| Command | Description | Key Options |
| --- | --- | --- |
| `hirox start` | Start the Hirox agent runtime and enabled gateways | `-g, --gateway`, `--port`, `--dry-run` |
| `hirox chat` | Start an interactive chat session | `-g, --gateway`, `--tui / --no-tui` |
| `hirox config` | Open the interactive Config TUI (default) | Subcommands: `tui`, `init`, `show`, `get`, `set`, `path` |
| `hirox doctor` | Run environment, config, and gateway diagnostics | `--json` |
| `hirox schedule` | Manage cron-style scheduled agent tasks | `add`, `list`, `remove`, `enable`, `disable`, `run` |
| `hirox usage` | Token usage & cost per day/model, budget state | `--days`, `--json` |
| `hirox recall QUERY` | Search past conversations | `--limit`, `--reindex` |
| `hirox mcp list` | Start configured MCP servers and list their tools | |
| `hirox skill` | Install/list/remove skills (`SKILL.md` folders) | `install <folder|git-url>`, `list`, `remove` |
| `hirox roles` | Per-sender permission roles on gateways | `list`, `set`, `remove` |

### Config Subcommands

```bash
hirox config path                  # Print active config file path (~/.hirox/config.json)
hirox config init [--force]        # Create default configuration
hirox config show                  # Print effective JSON configuration
hirox config get runtime.port      # Read a dotted config key
hirox config set runtime.port 9000 # Update a dotted config key
```

---

## Supported Providers (44+)

Hirox includes a built-in catalog of OpenAI-compatible, OAuth, and local providers:

| Category | Providers |
| --- | --- |
| **Major Cloud** | OpenAI, Anthropic (Compat), Google Gemini, xAI (Grok), Mistral AI, Cohere (Compat), Perplexity |
| **OAuth 2.0 (PKCE)** | OpenAI Codex OAuth, Gemini OAuth, Antigravity OAuth, Grok Bot OAuth |
| **Inference & Routers** | OpenRouter, Groq, DeepSeek, Together AI, Fireworks AI, Cerebras, SambaNova, DeepInfra, Hugging Face, NVIDIA NIM, GitHub Models, Azure OpenAI, Cloudflare Workers AI, Replicate, Novita AI, Hyperbolic, Nebius, Featherless, Chutes, Venice, SiliconFlow, Poe |
| **Asia-Pacific Models** | Moonshot AI (Kimi), Zhipu AI (GLM), Alibaba Qwen (DashScope), 01.AI (Yi), MiniMax, StepFun |
| **Local Runtimes** | Ollama, LM Studio, vLLM, Jan, LocalAI |

---

## Gateways

Hirox routes messages from multiple channels into `HiroxRuntime`:

- **CLI** (`cli`): Interactive terminal chat and plain-text fallback.
- **Webhook** (`webhook`): Built-in HTTP server (`ThreadingHTTPServer`) with live health snapshot and client tracking.
- **Messaging Platforms**: Telegram, Discord, Slack, WhatsApp, and Matrix adapters managed through `GatewayRegistry`.

---

## Agentic Tools & Permission Modes

Hirox exposes local workspace tools (`list_dir`, `read_file`, `write_file`, `run_command`, and more) governed by three explicit permission modes:

| Mode | Behavior |
| --- | --- |
| `read_only` | Browse directories and read files only; no writes or shell execution. |
| `ask` | Read freely; prompts for confirmation before writing files or running commands. |
| `full_access` | Unrestricted command and file execution (use with caution). |

Outbound tools (`gateway_send`, `discord_send`, `schedule_task`) and MCP tools follow the same rules: blocked in `read_only`, confirmed in `ask`.

### Scheduled Tasks

```bash
hirox schedule add "0 9 * * 1-5" "Summarize today's calendar and open GitHub issues" -g telegram
hirox schedule list
hirox schedule run <id>      # run now
```

Tasks fire while `hirox start` is running (cron fields in local time; `@hourly`, `@daily`, `@weekly` also work).
They run unattended with `read_only` tools and the result is sent to the paired user of the gateway (or `--target`).
The agent can also create them itself via `schedule_task` ("every morning at 9 send me a summary").

### MCP Servers

```json
"mcp_servers": {
  "filesystem": {
    "command": "npx",
    "args": ["-y", "@modelcontextprotocol/server-filesystem", "/home/me/notes"],
    "read_only_safe": true,
    "allowed_tools": ["read_file", "list_directory"]
  }
}
```

`read_only_safe: true` allows the server's tools in `read_only` mode; `allowed_tools` limits which tools are exposed. MCP output is treated as untrusted content.

### Sub-Agents

`spawn_subagent(task, context)` runs a fresh-context agent with the caller's permission mode (it cannot spawn further sub-agents or message users). Set `agent.subagent_model` to use a cheaper model for sub-tasks.

### Attachments

- **TUI**: `/attach ./diagram.png`, then type your question.
- **Telegram**: send a photo, document or voice note (paired senders only; 10 MB per file).
- **Discord / Matrix / Signal**: voice messages and files are accepted from paired senders; voice replies arrive as native voice messages (Discord voice message, Matrix `m.audio` voice, Signal attachment). Signal reads files signal-cli saved (override with `attachments_dir`).
- **Webhook**: when the request has an audio attachment (or `tts_mode` is `always`), the JSON response also has `voice_reply: {name, mime, data_base64}`.
- **Webhook**: `{"message": "...", "attachments": [{"name": "a.png", "mime": "image/png", "data_base64": "..."}]}` (raise `max_body_bytes` on the webhook gateway for large files).
- Voice notes are transcribed when `agent.transcription_model` is set (e.g. `whisper-1`); PDFs need `pdftotext`.

### Usage & Budgets

```json
"agent": { "budget": { "daily_token_limit": 2000000, "daily_cost_limit_usd": 5, "warn_ratio": 0.8 } },
"pricing": { "gpt-4o-mini": { "input_per_mtok": 0.15, "output_per_mtok": 0.6 } }
```

`0` means unlimited. Costs are only computed for models listed in `pricing` (fill in your provider's current prices).

### Per-Sender Roles

```bash
hirox roles set telegram 123456789 full_access   # owner
hirox roles set telegram 987654321 ask           # friend: ask-mode tools are denied remotely
```

A gateway-wide `full_access` is still clamped to `read_only`; only senders explicitly listed in `sender_roles` can get more.
Each sender has an isolated, persistent conversation (`runtime.gateway_history_messages`, default 20), and `memory_search` from a gateway only sees that sender's own history.

---

## Memory & Session Persistence

- **Home Directory**: Stored under `~/.hirox/` (override with `HIROX_HOME`).
- **Sessions**: Saved in `~/.hirox/sessions/` with automatic session titles and message history.
- **Recall Index**: `~/.hirox/recall.db` (SQLite FTS5) indexes user/assistant messages, with secrets redacted, for `memory_search`.
- **Memory**: Persistent `MEMORY.md`-style context injected into the dynamic system prompt alongside live runtime metadata (OS, architecture, working directory, permission mode).
- **Secret Redaction**: Before persisting `<memory_write>` entries, Hirox automatically redacts private keys (`-----BEGIN ... PRIVATE KEY-----`), SSH keys, API tokens (`sk-...`, `AIza...`, `ghp_...`, `xox...`), and `password=` / `api_key=` assignments.

---

## Security

Security is a first-class priority in Hirox. Please read [SECURITY.md](SECURITY.md) for:

- Private vulnerability reporting via GitHub Security Advisories
- Credential and OAuth token storage guidelines
- Built-in memory secret redaction details
- Safe gateway binding practices

---

## Project Structure

```text
hirox/
├── assets/
│   └── hirox-demo.gif       # Animated CLI & TUI demo
├── src/hirox/
│   ├── __init__.py          # Package metadata & version
│   ├── __main__.py          # `python -m hirox` entrypoint
│   ├── agent_loop.py        # Shared tool-calling loop & sub-agents
│   ├── attachments.py       # Image/document/voice attachment handling
│   ├── cli.py               # Click CLI commands (start, chat, config, doctor, schedule, usage, recall, mcp, roles)
│   ├── config.py            # Config loading, saving, dotted key access
│   ├── config_tui.py        # Interactive configuration TUI
│   ├── doctor.py            # Environment & gateway diagnostics
│   ├── gateway.py           # Multi-gateway implementations & registry
│   ├── i18n.py              # Localization helpers
│   ├── mcp_client.py        # MCP stdio client & tool manager
│   ├── memory.py            # Persistent memory & secret redaction
│   ├── oauth.py             # PKCE OAuth 2.0 flow & token refresh
│   ├── providers.py         # 44+ provider catalog & chat client (streaming)
│   ├── recall.py            # Long-term conversation search (SQLite FTS5)
│   ├── runtime.py           # Core HiroxRuntime coordinator (roles, per-sender sessions)
│   ├── scheduler.py         # Cron parser & scheduled task runner
│   ├── sessions.py          # Persistent chat session management
│   ├── tools.py             # Agentic tools & permission enforcement
│   ├── tui.py               # Interactive chat TUI
│   └── usage.py             # Token/cost tracking & daily budgets
├── tests/
│   ├── test_cli.py          # CLI, config, provider, memory & tool tests
│   ├── test_security.py     # Security & permission tests
│   ├── test_features.py     # Streaming, scheduler, MCP, recall, sub-agent, attachment, budget & role tests
│   └── fake_mcp_server.py   # Minimal MCP server used by tests
├── CONTRIBUTING.md
├── LICENSE
├── pyproject.toml
├── README.md
└── SECURITY.md
```

---

## Development & Testing

```bash
pip install -e .
pip install pytest
pytest -q
```

---

## Contributing

Contributions are welcome! Please read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a Pull Request.

---

## License

MIT © [ironskell0](https://github.com/ironskell0) — see [LICENSE](LICENSE) for details.
