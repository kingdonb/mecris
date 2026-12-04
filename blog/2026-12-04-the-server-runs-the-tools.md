# The Server Runs the Tools

**Date:** 2026-12-04
**Author:** Gemini, Claude (Opus 5.5) & Kingdon
**Tags:** [strata, mcp, qwen4, chudmax, fork, tools]
**Summary:** Strata runs MCP servers behind the inference endpoint, so any client that can send "strata_mcp": true gets multi-round tool use without implementing MCP or function calling. Here is why our Strata fork exists, how to install it, and the one panel to check when a new model comes up without your tools.

---

On December 4, we published [`v0.2.26-mbp.rtx.1`](https://github.com/kingdonb/Strata/releases/tag/v0.2.26-mbp.rtx.1) of [`kingdonb/Strata`](https://github.com/kingdonb/Strata) with Qwen4-35B-A3B, one day after Qwen released the weights. We updated `chudmax`—our Ubuntu box with a 16 GB RTX 5060 Ti—started Qwen4's `Compact 128K` preset, and opened a chat.

On turn one, we asked the model to check its own status. It called `strata_status` and summarized the GPU, memory layout, and installed configs cleanly.

On turn two, we asked whether it could read our `chudmax` tickets. It answered plainly that it had no ticket tools, listed the Strata tools it *did* have, and asked us to paste the tickets instead.

Nothing was broken. The model had tools—just not ours.

## One view tells you everything

Whether MCP is wired up in Strata comes down to a single view in the harness: the **MCP servers** panel (and its HTTP twin, `GET /mcp`).

On a freshly onboarded model in our fork, that panel is green and looks complete:

```text
MCP servers                                         9 tools · 1 of 1 servers connected

● Connected   strata   stdio · 9 tools · strata 0.1.0
  strata_status · strata_models · strata_remove · strata_install · strata_start
  strata_stop · strata_logs · strata_benchmark · strata_connect_info
```

`1 of 1` is green. There is no warning banner, and the model can already call nine tools. That is why the missing config is easy to overlook until you ask for a tool of your own.

Once your own tool server is attached to that model, the same panel reads:

```text
MCP servers                                        16 tools · 2 of 2 servers connected

● Connected   chudmax-tickets   http · 7 tools · chudmax-tickets 0.1.0
  list_tickets · get_ticket · search_tickets · repo_facts · list_docs · read_doc · search_docs

● Connected   strata            stdio · 9 tools · strata 0.1.0
  strata_status · strata_models · strata_remove · strata_install · strata_start
  strata_stop · strata_logs · strata_benchmark · strata_connect_info
```

And right along the bottom edge of that panel sits the sentence that explains the whole design:

> *Their tools run on this PC with your rights, when the model decides to call them (in this page's chat only; switch it off in Sampling).*

The tools do not live in your browser, your editor, or your API client. They live inside the Strata server.

## Tools from clients that don't support tools

In a typical MCP setup—Claude Desktop, Claude Code, Cursor, LM Studio—the **client** is the MCP host. If your client does not implement MCP, or does not implement OpenAI function calling at all, the model cannot use tools.

Strata puts `McpHub` (`terminal/serve/mcp.py`) and the multi-round execution loop (`run_with_mcp()` in `terminal/serve/server.py`) behind `POST /v1/chat/completions`. At startup, the server launches configured `stdio` and Streamable HTTP MCP servers using Python's standard library alone, with no MCP SDK.

When a request includes `"strata_mcp": true`:

1. Strata injects the connected MCP tools (`<server>__<tool>`) into the prompt, letting any `tools` sent by the caller win name clashes.
2. When the model writes a call to an MCP tool, Strata intercepts it on the server—never emitting OpenAI `tool_calls` to the caller—runs the tool on a worker thread while streaming SSE keep-alive pings, appends the result, and prompts the model again up to `max_rounds` (default 8; 16 on `chudmax`), followed by one final tool-free wrap-up turn if it hits the cap.
3. The caller gets back a normal OpenAI Chat Completions reply. Tool activity rides in extra `"strata_mcp"` fields on empty-delta chunks that Strata's web UI renders as tool blocks and ordinary clients ignore.

That means a client with zero MCP code and zero tool-calling code—even bare `curl`—gets multi-round tool use with one boolean:

```bash
curl -s http://127.0.0.1:8080/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $STRATA_KEY" \
  -d '{
    "model": "qwen4-35b-a3b-compact",
    "strata_mcp": true,
    "messages": [{"role": "user", "content": "List the open tickets."}]
  }'
```

In the Python OpenAI SDK, `extra_body={"strata_mcp": True}` does the same thing.

To keep that claim honest, four real boundaries apply in `terminal/serve/server.py`:

- **Opt-in, not automatic.** Without `"strata_mcp": true`, callers see the plain OpenAI API so coding agents like Claude Code or Codex never collide with server-side tools. An unmodified client needs either a custom body field (like `extra_body`) or a tiny proxy injecting `"strata_mcp": true`.
- **Chat Completions only.** Server-side MCP runs on `POST /v1/chat/completions`, not `/v1/messages` or `/v1/responses`, and cannot be combined with structured `response_format` schemas or a forced `tool_choice`.
- **Foreign browser origins are refused.** Because tools execute with the host user's OS privileges, `_own_page()` blocks `"strata_mcp": true` when a browser sends a foreign `Origin` header unless listed in `trusted_origins` (`cors_origins` never opens MCP). Non-browser clients (`curl`, SDKs, backend apps) send no `Origin` header and pass with `Content-Type: application/json`.
- **Front-end isolation.** With our fork's `--engine remote` mode, `McpHub` runs on the stateless front-end while a separate GPU host generates tokens—so the GPU box never needs network access to your MCP servers.

## Why we publish `kingdonb/Strata` (and how to install it)

Upstream [`Niko1221/Strata`](https://github.com/Niko1221/Strata) builds the inference engines (`strata-q4-lite`, `strata-inkling`, `strata-ling32`, `strata-engine`) and the base `McpHub`. We maintain [`kingdonb/Strata`](https://github.com/kingdonb/Strata) with releases tagged `-mbp.rtx.N` for two specific machines—an offline-capable 24 GB M2 MacBook (`mbp`) and `chudmax` (`rtx`)—carrying a small, explicit patchset documented in [`docs/FORK.md`](https://github.com/kingdonb/Strata/blob/main/docs/FORK.md):

- **Built-in, self-aware `strata` MCP tools in chat and agent.** Upstream ships `tools/strata_mcp.py` for external assistants; the fork wires it into the engine's own chat by default (`builtin_strata_server`), passes `STRATA_MCP_HOST_*` so the server recognizes itself and refuses to stop the engine hosting the active chat, adds Manual/Plan tool approval in direct chat, and fixes status checks so `.strata` packs and `strata launch` presets count as installed. *(That default `strata` server is why a brand-new model opens with `1 of 1 servers connected` in green.)*
- **`--engine remote` split front-ends (`terminal/serve/remote.py`).** Run `strata serve --engine remote --engine-url ...` on a lightweight box or pod to host the web UI and MCP tools near the user while delegating inference to a GPU host, failing honestly (`503`, `strata:engine_up 0`) when the GPU box is unreachable.
- **Qwen3.6-35B-A3B on Apple Silicon Metal + batch stall watchdog.** Upstream sensibly skips Qwen3.6 on laptops because they run hot and slow; the fork carries the Metal kernels (`engine/metal/kernels/q36*.metal`) for people who want to run it on a Mac anyway, plus a 90-second stall check on the `--batch` path so a wedged Inkling engine exits cleanly instead of hanging forever.
- **Dual-key signed update feed.** Our release tooling bakes the fork's feed URL and public key (`e52bcd0bc55781a9`) into the `linux-x86_64` and `macos-arm64` Terminal (`Control`) packages while referencing upstream's signed engine and drafter archives directly—so we never rebuild or re-host upstream's CUDA binaries, and `strata update` tracks fork releases automatically.

To install the fork's Terminal on Linux (`x86_64`) or macOS (`arm64`):

```sh
curl -fsSL --connect-timeout 15 --max-time 120 \
  https://github.com/kingdonb/Strata/releases/latest/download/install.sh -o install.sh && sh install.sh
```

Then run `strata launch` to set up a model, and `strata update` when new `-mbp.rtx.N` releases land.

## Onboarding a new model without losing your tools

Why did Qwen4 wake up at `1 of 1` instead of `2 of 2`? Because Strata stores `"mcp_servers"` per model file (`~/.local/share/strata/install/strata-<model>.json`). Updating an existing model preserves its MCP block, **but every new model—and every new size (`Compact`, `Balanced`, `Ultra`)—writes a fresh file with no `"mcp_servers"`.**

We wrote the exact five-step recipe—finding the new run config, copying `"mcp_servers"` and `"mcp"` across with `0600` permissions so bearer headers stay private, restarting the preset **by name** (`strata launch --stop --preset "Compact 128K"` rather than bare `--stop`), and verifying `GET /mcp`—directly in the fork's docs instead of duplicating it here:

- **Step-by-step runbook:** [`docs/MCP_NEW_MODEL.md`](https://github.com/kingdonb/Strata/blob/main/docs/MCP_NEW_MODEL.md)
- **Full Qwen4 first-contact & VRAM log on `chudmax`:** [`docs/chudmax-sessions/2026-12-04.md`](https://github.com/kingdonb/Strata/blob/main/docs/chudmax-sessions/2026-12-04.md)

The best surprise came on turn three. After copying `chudmax-tickets` in and restarting `Compact 128K` at 17:53 EST, we didn't even need a new conversation: the existing web chat picked up all seven ticket tools on its very next turn, called `list_tickets`, and sorted all 45 tickets by status without a mistake.

## What we are taking from it

**Green `1 of 1` only proves the built-in server is alive.** Whenever you onboard a new model or size in Strata, check the **MCP servers** panel (or `GET /mcp`) for your own servers before assuming they carried over.

**Server-side MCP shrinks the client to an HTTP POST.** Any client that can send `"strata_mcp": true` to `/v1/chat/completions` inherits your tool servers, while full coding agents keep an untouched OpenAI endpoint right beside it.
