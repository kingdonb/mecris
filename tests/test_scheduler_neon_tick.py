"""The scheduler lets Neon scale to zero (2026-12-20).

Neon suspends a compute after 5 idle minutes. The old election loop opened a
Neon connection every 30 seconds in every MCP server process, standby or not,
so the compute never slept: about 182 CU-hours, or $19, a month on the Launch
plan. The rules now:

- Processes on one machine elect a leader with a local lock file. A process
  without the lock never touches Neon for the election.
- The lock holder renews its Neon lease once per LEADER_TICK_MINUTES, and its
  periodic jobs run on the same beat, so Neon wakes once per tick.
- The Neon lease is LEADER_LEASE_MINUTES, the age at which the pulse contract
  calls the MCP SERVER offline. Only then may another machine take over.
- Jobs live in memory. The leader registers them when elected, so a Neon
  jobstore only added polling.
"""
import json
import os
import pathlib
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_ENV = {"NEON_DB_URL": "postgres://fake", "DEFAULT_USER_ID": "test-user", "MECRIS_MODE": "standalone"}
_CONTRACT = json.loads((pathlib.Path(__file__).parent.parent / "contracts" / "pulse_roles.json").read_text())


def _make(lock_path, process_id):
    with patch.dict("os.environ", _ENV):
        from scheduler import MecrisScheduler
        s = MecrisScheduler(user_id="test-user", lock_path=str(lock_path))
    s.scheduler = MagicMock()
    s.process_id = process_id
    s.running = True
    return s


@pytest.fixture
def lock_path(tmp_path):
    return tmp_path / "leader.lock"


def _neon():
    psycopg2 = MagicMock()
    conn, cur = MagicMock(), MagicMock()
    psycopg2.connect.return_value.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    cur.rowcount = 1
    return psycopg2, cur


def test_tick_and_lease_are_the_decided_values():
    import scheduler
    assert scheduler.LEADER_TICK_MINUTES == 30
    assert scheduler.LEADER_LEASE_MINUTES == 75


def test_lease_matches_the_pulse_contract():
    """When the pulse says offline, the lease is up: both read the same age."""
    import scheduler
    leader = _CONTRACT["roles"]["leader"]
    assert scheduler.LEADER_LEASE_MINUTES == leader["degraded_under"]
    assert leader["healthy_under"] > scheduler.LEADER_TICK_MINUTES


@pytest.mark.asyncio
async def test_standby_without_the_local_lock_never_touches_neon(lock_path):
    a, b = _make(lock_path, "aaaa0001"), _make(lock_path, "bbbb0002")
    psycopg2, _ = _neon()
    now = datetime.now(timezone.utc)
    with patch("scheduler.psycopg2", psycopg2), patch.object(a, "_start_leader_jobs", AsyncMock()):
        await a._election_step(now)
        calls_after_leader = psycopg2.connect.call_count
        for i in range(20):  # ten minutes of 30-second loops
            await b._election_step(now + timedelta(seconds=30 * i))
    assert psycopg2.connect.call_count == calls_after_leader
    assert b.is_leader is False
    assert b.role_state == "standby"
    assert b.leader_process_id == "aaaa0001"
    a.shutdown_lock_only()


@pytest.mark.asyncio
async def test_lock_holder_renews_the_neon_lease_once_per_tick(lock_path):
    a = _make(lock_path, "aaaa0001")
    now = datetime.now(timezone.utc)
    with patch.object(a, "_attempt_leadership", AsyncMock()) as attempt:
        await a._election_step(now)
        await a._election_step(now + timedelta(seconds=30))
        await a._election_step(now + timedelta(minutes=29, seconds=30))
        assert attempt.await_count == 1
        await a._election_step(now + timedelta(minutes=30))
        assert attempt.await_count == 2
    a.shutdown_lock_only()


@pytest.mark.asyncio
async def test_neon_lease_uses_the_long_timeout(lock_path):
    a = _make(lock_path, "aaaa0001")
    psycopg2, cur = _neon()
    with patch("scheduler.psycopg2", psycopg2), patch.object(a, "_start_leader_jobs", AsyncMock()):
        await a._attempt_leadership()
    claim = next(c for c in cur.execute.call_args_list if "heartbeat <" in c.args[0])
    _, now, _, _, timeout, _ = claim.args[1]
    import scheduler
    assert now - timeout == timedelta(minutes=scheduler.LEADER_LEASE_MINUTES)


@pytest.mark.asyncio
async def test_lock_is_released_on_shutdown_so_a_standby_can_lead(lock_path):
    a, b = _make(lock_path, "aaaa0001"), _make(lock_path, "bbbb0002")
    now = datetime.now(timezone.utc)
    with patch.object(a, "_attempt_leadership", AsyncMock()), \
         patch.object(b, "_attempt_leadership", AsyncMock()) as b_attempt:
        await a._election_step(now)
        await b._election_step(now)
        assert b_attempt.await_count == 0
        a.shutdown_lock_only()
        await b._election_step(now + timedelta(seconds=30))
        assert b_attempt.await_count == 1
    b.shutdown_lock_only()


def test_jobstore_is_in_memory(lock_path):
    # Checks what the scheduler is built with, not class identity: other test
    # modules import scheduler against fake apscheduler modules.
    import scheduler
    assert not hasattr(scheduler, "SQLAlchemyJobStore")
    memory_store = MagicMock(name="MemoryJobStore")
    with patch.dict("os.environ", _ENV), \
         patch("scheduler.MemoryJobStore", memory_store), \
         patch("scheduler.AsyncIOScheduler") as aio:
        scheduler.MecrisScheduler(user_id="test-user", lock_path=str(lock_path))
    assert aio.call_args.kwargs["jobstores"] == {"default": memory_store.return_value}


@pytest.mark.asyncio
async def test_leader_jobs_run_on_the_tick(lock_path):
    import scheduler
    s = _make(lock_path, "aaaa0001")
    s.scheduler.get_job.return_value = None
    with patch("ghost.presence.is_human_present", return_value=False):
        await s._start_leader_jobs()
    intervals = [c.kwargs["minutes"] for c in s.scheduler.add_job.call_args_list]
    assert len(intervals) == 6
    for minutes in intervals:
        assert minutes % scheduler.LEADER_TICK_MINUTES == 0, intervals


def test_seconds_until_next_tick_without_an_anchor_is_one_tick(lock_path):
    import scheduler
    s = _make(lock_path, "aaaa0001")
    assert s.seconds_until_next_tick(datetime.now(timezone.utc)) == scheduler.LEADER_TICK_MINUTES * 60


def test_seconds_until_next_tick_lands_just_after_the_lease_renewal(lock_path):
    """Other leader-only loops wake right after the renewal, inside the same Neon wake."""
    import scheduler
    s = _make(lock_path, "aaaa0001")
    t0 = datetime(2026, 12, 20, 16, 0, tzinfo=timezone.utc)
    s._tick_anchor = t0
    follow = scheduler.TICK_FOLLOW_SECONDS
    assert 0 < follow < 60
    assert s.seconds_until_next_tick(t0 + timedelta(minutes=10)) == 20 * 60 + follow
    assert s.seconds_until_next_tick(t0 + timedelta(minutes=30, seconds=follow)) == 30 * 60


def test_a_non_string_user_id_still_builds_a_scheduler(tmp_path):
    """mcp_server builds the scheduler at import; CI mocks credentials_manager,
    so the user id can be a MagicMock. The lock path must not crash on it."""
    import scheduler
    with patch.dict("os.environ", {k: v for k, v in _ENV.items()}), \
         patch.dict("os.environ", {"MECRIS_LEADER_LOCK": ""}), \
         patch.object(scheduler.credentials_manager, "resolve_user_id", return_value=MagicMock()):
        s = scheduler.MecrisScheduler()
    assert s._local_lock.path.startswith("/tmp/mecris_leader_")
    assert scheduler.default_lock_path(MagicMock()) == "/tmp/mecris_leader_default.lock"


# --- 2026-12-21: a restart left no leader for up to 105 minutes. The old leader was
# killed with its Neon lease still running, and the new lock holder waited the lease out.
# Holding the local lock proves the process named in the lock file is gone. ---

def _kill(s):
    """The process dies: the OS drops its flock, and the lock file keeps its id."""
    os.close(s._local_lock._fd)
    s._local_lock._fd = None


@pytest.mark.asyncio
async def test_new_lock_holder_takes_over_a_killed_leaders_lease_at_once(lock_path):
    a, b = _make(lock_path, "aaaa0001"), _make(lock_path, "bbbb0002")
    psycopg2, cur = _neon()
    now = datetime.now(timezone.utc)
    with patch("scheduler.psycopg2", psycopg2), \
         patch.object(a, "_start_leader_jobs", AsyncMock()), patch.object(b, "_start_leader_jobs", AsyncMock()):
        await a._election_step(now)
        _kill(a)
        cur.execute.reset_mock()
        await b._election_step(now + timedelta(seconds=30))
    claim = next(c for c in cur.execute.call_args_list if "heartbeat <" in c.args[0])
    assert claim.args[0].count("process_id = %s") == 3  # SET, own id, the dead holder's id
    assert claim.args[1][-1] == "aaaa0001"
    assert b.is_leader is True
    b.shutdown_lock_only()


@pytest.mark.asyncio
async def test_a_first_or_cleanly_released_lock_inherits_nobody(lock_path):
    a, b = _make(lock_path, "aaaa0001"), _make(lock_path, "bbbb0002")
    psycopg2, cur = _neon()
    now = datetime.now(timezone.utc)
    with patch("scheduler.psycopg2", psycopg2), \
         patch.object(a, "_start_leader_jobs", AsyncMock()), patch.object(b, "_start_leader_jobs", AsyncMock()):
        await a._election_step(now)
        first = next(c for c in cur.execute.call_args_list if "heartbeat <" in c.args[0])
        assert first.args[1][-1] is None
        a.shutdown_lock_only()
        cur.execute.reset_mock()
        await b._election_step(now + timedelta(seconds=30))
    claim = next(c for c in cur.execute.call_args_list if "heartbeat <" in c.args[0])
    assert claim.args[1][-1] is None
    b.shutdown_lock_only()


@pytest.mark.asyncio
async def test_the_inherited_id_is_used_only_by_the_process_that_took_the_lock(lock_path):
    """A leader on another machine is never named in this machine's lock file."""
    a = _make(lock_path, "aaaa0001")
    psycopg2, cur = _neon()
    with patch("scheduler.psycopg2", psycopg2), patch.object(a, "_start_leader_jobs", AsyncMock()):
        await a._attempt_leadership()  # never took the local lock
    claim = next(c for c in cur.execute.call_args_list if "heartbeat <" in c.args[0])
    assert claim.args[1][-1] is None
