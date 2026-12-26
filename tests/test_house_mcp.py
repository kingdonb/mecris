"""house_mcp.py: five readings, one user, nothing that writes, no secret in an answer."""
import asyncio
import json
import os
import uuid

import psycopg2
import pytest

import house_mcp
from claude_plan_usage import ClaudePlanUsageStore
from groq_odometer_tracker import GroqOdometerTracker

FIVE = {"get_recent_usage", "get_groq_status", "get_groq_context", "get_claude_plan_status", "get_system_health"}
_NEON_REQUIRED = pytest.mark.skipif(not os.getenv("NEON_DB_URL"), reason="needs a test database")


class FakeHouse:
    def __init__(self, error=None):
        self.calls, self.error = [], error

    def __getattr__(self, name):
        def read(*args):
            self.calls.append((name, *args))
            if self.error:
                raise self.error
            return [{"n": len(self.calls)}] if name == "recent_usage" else {"n": len(self.calls)}
        return read


def call(mcp, name, **args):
    out = asyncio.run(mcp.call_tool(name, args))
    blocks = out[0] if isinstance(out, tuple) else out
    return json.loads(blocks[0].text)


def test_five_tools_and_nobody_can_name_a_user():
    tools = asyncio.run(house_mcp.build_server(FakeHouse()).list_tools())
    assert {t.name for t in tools} == FIVE
    assert {t.name: list(t.inputSchema["properties"]) for t in tools if t.inputSchema["properties"]} == {"get_recent_usage": ["limit"]}


def test_an_answer_is_kept_for_a_while(monkeypatch):
    house = FakeHouse()
    mcp = house_mcp.build_server(house)
    assert call(mcp, "get_groq_status") == call(mcp, "get_groq_status") == {"n": 1}
    call(mcp, "get_recent_usage", limit=3)
    call(mcp, "get_recent_usage", limit=4)
    assert house.calls == [("groq_status",), ("recent_usage", 3), ("recent_usage", 4)]
    monkeypatch.setattr(house_mcp, "KEEP_S", -1)
    call(mcp, "get_groq_status")
    assert len(house.calls) == 4


def test_a_fault_is_said_and_names_no_host():
    mcp = house_mcp.build_server(FakeHouse(psycopg2.OperationalError('connection to server at "ep-x.neon.tech" failed for user "boss"')))
    for name in FIVE:
        with pytest.raises(Exception) as e:
            asyncio.run(mcp.call_tool(name, {}))
        assert "could not read its database" in str(e.value) and "not a reading of zero" in str(e.value)
        assert "neon.tech" not in str(e.value) and "boss" not in str(e.value)


def test_only_two_settings_are_taken_from_the_env_file(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("NEON_DB_URL=postgresql://u:p@localhost/x\nDEFAULT_USER_ID=me\nTWILIO_AUTH_TOKEN=t\nBEEMINDER_AUTH_TOKEN=b\nMASTER_ENCRYPTION_KEY=k\n")
    for name in ("NEON_DB_URL", "DEFAULT_USER_ID", "TWILIO_AUTH_TOKEN", "BEEMINDER_AUTH_TOKEN", "MASTER_ENCRYPTION_KEY"):
        monkeypatch.setenv(name, "")            # restored after the test
        monkeypatch.delenv(name)
    monkeypatch.setattr(psycopg2, "connect", psycopg2.connect)
    monkeypatch.setattr(house_mcp.credentials_manager, "resolve_user_id", lambda: "someone")
    seen = {}
    monkeypatch.setattr(house_mcp, "build_server", lambda house, **kw: type("M", (), {"run": lambda self, **k: seen.update(os.environ, user=house.user_id)})())
    assert house_mcp.main(["--env", str(env)]) == 0
    assert (seen["NEON_DB_URL"], seen["DEFAULT_USER_ID"], seen["user"]) == ("postgresql://u:p@localhost/x", "me", "someone")
    assert not {"TWILIO_AUTH_TOKEN", "BEEMINDER_AUTH_TOKEN", "MASTER_ENCRYPTION_KEY"} & set(seen)


def test_no_database_or_no_user_is_said(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(psycopg2, "connect", psycopg2.connect)
    monkeypatch.setenv("NEON_DB_URL", "")
    assert house_mcp.main(["--env", str(tmp_path / "none")]) == 2
    assert "NOT STARTED: no NEON_DB_URL" in capsys.readouterr().err
    monkeypatch.setenv("NEON_DB_URL", "postgresql://u:p@localhost/x")
    monkeypatch.setattr(house_mcp.credentials_manager, "resolve_user_id", lambda: None)
    assert house_mcp.main(["--env", str(tmp_path / "none")]) == 2
    assert "NOT STARTED: no user" in capsys.readouterr().err


@pytest.fixture
def person(monkeypatch, tmp_path):
    """A user of their own with one row in each table; taken away afterwards."""
    url, me, other = os.environ["NEON_DB_URL"], str(uuid.uuid4()), str(uuid.uuid4())
    monkeypatch.setenv(house_mcp.claude_statusline.SNAPSHOT_ENV, str(tmp_path / "none.json"))
    conn = psycopg2.connect(url)
    conn.autocommit = True
    cur = conn.cursor()
    GroqOdometerTracker(me)                     # the trackers make their tables when they start
    ClaudePlanUsageStore(url).init_database()
    cur.execute("ALTER TABLE groq_odometer_readings ADD COLUMN IF NOT EXISTS user_id TEXT")
    cur.execute("ALTER TABLE groq_monthly_summaries ADD COLUMN IF NOT EXISTS user_id TEXT")
    for user in (me, other):
        cur.execute("INSERT INTO users (pocket_id_sub, familiar_id) VALUES (%s, %s)", (user, user[:8]))
        cur.execute("""INSERT INTO usage_sessions (timestamp, model, input_tokens, output_tokens, estimated_cost, session_type, notes, user_id)
                       VALUES (NOW(), %s, 10, 20, 0.5, 'interactive', 'SECRET NOTE', %s)""", ("mine" if user == me else "theirs", user))
    cur.execute("""INSERT INTO groq_odometer_readings (timestamp, month, cumulative_value, notes, created_at, user_id)
                   VALUES (NOW(), to_char(NOW(), 'YYYY-MM'), 12.5, 'SECRET NOTE', NOW(), %s)""", (me,))
    cur.execute("""INSERT INTO claude_plan_usage_readings (user_id, plan, windows, source, observed_at, notes)
                   VALUES (%s, 'ultra', jsonb_build_array(jsonb_build_object('kind', 'weekly_all', 'pct_used', 41, 'resets_at', (NOW() + INTERVAL '2 days')::text)),
                           'manual', NOW(), 'SECRET NOTE')""", (me,))
    cur.execute("""INSERT INTO scheduler_election (user_id, role, process_id, heartbeat, last_status, last_error)
                   VALUES (%s, 'leader', 'p-1', NOW(), 'ok', 'SECRET NOTE')""", (me,))
    yield url, me
    for table in ("usage_sessions", "groq_odometer_readings", "claude_plan_usage_readings", "scheduler_election"):
        cur.execute(f"DELETE FROM {table} WHERE user_id IN (%s, %s)", (me, other))
    cur.execute("DELETE FROM users WHERE pocket_id_sub IN (%s, %s)", (me, other))
    conn.close()


@_NEON_REQUIRED
def test_real_answers_from_a_session_that_cannot_write(person, monkeypatch):
    url, me = person
    monkeypatch.setattr(psycopg2, "connect", house_mcp._connect_read_only)
    mcp = house_mcp.build_server(house_mcp.House(url, me))
    usage = asyncio.run(mcp.call_tool("get_recent_usage", {"limit": 50}))
    assert "mine" in str(usage) and "theirs" not in str(usage)
    groq = call(mcp, "get_groq_context")["groq_tracking"]
    assert groq["has_current_data"] is True and groq["current_month_spend"] == 12.5
    assert call(mcp, "get_groq_status")["last_reading_age_days"] == 0
    plan = call(mcp, "get_claude_plan_status")
    assert (plan["state"], plan["plan"]) == ("available", "ultra")
    health = call(mcp, "get_system_health")
    assert (health["overall_status"], health["leader_process_id"]) == ("healthy", "p-1")
    for name in FIVE:
        assert "SECRET NOTE" not in str(asyncio.run(mcp.call_tool(name, {})))
    with pytest.raises(psycopg2.errors.ReadOnlySqlTransaction):
        psycopg2.connect(url).cursor().execute("DELETE FROM usage_sessions WHERE user_id = %s", (me,))
    with pytest.raises(psycopg2.errors.ReadOnlySqlTransaction):
        house_mcp.claude_plan_usage.ClaudePlanUsageStore(url).init_database()


@_NEON_REQUIRED
def test_a_failed_read_is_not_an_empty_one(person, monkeypatch):
    """The Groq reader turns a database fault into "no reading yet": here it has to be a fault."""
    _, me = person
    monkeypatch.setattr(psycopg2, "connect", house_mcp._connect_read_only)
    monkeypatch.setenv("NEON_DB_URL", "postgresql://mecris:mecris@127.0.0.1:9/none")
    mcp = house_mcp.build_server(house_mcp.House("postgresql://mecris:mecris@127.0.0.1:9/none", me))
    for name in FIVE:
        with pytest.raises(Exception, match="could not read its database"):
            asyncio.run(mcp.call_tool(name, {}))
