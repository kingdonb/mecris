---
title: "Claude plan usage"
description: "How Mecris learns how much of the Claude subscription plan is used, without usage credits and without typing it in"
---

# Claude plan usage

Mecris tracks how much of the Claude **subscription plan** is used: the five-hour
session window and the weekly window. It does not track dollars and it never
touches usage credits. Tracking issue: kingdonb/mecris#344.

## Where the numbers come from

Anthropic has no public API for plan usage. Claude Code does pass the numbers to a
[status line command](https://code.claude.com/docs/en/statusline), as JSON on stdin:

```json
"rate_limits": {
  "five_hour": { "used_percentage": 23.5, "resets_at": 1738425600 },
  "seven_day": { "used_percentage": 41.2, "resets_at": 1738857600 }
}
```

`scripts/claude_statusline.py` is that command. Nothing is scraped and no cookie
or token is read.

## Setup

Add this to `~/.claude/settings.json`, with the path to your checkout:

```json
"statusLine": {
  "type": "command",
  "command": "/usr/bin/python3 /path/to/mecris/scripts/claude_statusline.py"
}
```

The script needs only the Python standard library (3.9 or later). The status bar
then shows `5h 16% · wk 24%`, and each Claude Code response updates the snapshot.

## The snapshot file

`~/.claude/usage.json` (set `CLAUDE_USAGE_SNAPSHOT` to move it). Any local
dashboard can read it:

```json
{
  "schema": 1,
  "source": "claude_code_cli",
  "observed_at": "2026-11-14T23:50:00+00:00",
  "checked_at": "2026-11-14T23:52:10+00:00",
  "windows": [
    { "kind": "weekly_all", "pct_used": 23.5, "resets_at": "2026-11-16T09:00:00+00:00" },
    { "kind": "session", "pct_used": 16.4, "resets_at": "2026-11-15T00:50:00+00:00" }
  ]
}
```

- `session` is the five-hour window and `weekly_all` is the weekly one. A window
  that Claude Code does not report is absent.
- `observed_at` is when these numbers last arrived with a response from
  Anthropic. `checked_at` is when the script last ran. The status line also
  re-runs on timers and mode changes, which is not new information, so only
  `observed_at` says how old the numbers are.
- A window whose `resets_at` has passed is out of date. Treat it as unknown, not
  as zero.
- The file also holds a `sessions` map, used to tell a new response from a re-run.

## What Mecris does with it

- `get_claude_plan_status` and `get_narrator_context` use the snapshot when it is
  newer than the latest stored reading. Only the local user gets it.
- Once per leader tick (30 minutes, since 2026-12-20; it was every five
  minutes, which kept Neon from ever suspending) the MCP server stores the
  snapshot in Neon as a `claude_code_cli` reading, if a window has moved by a
  point or more since the last stored reading. A change of state (for example
  available to constrained) or a new week is stored at the next tick. So the
  Neon copy, which Spin, Android and the Beeminder graph read, can be up to 30
  minutes behind; local readers use the file and are not. Stored readings feed
  the Beeminder graph the same way manual ones do.
- Only the scheduler leader stores. Every process that starts the scheduler
  (`mcp_server.py`, `mcp_stdio_server.py` and `simple_main.py`) runs the
  check, and Claude Desktop alone starts several, but a standby process skips
  it: while another process leads, this one never stores. The check runs just
  after the leader renews its Neon lease, so both land in one Neon wake.
- Processes on one machine pick the leader with a local lock file, which the OS
  frees when the holder exits, even after a crash. The new holder claims the
  Neon lease at once and stores at its next tick. A leader on another machine
  is taken over only once its lease is 75 minutes old.
- The leader stores the snapshot in its own `HOME`. A leader on a machine with
  no `~/.claude/usage.json` stores nothing, even if another machine has one.
- The check logs each change of outcome to the server log as
  `Claude snapshot ingest: ...` (for example `not the scheduler leader`,
  `no status line snapshot`, `stored a reading`, `nothing new`), so a process
  that never stores can be told apart from one with nothing new to store.
- A reading is not stored twice. The insert skips a reading whose user, source
  and `observed_at` are already stored, in the same statement, and nothing is
  pushed to Beeminder when it skips. The unique index from the migration below
  covers two inserts at the same instant (say, two leaders during a handover):
  the second waits for the first, inserts nothing, and is treated as already
  stored, not as an error. Once the index exists, the race is closed.

## Migration: one reading per user, source and time

Run this once per database, after the MCP server has created
`claude_plan_usage_readings` (it does so on first use):

```sh
python scripts/migrate_v9_claude_readings_unique.py --dry-run   # counts only, changes nothing
python scripts/migrate_v9_claude_readings_unique.py
```

It reads `NEON_DB_URL` like the other `migrate_v9_*` scripts, and needs
PostgreSQL 15 or later (it stops with a clear message on an older server). In
one transaction it locks the table against writes, deletes duplicate readings
(same user, source and `observed_at`, NULL user ids counted as equal) keeping
the lowest id, and creates the unique index
`claude_plan_usage_readings_user_source_observed_uniq` with `NULLS NOT
DISTINCT`. It prints only the number of rows deleted and the index name.
Running it again deletes nothing. Order relative to the other migrations and
to the deploy does not matter: the insert behaves as before until the index
exists. Until it has been run, two inserts at the same instant can still both
land.

## Rounding

Every display rounds a percentage to a whole number with round half to even:
22.5 shows as 22 and 23.5 as 24. The status line (`f"{x:.0f}"`) and
`get_claude_plan_status` (`'{:.0f}'`) use this rule. The Spin display (Rust
`{:.0}`, on `feat/v0.3-spin-status`) and the Android display (Kotlin
`HALF_EVEN`, on `feat/v0.3-android`) use it too, but neither branch is merged
yet; once they are, every display shows the same number. The stored and
snapshot values keep their decimals.

## Limits

- The snapshot only updates while Claude Code is making requests. Usage from
  claude.ai or the desktop app appears at the next Claude Code response.
- Claude Code does not report the per-model weekly window (`weekly_fable`).
  Record that one with `record_claude_plan_usage` if it matters.
- `rate_limits` is absent until a session's first response.
