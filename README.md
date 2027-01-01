# 🧠 Mecris — Personal LLM Accountability System

> "A containerized mind palace for living deliberately, acting efficiently, and getting the damn goals done."

## What This Is

Mecris is a **persistent cognitive agent system** that extends an AI narrator's thread beyond single sessions. It helps maintain focus, track progress, and provide strategic insight by integrating with your personal data sources: Beeminder goals, walks, language reviews, and LLM spend.

**This is not a chatbot.** This is a delegation system that helps you stay accountable to your goals and use your time intentionally.

**Current version:** v0.3.5 (2027-01-01). See [CHANGELOG.md](CHANGELOG.md) and [ROADMAP.md](ROADMAP.md).

## Quick Start

> **New to Mecris? No `.env` yet?** Start with the from-zero guide:
> [docs/GETTING_STARTED.md](docs/GETTING_STARTED.md) — database setup, minimal
> configuration, and your first working narrator in ~10 minutes.

### ☁️ Standard Setup (Claude Code, Gemini CLI)
For per-agent setup details, see [docs/SETUP_GUIDE.md](docs/SETUP_GUIDE.md).

```bash
# 1. Install dependencies, then authenticate
uv sync           # creates/synchronizes .venv
bin/mecris login  # PocketID sign-in (PKCE)

# 2. Configure environment
cp .env.example .env   # then set NEON_DB_URL, BEEMINDER_USERNAME, BEEMINDER_AUTH_TOKEN, ...
```

The MCP server is not launched by hand. Your agent starts it from [.mcp.json](.mcp.json) (Claude Code) or `.gemini/settings.json` (Gemini CLI) with `uv run --project . mcp_server.py --stdio`. Both files hold absolute paths; change them to match your checkout.

While the server runs, it also serves a local HTTP bridge on loopback:

```bash
curl http://127.0.0.1:8080/health
```

### 🎯 Using Pi (Open-Source Agent)
The **Pi coding agent** drives Mecris through a TypeScript extension. Bring your own model (Copilot, Groq, Anthropic, Google, local Ollama).

```bash
# One-time setup
cd .pi/extensions/mecris && npm install && cd ../../..

# Launch Pi with the Mecris bridge
pi  # Or: pi --provider groq --model llama-3.1-70b-versatile

# In Pi:
/status          # deterministic five-line report; no model tokens
/mecris          # richer model-interpreted status
```

See [docs/PI_MECRIS_GUIDE.md](docs/PI_MECRIS_GUIDE.md) for configuration, lazy-loading, and troubleshooting.

### 🚀 Local-First (Ollama)
A minimal harness for fast local inference on **Ollama (Gemma 4)**, with under 1.5k tokens of context overhead.

```bash
PYTHONPATH=. .venv/bin/python3 py_harness/main.py
```

## Architecture Overview

Mecris is a **cloud-coordinated, local-first** accountability system. The local MCP server keeps a direct line to the database and survives a total loss of the cloud API.

```text
                  ┌────────────────────────────────┐
                  │         NEON POSTGRES          │
                  │        (central state)         │
                  └───────┬─────────────────┬──────┘
              cloud path  │                 │  local path
┌─────────────────────────┴──────┐  ┌───────┴────────────────────────┐
│           CLOUD HUB            │  │      LOCAL MCP (primary)       │
│ Spin sync-service (Rust/WASM)  │  │      Python mcp_server.py      │
│      on Akamai Functions       │  │     + scheduler, 45 tools      │
└───────┬─────────────────┬──────┘  └───────┬─────────────────┬──────┘
        │                 │                 │                 │
┌───────┴──────┐  ┌───────┴──────┐  ┌───────┴──────┐  ┌───────┴──────┐
│ ANDROID APP  │  │     WEB      │  │    AGENTS    │  │ HUMAN / CLI  │
│Health Connect│  │    React     │  │Claude, Gemini│  │  bin/mecris  │
│  local nags  │  │  dashboard   │  │  Pi, Ollama  │  │ pulse, ghost │
└──────────────┘  └──────────────┘  └──────────────┘  └──────────────┘
```

An interactive C4 version of this picture (context, containers, components) is in [.alcove/c4/index.html](.alcove/c4/index.html); open the file in a browser. The longer, more colorful account is [ARCHITECTURE.md](ARCHITECTURE.md).

### Core Components

*   **The Hubs**: two logic centers over one database (Neon Postgres).
    *   **Local MCP (primary)**: `mcp_server.py`, a Python server your agent starts over stdio. It reads Beeminder, Obsidian and the spend trackers, runs the scheduler, and is the main interface for humans and narrators.
    *   **Cloud Hub (mobile and failover)**: `mecris-go-spin/sync-service`, Rust compiled to WASM on Spin, deployed to **Akamai Functions**. It serves the phone and the web dashboard, and runs the cron-driven reminder gates and language sync. Fermyon Cloud is retired (see [knowledge/decisions/2026-06-cloud-easing.md](knowledge/decisions/2026-06-cloud-easing.md)).
*   **The Clients**:
    *   **Android app** (`mecris-go-project/`): Kotlin and Compose. Reads Health Connect, nags locally, and sends heartbeats and walks to the cloud hub. "Go" means on the go; nothing here is written in Go.
    *   **Web dashboard** (`web/`): React and Vite, reading the cloud hub.
    *   **Agents**: Claude, Gemini, Pi and Ollama narrators that read the state and guide the human.
    *   **CLI** (`bin/mecris`, `cli/`, `ghost/`): login, a terminal pulse, and the presence lock.
*   **The Contracts** ([contracts/](contracts/README.md)): JSON truth tables that the Python, Rust and Kotlin tests all read in place, so every arm gives the same answer.
*   **Automation**: Akamai cron jobs call the cloud hub's internal routes; GitHub Actions run CI, releases, the blog, and `mecris-bot` sessions.

## Agent Harnesses

Mecris can be driven by several agent harnesses, each with different tradeoffs.

| Harness | Model Backend | Local-First? | Tools in context | Config / Docs |
|---|---|---|---|---|
| **Pi** (TypeScript extension) | Any (Copilot, Groq, Anthropic, Google, local) | Optional | `get_narrator_context` plus a loader for the rest | [docs/PI_MECRIS_GUIDE.md](docs/PI_MECRIS_GUIDE.md) |
| **Claude Code** | Claude models | No | All 45 | [.mcp.json](.mcp.json), [CLAUDE_CODE_INTEGRATION.md](CLAUDE_CODE_INTEGRATION.md) |
| **Gemini CLI** | Gemini models | No | All 45 | `.gemini/settings.json`, [docs/SETUP_GUIDE.md](docs/SETUP_GUIDE.md) |
| **py_harness** | Ollama (Gemma 4) | Yes | Minimal (~1.5k tokens) | [py_harness/main.py](py_harness/main.py) |

- **Local and fast?** Use `py_harness`.
- **Multi-model and vendor-agnostic?** Use **Pi**.
- **Specific vendor?** Use Claude Code or Gemini CLI.

See [docs/PI_HARNESS_ROADMAP.md](docs/PI_HARNESS_ROADMAP.md) for the parity matrix.

## The MCP Server

`mcp_server.py` exposes **45 MCP tools**. The main groups:

- **Strategic Context**: `get_narrator_context`, `get_coaching_insight`
- **Goal Mastery**: `get_beeminder_status`, `trigger_language_sync`, `get_language_velocity_stats`
- **Physical Accountability**: `get_daily_activity`, `get_weather_report`
- **Financial Stewardship**: `get_budget_status`, `get_unified_cost_status`, `get_claude_plan_status`, `get_helix_balance_status`, `get_groq_status`, and the `budget_governor_*` tools
- **System Health**: `get_system_health`, `get_scheduler_queue`, `trigger_reminder_check`
- **Daily Progress**: `get_daily_aggregate_status` (The Majesty Cake 🍰)
- **Knowledge**: `ask_mecris`, `search_bookmarks`
- **Your Data**: `export_user_data`, `delete_user_data`

**Entry points:**
- `mcp_server.py --stdio`: MCP over stdio, plus the scheduler and the HTTP bridge. Used by Claude Code and Gemini CLI.
- `house_mcp.py`: five read-only readings over MCP (usage, Groq, Claude plan, system health), over stdio or with `--http PORT`. For a chat that should look and not touch.
- `mcp_stdio_server.py`: the stdio entry point that Pi and `py_harness` launch.

**HTTP bridge** (loopback only, port 8080; `MECRIS_BRIDGE_HOST` changes the interface). It mirrors part of the cloud hub's API so clients can use either hub:
- `GET /health` - service health and dependency status
- `GET /narrator/context` - unified context for the narrator
- `GET /beeminder/status` - goal portfolio with risk assessment
- `GET /budget`, `GET /budget/status` - budget status
- `GET /aggregate-status`, `GET /languages`, `GET /profile`
- `POST /walks`, `POST /heartbeat`

### Data Source Integrations

- **Beeminder**: live goals, risk classification (CRITICAL/WARNING/CAUTION/SAFE), emergency detection, and odometer goals for spend.
- **Neon (Postgres)**: all persistent state, with multi-tenant isolation. PII is encrypted with AES-256-GCM.
- **Clozemaster**: review counts, synced to Beeminder (the Review Pump).
- **LLM spend**: Claude plan readings, the Groq odometer, OpenRouter, and the Helix wallet. See Budget Management below.
- **Twilio WhatsApp**: template messages for walk reminders. **Switched off** since Meta disabled the WhatsApp business account on 2026-11-14; see Current State.
- **Obsidian**: reads notes from your vault through a local MCP server.
- **OpenWeather**: weather for walk heuristics.

## Current State

- **v0.3.5** is tagged, with Android versionCode 46 (AGP 9.5.3), the Spin API on Akamai, and the Python MCP servers.
- **Reminders come from the phone.** The cloud reminder gates were rebuilt in v0.3.0, but WhatsApp is off: Meta disabled the business account on 2026-11-14, the `trigger-reminders` cron job was removed, and local delivery is set to the console (`REMINDER_DELIVERY_METHOD=console`). The story is in the [2026-11-15 blog post](blog/2026-11-15-the-gates-behind-the-door.md); the plan for new templates is [docs/WALK_REMINDERS.md](docs/WALK_REMINDERS.md) and [#363](https://github.com/kingdonb/mecris/issues/363).
- **The cloud owns periodic language sync** (`failover-sync`).
- **Budget**: Claude runs on a subscription; Helix, Groq and OpenRouter spend are tracked separately.
- **Coordination**: leader election across instances through the `scheduler_election` table.

**Next priorities** are in [ROADMAP.md](ROADMAP.md) and epic [#360](https://github.com/kingdonb/mecris/issues/360): truthful status first, then tidying, then building (nag timing, WhatsApp templates, a morning briefing, splitting `mcp_server.py`).

## Design Principles

1. **Read Before Writing**: No hallucinations, context window is sacred
2. **Budget Conscious**: Every token costs money
3. **Warning System**: Professional doomsaying for deadline risks
4. **Memory Persistence**: Leave breadcrumbs for future sessions
5. **Strategic Focus**: Insight and path illumination, not just task completion

## Project Structure

```text
mecris/
├── mcp_server.py          # Python MCP server: tools, HTTP bridge, scheduler
├── mcp_stdio_server.py    # stdio entry point used by Pi and py_harness
├── scheduler.py           # APScheduler jobs and leader election
├── services/              # coaching, reminders, budget governor, auth, encryption, RAG
├── *_client.py, *_tracker.py   # Beeminder, Obsidian, usage and spend trackers
├── cli/, bin/mecris       # CLI: login and terminal pulse
├── ghost/                 # presence lock and archivist
├── py_harness/            # minimal Ollama harness
├── .pi/extensions/mecris/ # Pi extension (TypeScript)
├── mecris-go-spin/        # Spin components; sync-service is the cloud hub
├── mecris-go-project/     # Android app (Kotlin)
├── web/                   # React dashboard
├── contracts/             # shared JSON truth tables for every arm
├── scripts/               # migrations, deploy checks, cron setup, scrapers
├── tests/                 # pytest suite
├── docs/                  # guides and specs
├── knowledge/             # architecture notes, decisions, runbooks
├── blog/                  # posts, built to GitHub Pages
└── attic/                 # archived one-offs and old plans
```

## Testing

```bash
make test          # Python (pytest) and Rust
make test-python   # PYTHONPATH=. .venv/bin/pytest
cd web && npm test # dashboard (vitest)
```

See [docs/TESTING_GUIDE.md](docs/TESTING_GUIDE.md). You can also call any MCP tool from your agent, for example `get_narrator_context`.

## Configuration

[.env.example](.env.example) lists every variable with comments. The ones most setups need:

```bash
# Database
NEON_DB_URL=postgres://...

# Beeminder
BEEMINDER_USERNAME=your_username
BEEMINDER_AUTH_TOKEN=your_token

# Sign-in (PocketID OIDC)
POCKET_ID_CLIENT_ID=your_client_id

# Reminders
REMINDER_DELIVERY_METHOD=console   # or whatsapp, with the TWILIO_* variables set

# Optional
OBSIDIAN_VAULT_PATH=/path/to/vault
MECRIS_BRIDGE_HOST=127.0.0.1       # HTTP bridge interface (loopback by default)
LOG_LEVEL=INFO
```

## Budget Management

### Claude: Ultra plan (subscription, to about 2027-05-13)
Claude work runs on the Ultra plan, a subscription grant that started 2026-11-13. It is not a prepaid API balance, so there is no dollar figure to burn down. **Usage credits stay off.**

From v0.3.0 (#345) the budget follows the subscription:
- **GOOD** while the grant runs, **ENDING** within 14 days of its end date, **ENDED** after it; a `retired` source raises no alerts.
- The narrator shows one phrase, for example `Claude: Ultra until 2027-05-13, available (3% weekly, resets Mon 4:00 AM)`, and no `update_budget` nag while the grant is live.
- Plan usage comes from readings: record one with the `record_claude_plan_usage` tool and read it with `get_claude_plan_status`. A reading older than 24 hours shows as unknown. See [docs/CLAUDE_PLAN_USAGE.md](docs/CLAUDE_PLAN_USAGE.md).
- The phone shows a Claude plan card; the web keeps the virtual budget odometer.

Switching the budget row to the subscription is one `update_budget` call with `source_type`, `plan`, `period_start` and `period_end`, made by the owner after the v0.3.0 migration. The plan's price is not hard-coded.

### Other spend
- **Helix wallet**: see [docs/HELIX_BALANCE_SYNC.md](docs/HELIX_BALANCE_SYNC.md). On `main` (not yet released), the budget row can instead follow the Helix monthly grant (`source_type` `helix_grant`), and the daily allowance steers toward a monthly spend target; see the Unreleased section of [CHANGELOG.md](CHANGELOG.md).
- **Groq**: an odometer of monthly spend (`record_groq_reading`, `get_groq_status`).
- **Budget governor**: per-provider spend caps; see [docs/BUDGET_GOVERNOR_GUIDANCE.md](docs/BUDGET_GOVERNOR_GUIDANCE.md).

## Documentation

- **[docs/HOW_MECRIS_WORKS.md](docs/HOW_MECRIS_WORKS.md)** - the system guide: architecture, the two budget governors, the odometer pattern, and the Beeminder boundary
- **[ARCHITECTURE.md](ARCHITECTURE.md)** - the architecture, told as legend
- **[ROADMAP.md](ROADMAP.md)** and **[CHANGELOG.md](CHANGELOG.md)** - the one current plan, and what shipped
- **[docs/RELEASE_PROCESS.md](docs/RELEASE_PROCESS.md)** - how releases are cut, deployed and verified
- **[docs/HELIX_BALANCE_SYNC.md](docs/HELIX_BALANCE_SYNC.md)** - Helix billing to the `helix-ml` odometer
- **[contracts/README.md](contracts/README.md)** - the shared truth tables and who owns each
- **[knowledge/](knowledge/index.md)** - architecture notes, decisions and runbooks
- **[CLAUDE.md](CLAUDE.md)**, **[CLAUDE_CODE_INTEGRATION.md](CLAUDE_CODE_INTEGRATION.md)** - narrator instructions and Claude Code setup
- **[Blog](https://kingdonb.github.io/mecris/)** - release stories and postmortems

## Support

- Run `get_system_health` from your agent, or `curl http://127.0.0.1:8080/health`.
- See [docs/TROUBLESHOOTING_GUIDE.md](docs/TROUBLESHOOTING_GUIDE.md).
- Open an issue at [kingdonb/mecris](https://github.com/kingdonb/mecris/issues).
