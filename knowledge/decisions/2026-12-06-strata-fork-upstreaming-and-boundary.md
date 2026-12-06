---
type: Decision
title: "Proposed: Strata Fork Boundary, Desktop Exclusion, and Curated Upstreaming"
description: "Proposed strategy restricting kingdonb/Strata work and selective upstream PRs to the headless Python server/CLI layer (terminal/), avoiding Desktop app/host UI merge tax while staging three high-leverage upstream contributions."
generated: { by: agent/antigravity, at: "2026-12-06T16:41:15Z" }
status: draft
stale_after: 2027-03-06
sources:
  - resource: blog/2026-12-04-the-server-runs-the-tools.md
  - resource: https://github.com/kingdonb/Strata/blob/main/docs/FORK.md
  - resource: https://github.com/kingdonb/Strata/blob/main/docs/MCP_NEW_MODEL.md
  - resource: https://github.com/kingdonb/Strata/releases/tag/v0.2.26-mbp.rtx.1
---

# Proposed: Strata Fork Boundary, Desktop Exclusion, and Curated Upstreaming

**Decision Status:** `Proposed` (recorded 2026-12-06; pending operator approval)

## Context

`kingdonb/Strata/docs/FORK.md` currently carries a standing owner decision (`2026-11-14`) stating that nothing from the fork is offered upstream. Reviewing the `v0.2.26...HEAD` diff alongside the `MCP_NEW_MODEL.md` onboarding workflow revealed two facts:

1. Several headless Python additions in `kingdonb/Strata` solve general problems cleanly and have strong standalone test coverage.
2. Strata is split into **three** layers, not two:
   - **`terminal/serve/` + `terminal/tools/` (Headless Python Engine Server & CLI):** Runs the C++ engine, `McpHub`, `/v1/chat/completions`, and `strata_mcp.py`. Both `strata launch` and the packaged Desktop app (`app/host/server/native-control.mjs`) delegate to this layer.
   - **`terminal/serve/web/` (Built-in Web Harness UI):** Minimal diagnostic single-page UI; dead-end for rich product UX.
   - **`app/host/` + `app/desktop/` (Desktop App — Node 24 + React 19 + Tauri):** Separate agent runtime (`app/host/server/agent/`), separate `Settings -> Tools` store (`tools-settings.mjs`), 11 locale files, and strict UI gatekeepers (`audit-ui.mjs`, `contrast.mjs`, `measure.mjs`, `luminance.mjs`, `motionbudget.mjs`). The fork has neither tested nor packaged the Desktop app.

## Cost & Testing Imputation: `terminal/` Only vs. Dual Pathway (`terminal/` + `app/host/`)

| Cost Bucket | Headless Python Only (`terminal/`) | Dual Pathway (`terminal/` + `app/host/`) |
| --- | --- | --- |
| **CI / Runner Compute** | `$0` (public repo); `py-serve` + `py-tools` finish in ~1–2 min with stdlib + `pytest` | `$0` direct runner fee, **+10–15 min wall time** per run (`host-typecheck`, `host-test`, `host-build`, `snapshot`), requires Node `>= 24.12` + Vite + Playwright |
| **UI & Locale Gates** | None | `npm run check` enforces layout, contrast, luminance, and motion budgets plus **11 locale JSONs** (`de`, `en`, `es`, `fr`, `he`, `ja`, `ko`, `pt`, `ru`, `zh`) per UI string |
| **Agent Build Spend (Claude Ultra / Helix)** | **1x** (~1–2 focused sessions against `MockEngine`) | **2.5x–3x token burn** per feature (parallel `.mjs` + `.tsx` + snapshot + UI audit remediation) |
| **Recurring Merge Tax** | Near zero (`remote.py` is standalone; `mcp.py` is `+69/-8`) | **~1 Opus session per upstream drop** (~`$5–$12` API equivalent or weekly Claude Ultra quota) resolving `app/host/` conflicts |
| **End-to-End Verification** | SSH to `chudmax` (`curl` + `pytest`) | Rust/Tauri builds, Tauri updater signing keys, Playwright `harness-mcp-session.mjs`, and overnight 18 GB wired-RAM M2 sessions |

Where `app/host/server/native-control.mjs` shells out to `tools/strata_mcp.py` and edits `strata-<model>.json`, headless fixes in `terminal/` automatically benefit Desktop's native model runner at **zero** `app/host/` implementation or maintenance cost.

---

## Recommendations (All `Proposed`)

### 1. Boundary Rule: Headless Python Server & CLI Only — **Status: Proposed**
- Put **zero** new UX features into `terminal/serve/web/app.js` and **zero** new features into `app/host/`.
- Implement all fork and upstream-candidate capabilities strictly as headless protocol, config, or CLI primitives inside `terminal/`, tested via `pytest` and `MockEngine`.

### 2. Fork Hygiene: Shed Untested `app/host/` Patches from `kingdonb/Strata` — **Status: Proposed**
- Currently **36 of ~120 modified/added files** in `kingdonb/Strata` (`v0.2.26...HEAD`) sit inside `app/host/` (including 11 locale files for `s9900`–`s9904`, `tool-run.mjs`, `strata-gate.mjs`, and `ContextPanel.tsx`), driving the majority of merge conflicts on `0.2.24` and `0.2.26` even though `-mbp.rtx.N` releases ship only `linux-x86_64` and `macos-arm64` Terminal (`Control`) packages.
- Unless Desktop becomes an active daily driver, revert `app/host/` in `kingdonb/Strata` to pristine upstream to eliminate recurring merge-tax sessions with zero impact on deployed Terminal hosts (`mbp` and `chudmax`).

### 3. Curated Upstream Candidates (Selective Exception to `FORK.md`) — **Status: Proposed**

Stage as independent, Terminal-only pull requests to `Niko1221/Strata`:

- **Stage A — Test-the-Waters PR (`Proposed`): `strata_mcp.py` Truthfulness Fixes + `builtin_strata_server`**
  - Scope: `terminal/tools/strata_mcp.py`, `terminal/serve/mcp.py`, `terminal/serve/test_mcp.py`, `terminal/tools/test_strata_mcp_host.py` (excluding `app/host/`).
  - Fixes three upstream bugs: `installed_index()`/`installed_row()` for `strata launch` config names (`sq-10-32k.json`), Qwen4 shared `--ple-gguf` shard-gap false positives + `.strata` folder download completion, and macOS `Z`-state zombie detection in `proc_identity()`.
  - Wires `builtin_strata_server` at lowest precedence (`"mcp": {"builtin_strata": false}`, any user `"strata"` entry, or `--offline` suppresses it).
  - Pre-ship requirement: reconcile the `this_chat` stop behavior between `FORK.md` (refuses to stop host) and `serve/mcp.py` / `DETAILS.md` (stops host and ends request with an error) so code, tests, and docs agree.
  - *(Optional companion micro-PR: the 90s `--batch` `SilentEngine` stall watchdog in `terminal/serve/server.py` + 4 unit tests.)*

- **Stage B — Build in Fork First, Then Upstream (`Proposed`): Host-Wide `mcp.json` Inheritance**
  - Goal: Retire the manual 5-step JSON copy workflow in `docs/MCP_NEW_MODEL.md`.
  - Add a user-private (`0600` atomic write via `launch/store.py` `_private_write`) host-level `mcp.json` layer in `hub_from_config()` (`terminal/serve/mcp.py`):
    ```text
    builtin_strata  <  host mcp.json  <  per-model strata-<model>.json  <  --mcp-config FILE
    ```
    allowing per-model `"disabled": true` overrides, paired with minimal stdlib CLI verbs (`strata mcp list | add | remove`) that mask `"headers"`.
  - Dogfood across the next model onboarding on `chudmax` before opening an upstream PR.

- **Stage C — Architectural Flagship PR (`Proposed`): `--engine remote` Stateless Front-End (`terminal/serve/remote.py`)**
  - Scope: `terminal/serve/remote.py` (765 LOC), `terminal/serve/test_remote.py` (607 LOC, 29 tests), `terminal/serve/prometheus.py` (`strata:engine_up`), `terminal/strata_cli/cli.py`, and `docs/DETAILS.md`.
  - Pre-ship work before upstreaming:
    1. Convert MCP image tool results on the front-end into inline `data:` URLs before forwarding the next round to the remote engine host (removing the current local-temp-file limitation).
    2. Audit and add explicit `test_remote.py` coverage for `/v1/responses` and `v0.2.26` streaming options (`return_progress` / `prompt_progress`, `stream_options.include_usage`, Codex `tool_search`).

### 4. Explicitly Retained as Fork-Only (Never Upstream) — **Status: Proposed**
- **Qwen3.6-35B-A3B on Apple Silicon Metal (`engine/metal/kernels/q36*`, `q36_metal.cpp`, `mac_q36.py`):** ~6,500+ lines of Metal kernels intentionally declined upstream for laptop thermal/speed reasons.
- **Fork release & dual-key feed tooling (`tools/fork/*`, `tools/packaging/fork/feed-key.pub.json`).**

## Related Concepts
- [MCP Server (`mcp_server.py`)](../architecture/mcp-server.md): Local Python MCP backend architecture and harness boundary discipline in Mecris.
- [Budget Governor Service](../architecture/services/budget-governor.md): Governs the Claude Ultra and Helix token budgets impacted by cross-stack merge and test burn.
