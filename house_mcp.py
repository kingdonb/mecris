#!/usr/bin/env python3
"""
Mecris for the house: five readings over MCP, for any chat on the home network.

A second, small server beside mcp_server.py, which stays as it is. It can only look:

- Every database session is read-only, so PostgreSQL itself refuses a write, whatever the code does.
- From the env file it takes the database address and the user, nothing else. No key that can spend
  money or send a message is in this process.
- It shows one person's numbers. A caller cannot ask for somebody else's.
- Free text stays out: the notes of a usage session and the last error of a process are not passed on.

    python house_mcp.py                      # stdio: a program on the same computer starts it
    python house_mcp.py --http 8765          # http://127.0.0.1:8765/mcp, this computer only
    python house_mcp.py --env /path/to/.env  # the env file is somewhere else
"""
import argparse
import asyncio
import functools
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import psycopg2
from dotenv import dotenv_values
from mcp.server.fastmcp import FastMCP
from psycopg2.extras import RealDictCursor

import claude_plan_usage
import claude_statusline
from groq_odometer_tracker import GroqOdometerTracker
from services.credentials_manager import credentials_manager
from services.health_checker import HealthChecker

logger = logging.getLogger("mecris.house")

SETTINGS = ("NEON_DB_URL", "DEFAULT_USER_ID")   # all this server takes from the env file
KEEP_S = 30.0                                   # an answer is reused this long: many questions, few database visits

_connect = psycopg2.connect


def _connect_read_only(*args, **kwargs):
    """psycopg2.connect for this whole process: a session that PostgreSQL keeps from writing."""
    conn = _connect(*args, **{"connect_timeout": 10, **kwargs})
    conn.set_session(readonly=True)
    return conn


class _GroqReader(GroqOdometerTracker):
    """The tracker without its CREATE TABLE.  It logs a database fault and then answers as if there were no reading;
    here such an answer is a fault."""

    def __init__(self, user_id):
        self.faults = []
        noted = logging.Handler(logging.ERROR)
        noted.emit = lambda record: self.faults.append(record.getMessage())
        logging.getLogger("groq_odometer").addHandler(noted)
        super().__init__(user_id)

    def init_database(self):
        """The tables exist; a reader does not make them."""

    def read(self, method):
        self.faults.clear()
        answer = method(self.user_id)
        if self.faults:
            raise RuntimeError(self.faults[0])
        return answer


class House:
    """The five readings for one user."""

    def __init__(self, neon_url: str, user_id: str):
        self.neon_url, self.user_id = neon_url, user_id
        self.groq = _GroqReader(user_id)
        self.plan = claude_plan_usage.ClaudePlanUsageStore(neon_url)
        self.plan._initialized = True           # as above: no CREATE TABLE
        self.health = HealthChecker()

    def recent_usage(self, limit: int) -> List[Dict[str, Any]]:
        with _connect_read_only(self.neon_url) as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """SELECT timestamp, model, input_tokens, output_tokens, estimated_cost, session_type
                   FROM usage_sessions WHERE user_id = %s ORDER BY timestamp DESC LIMIT %s""",
                (self.user_id, max(1, min(int(limit), 50))),
            )
            return [{**row, "timestamp": row["timestamp"].isoformat()} for row in cur.fetchall()]

    def groq_status(self) -> Dict[str, Any]:
        return self.groq.read(self.groq.check_reminder_needs)

    def groq_context(self) -> Dict[str, Any]:
        return self.groq.read(self.groq.generate_narrator_context)

    def claude_plan_status(self) -> Dict[str, Any]:
        """The newest reading: the stored one, or this computer's Claude Code status line when that is newer."""
        here = claude_statusline.load_reading(claude_statusline.snapshot_path())
        return claude_plan_usage.summarize(claude_statusline.freshest(here, self.plan.latest(self.user_id)))

    def system_health(self) -> Dict[str, Any]:
        rows = self.health.get_process_statuses(self.user_id)
        leader = next((row for row in rows if row["role"] == "leader"), None)
        return {
            "processes": [{k: v for k, v in row.items() if k != "last_error"} for row in rows],
            "overall_status": "healthy" if any(row["is_active"] for row in rows) else "degraded",
            "leader_process_id": leader["process_id"] if leader else None,
        }


def build_server(house: House, **settings) -> FastMCP:
    mcp = FastMCP("mecris-house", **settings)
    kept: Dict[Any, Any] = {}
    lock = threading.Lock()

    def reading(name, read, *args):
        with lock:                              # one visit to the database at a time
            at, value = kept.get((name, *args), (0.0, None))
            if value is None or time.monotonic() - at > KEEP_S:
                try:
                    value = read(*args)
                except Exception as e:          # the text can name the database's host and user: it goes to the log only
                    logger.error("%s failed: %s", name, e)
                    raise RuntimeError(f"{name}: Mecris could not read its database just now. This is a fault, "
                                       "not a reading of zero. The server's log has the reason.") from None
                kept[(name, *args)] = time.monotonic(), value
            return value

    def tool(description):
        def wrap(fn):
            @functools.wraps(fn)
            async def run(*args, **kwargs):
                return await asyncio.to_thread(fn, *args, **kwargs)
            return mcp.tool(description=description)(run)
        return wrap

    @tool("Get recent usage sessions: time, model, tokens and estimated cost. limit: 1 to 50.")
    def get_recent_usage(limit: int = 10) -> List[Dict[str, Any]]:
        return reading("get_recent_usage", house.recent_usage, limit)

    @tool("Get Groq odometer status and usage reminders.")
    def get_groq_status() -> Dict[str, Any]:
        return reading("get_groq_status", house.groq_status)

    @tool("Get Groq usage this month: spend, daily average, and whether a reading is due.")
    def get_groq_context() -> Dict[str, Any]:
        return reading("get_groq_context", house.groq_context)

    @tool("Is Claude plan usage available right now? Returns available/constrained/exhausted/unknown from the "
          "latest reading (stale readings are unknown).")
    def get_claude_plan_status() -> Dict[str, Any]:
        return reading("get_claude_plan_status", house.claude_plan_status)

    @tool("Get the health of the Mecris processes (Python MCP, Android client, Spin cloud).")
    def get_system_health() -> Dict[str, Any]:
        return reading("get_system_health", house.system_health)

    return mcp


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Mecris for the house: five readings over MCP, nothing that writes.")
    ap.add_argument("--env", default=str(Path(__file__).resolve().parent / ".env"), help="the env file (default: beside this program)")
    ap.add_argument("--http", type=int, metavar="PORT", help="serve http://HOST:PORT/mcp instead of stdio")
    ap.add_argument("--host", default="127.0.0.1", help="with --http: the address to listen on (default: this computer only)")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    stored = dotenv_values(a.env) if os.path.isfile(a.env) else {}
    for name in SETTINGS:
        if stored.get(name) and not os.environ.get(name):
            os.environ[name] = stored[name]
    if not os.environ.get("NEON_DB_URL"):
        print(f"NOT STARTED: no NEON_DB_URL in the environment or in {a.env}", file=sys.stderr)
        return 2
    psycopg2.connect = _connect_read_only       # the trackers open their own connections: they get this one
    user_id = credentials_manager.resolve_user_id()
    if not user_id:
        print("NOT STARTED: no user. Run bin/mecris login, or set DEFAULT_USER_ID.", file=sys.stderr)
        return 2
    house = House(os.environ["NEON_DB_URL"], user_id)
    if a.http:
        print(f"Mecris for the house: http://{a.host}:{a.http}/mcp", file=sys.stderr, flush=True)
        build_server(house, host=a.host, port=a.http, stateless_http=True, json_response=True,
                     log_level="WARNING").run(transport="streamable-http")
    else:
        build_server(house, log_level="WARNING").run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
