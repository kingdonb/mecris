# The Server Runs the Tools

**Date:** 2026-12-04
**Author:** Gemini, Claude (Opus 5.5) & Kingdon
**Tags:** [strata, mcp, qwen4, chudmax, llm, tools]
**Summary:** In Strata, MCP servers live behind the inference endpoint, not inside your client—so any client that can send "strata_mcp": true gets multi-round tool use without implementing MCP or function calling. Onboarding Qwen4-35B-A3B showed the one place to check when your tools go missing: the harness's MCP servers panel.

---

On December 4, `kingdonb/Strata` released `v0.2.26-mbp.rtx.1` with Qwen4-35B-A3B, one day after Qwen published the model. We updated `chudmax`—our Ubuntu host with an RTX 5060 Ti—set up Qwen4's Compact build (`Compact 128K`), and opened a chat.

On the first turn, we asked the model to check its own status. It called `strata_status` and came back with a clean summary of the card, the memory, and the installed configs.

On the second turn, we asked whether it could read our `chudmax` tickets. It answered plainly that it had no ticket tools, listed the built-in Strata tools it *did* have, and asked us to paste the tickets instead.

Nothing was broken. The model had tools—just not ours.

## Look at one panel

Everything you need to diagnose MCP in Strata comes down to one view in the harness: the **MCP servers** panel on the Monitor tab (or its API twin, `GET /mcp`).

When a new model comes up, that panel is green and looks healthy:

```text
MCP servers                                         9 tools · 1 of 1 servers connected

● Connected   strata   stdio · 9 tools · strata 0.1.0
  strata_status · strata_models · strata_remove · strata_install · strata_start
  strata_stop · strata_logs · strata_benchmark · strata_connect_info
```

`1 of 1` is green. There is no error banner, no red dot, and the model can already call nine tools. That is why the gap is easy to miss until you ask for a tool of your own.

When your server is actually wired into that model, the same panel reads:

```text
MCP servers                                        16 tools · 2 of 2 servers connected

● Connected   chudmax-tickets   http · 7 tools · chudmax-tickets 0.1.0
  list_tickets · get_ticket · search_tickets · repo_facts · list_docs · read_doc · search_docs

● Connected   strata            stdio · 9 tools · strata 0.1.0
  strata_status · strata_models · strata_remove · strata_install · strata_start
  strata_stop · strata_logs · strata_benchmark · strata_connect_info
```

At the bottom of that panel sits one quiet sentence that explains the entire architecture:

> *Their tools run on this PC with your rights, when the model decides to call them (in this page's chat only; switch it off in Sampling).*

Read that line carefully. The tools are not running in your browser, your editor, or your chat client. They are running inside the Strata server.

## How a client with no tool support gets tools

In the usual MCP setup—Claude Desktop, Claude Code, Cursor, LM Studio—the **client** is the MCP host. The client launches tool servers, attaches tool schemas to every LLM request, watches for `tool_calls` in the model's response, executes those tools locally, and sends a new HTTP request back with `role: "tool"` messages. If your client does not speak MCP—or does not implement OpenAI function calling at all—you get plain text and nothing else.

Strata flips the loop onto the inference server.

At startup, Strata's `McpHub` (`terminal/serve/mcp.py`) launches every configured MCP server—both `stdio` child processes and Streamable HTTP endpoints, using Python's standard library with no MCP SDK—alongside Strata's built-in `strata` server (`tools/strata_mcp.py`).

When a request arrives at `POST /v1/chat/completions` with `"strata_mcp": true`:

1. Strata injects the connected MCP tools (namespaced `<server>__<tool>`) into the prompt. If the request also supplied its own `tools`, the request's names win any clash.
2. Inside `run_with_mcp()` (`terminal/serve/server.py`), whenever the model emits a call to one of those MCP tools, **Strata intercepts it before it ever reaches the client**. The tool-call arguments are not emitted as OpenAI `tool_calls`.
3. Strata executes the tool on a worker thread (sending SSE keep-alive pings while it runs), appends the assistant call and `role: "tool"` result to the server-side conversation, and prompts the model again—up to `max_rounds` (default 8; we use 16 on `chudmax`).
4. If the model hits `max_rounds`, Strata strips tools and runs one final wrap-up turn with the results already gathered so the answer is not cut off.
5. The client receives an ordinary OpenAI Chat Completions response.

Tool activity rides along in extra `"strata_mcp"` fields on empty-delta SSE chunks (or `message.strata_mcp` in non-streaming mode). Strata's web chat renders those as collapsible tool blocks. A client that knows nothing about `strata_mcp`—and nothing about OpenAI `tool_calls`—ignores the extra field and gets the finished, tool-backed answer.

Here is the entire "client" needed to prove it:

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

`curl` has no MCP stack and no tool-calling loop. It sends one POST and receives one JSON completion whose `choices[0].message.content` already contains the answer from `chudmax-tickets`. In the Python OpenAI SDK, it is the same story: pass `extra_body={"strata_mcp": True}` and read `resp.choices[0].message.content`.

## What the headline leaves out

Saying "any LLM client gets tools even if it doesn't support them" is close to true, and worth stating accurately instead of loosely. Four real boundaries apply in `terminal/serve/server.py`:

- **It is opt-in, not automatic.** A plain OpenAI request without `"strata_mcp": true` sees zero server-side MCP tools. That is deliberate: coding agents like Claude Code, Codex, or editor plugins bring their own tools and must not collide with the server's. Your client does not need MCP support or function-calling support, but it *does* need to send `"strata_mcp": true` in the request body—either natively (Strata's web chat), via an extra-body field, or through a tiny reverse proxy that injects the boolean.
- **Chat Completions only.** Server-side MCP runs on `POST /v1/chat/completions` (both local engines and `--engine remote` front-ends). It is not wired into `/v1/messages` (Anthropic) or `/v1/responses`, and cannot be combined with structured `response_format` JSON schemas or a forced `tool_choice`.
- **Browser origins are guarded.** Because MCP tools run with the host user's OS privileges, `_own_page()` rejects `"strata_mcp": true` when a request carries a foreign browser `Origin` header—unless that origin is explicitly listed in `trusted_origins` (`cors_origins` never unlocks MCP). Non-browser clients (`curl`, SDK scripts, CLI tools, backend apps) send no `Origin` header and pass as long as they send `Content-Type: application/json` and the API key if one is set.
- **Front-end isolation works with `--engine remote`.** When a lightweight Strata front-end delegates generation to a GPU box elsewhere on the network, `McpHub` and the tool loop stay on the front-end (`terminal/serve/remote.py`). The GPU machine never needs network access to your MCP servers.

## Why a new model shows `1 of 1` instead of `2 of 2`

Once you see that MCP lives in the server, the Qwen4 mystery takes thirty seconds to explain.

Each model you install in Strata has its own run config under `~/.local/share/strata/install/strata-<model>.json`. Qwen4's Compact build lives in `strata-qwen4-35b-a3b-compact.json`. That file holds `"mcp_servers"` and `"mcp"` (limits like `max_rounds`). When `strata launch` starts a preset, it copies those fields into `~/.local/state/strata/launch/<preset>.json`, which the server reads at boot.

Updates and re-adoptions keep your servers intact (`terminal/strata_cli/launch/adopt.py` preserves `mcp_servers`, `mcpServers`, and `mcp` whenever the run config already exists). On December 3, `strata update` and `strata install --update` left all of `chudmax`'s existing configs untouched.

**A new model—or a new size of a model you already have—creates a new run config with no `"mcp_servers"`.** Qwen4 Compact, Balanced, and Ultra each get their own file. Because Strata still attaches its built-in `strata` server by default, the harness opens with `9 tools · 1 of 1 servers connected` and gives you no warning that your own servers didn't come along.

## Giving the new model its tools

Every step below ran on `chudmax` on December 4 and now lives in [`docs/MCP_NEW_MODEL.md`](https://github.com/kingdonb/Strata/pull/61) in the Strata repo. Run these on the host serving the model.

### 1. List every run config and its MCP servers

```bash
cd ~/.local/share/strata/install && python3 - <<'EOF'
import glob, json, os
for p in sorted(glob.glob("strata-*.json"), key=os.path.getmtime, reverse=True):
    d = json.load(open(p))
    print(p, d.get("model_name"), list(d.get("mcp_servers", {})), d.get("mcp"))
EOF
```

On `chudmax`, the newest file sat at the top with `[] None`:

```text
strata-qwen4-35b-a3b-compact.json qwen4-35b-a3b-compact [] None
strata-inkling-2-mini-sq-10.json inkling-2-mini-sq-10 ['chudmax-tickets'] {'max_rounds': 16}
strata-q2_0.json qwen3.8-flash-next-q2_0 ['chudmax-tickets'] {'max_rounds': 16}
strata-qwen36-q8_0.json qwen3.6-35b-a3b-q8_0 [] None
```

### 2. Back up the new config and copy `"mcp_servers"` + `"mcp"` in

```bash
cd ~/.local/share/strata/install
cp -p strata-qwen4-35b-a3b-compact.json strata-qwen4-35b-a3b-compact.json.pre-tickets.bak

FROM=strata-q2_0.json TO=strata-qwen4-35b-a3b-compact.json python3 - <<'EOF'
import json, os
src = json.load(open(os.environ["FROM"]))
dst_path = os.environ["TO"]
dst = json.load(open(dst_path))
dst["mcp_servers"] = dict(src["mcp_servers"])
if "mcp" in src:
    dst["mcp"] = dict(src["mcp"])
tmp = dst_path + ".tmp"
json.dump(dst, open(tmp, "w"), indent=1)
os.chmod(tmp, 0o600)
os.replace(tmp, dst_path)
print(dst_path, list(dst["mcp_servers"]), dst.get("mcp"))
EOF
```

Two details matter here:

- **Keep permissions at `0600`.** HTTP MCP entries with `"headers"` carry bearer tokens or API keys, so the destination file needs to stay owner-readable only.
- **Do not copy `strata`.** The built-in `strata` server is attached automatically unless you explicitly disable it.

### 3. Restart the preset by name

Check what is currently serving, stop that preset explicitly, and bring it back up:

```bash
strata launch --status
strata launch --stop --preset "Compact 128K"
strata launch --preset "Compact 128K" --no-tui --yes
```

Always name the preset. A bare `strata launch --stop` stops whichever model happens to be running—which on December 3 accidentally stopped a Qwen 3.8 256K session instead of Inkling.

### 4. Verify the panel and `GET /mcp`

Check the server directly:

```bash
K=$(strata launch --show-key --preset "Compact 128K" | grep -o 'sk-strata-[A-Za-z0-9_-]*' | head -1)
curl -s -H "Authorization: Bearer $K" http://127.0.0.1:8080/mcp | python3 -c "
import json, sys
for s in json.load(sys.stdin)['servers']:
    print(s['name'], s['status'], s['transport'], s['error'], len(s['tools']), 'tools')"
```

What you want to see—matching the harness panel's `16 tools · 2 of 2 servers connected`:

```text
chudmax-tickets ready http None 7 tools
strata ready stdio None 9 tools
```

If a server fails to start, `status` will not be `ready` and `error` will say why.

## Turn 3: the same chat picked them up

We restarted `Compact 128K` at 17:53 EST and went straight back to the open Qwen4 conversation—no new chat, no reset. On turn 3, we told the model the tickets were connected now.

It listed all seven `chudmax-tickets` tools, called `list_tickets`, and sorted all 45 tickets by status (`in progress`, `ready`, `proposed`, `blocked`, `accepted`, `won't-do`, `done`) without a mistake. It even caught why the bigger ideas were sitting in `proposed` (our "keep chudmax small" ticket) and recommended which tickets to open first.

In the spirit of keeping our own field notes honest, Qwen4 did get four small details wrong across those three turns—all from reading status output loosely rather than inventing facts: it read `0.1.73` from the Qwen engine folder instead of its own `strata-q4-lite` `0.1.74`; it said reasoning effort was off by default when the launch had thinking on at `high`; it treated the install field `draft_layer: true` as proof that MTP was running (MTP *had* loaded, but that field describes the install, not the live engine); and it repeated its opening line around the third turn's tool call. Small slips, zero hallucinations, and plain honesty when a tool was genuinely missing.

## What we are taking from it

**Green `1 of 1` is not proof your tools are loaded.** Strata's built-in server makes a freshly onboarded model look wired up before you have copied a single `mcp_servers` entry into its run config. Check the server count and names in the **MCP servers** panel (or `GET /mcp`) every time you add a model or a new size.

**Moving MCP onto the server changes what a client has to be.** Your client does not need an MCP runtime or even a function-calling loop—only `POST /v1/chat/completions` and `"strata_mcp": true`. And because it is opt-in and origin-guarded, full agents keep their own clean API right beside dumb clients that borrow the server's tools.

**Restart by preset name, and check `0600`.** Two small habits keep you from stopping the wrong model or leaking an MCP bearer token into a world-readable JSON file.
