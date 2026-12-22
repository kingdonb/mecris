"""The leader's background jobs fire, and each one is off until it is switched on.

Until 2026-12-21 every job asked `from mcp_server import scheduler` whether it was the
leader. The server runs as `python mcp_server.py`, so that import loaded a second copy
of the module whose scheduler never leads, and every job returned at once. Nothing had
run for months. Owner decision 2026-12-21: keep the jobs on the schedule, make them
really fire, log each firing with the names of the keys it could use, and keep each
job's work off until it is switched on by name.
"""
import logging
import os
import re
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import scheduler as sched

JOBS = {
    "reminder": lambda: sched._global_reminder_job("trigger_reminder_check", "u1"),
    "language_sync": lambda: sched._global_language_sync_job("u1"),
    "walk_sync": lambda: sched._global_walk_sync_job("u1"),
    "helix_balance": lambda: sched._global_helix_balance_job("u1"),
    "cooperative_monitor": lambda: sched._global_cooperative_monitor_job("u1"),
    "archivist": lambda: sched._global_archivist_job("u1"),
}


@pytest.fixture
def leader(monkeypatch):
    """This process leads; MECRIS_LEADER_JOBS is unset."""
    lead = MagicMock()
    lead.is_leader = True
    monkeypatch.setattr(sched, "_ACTIVE_LEADER", lead, raising=False)
    monkeypatch.delenv("MECRIS_LEADER_JOBS", raising=False)
    return lead


def test_every_job_is_listed_and_off_by_default(monkeypatch):
    monkeypatch.delenv("MECRIS_LEADER_JOBS", raising=False)
    assert set(sched.LEADER_JOBS) == set(JOBS)
    assert sched.enabled_leader_jobs() == frozenset()


def test_jobs_are_switched_on_by_name(monkeypatch):
    monkeypatch.setenv("MECRIS_LEADER_JOBS", "archivist, walk_sync,nonsense")
    assert sched.enabled_leader_jobs() == frozenset({"archivist", "walk_sync"})
    monkeypatch.setenv("MECRIS_LEADER_JOBS", "all")
    assert sched.enabled_leader_jobs() == frozenset(JOBS)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(JOBS))
async def test_a_job_fires_on_the_leader_without_asking_mcp_server(name, leader, caplog):
    """The real bug: no mcp_server module is consulted to decide leadership."""
    poisoned = MagicMock()
    poisoned.scheduler.is_leader = False  # what the second module copy always said
    with patch.dict(sys.modules, {"mcp_server": poisoned}), \
         caplog.at_level(logging.INFO, logger="mecris.scheduler"):
        await JOBS[name]()
    assert any(f"Leader job {name} fired" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(JOBS))
async def test_a_job_that_is_off_does_no_work(name, leader, caplog):
    mcp = MagicMock()
    mcp.trigger_reminder_check = AsyncMock()
    mcp.language_sync_service.sync_all = AsyncMock()
    archivist = MagicMock()
    archivist.run = AsyncMock()
    helix = MagicMock()
    with patch.dict(sys.modules, {"mcp_server": mcp, "ghost.archivist": archivist,
                                   "scripts.helix_balance_scraper": helix}), \
         patch.dict(os.environ, {"NEON_DB_URL": "postgres://fake"}), \
         patch("scheduler.psycopg2") as pg, \
         caplog.at_level(logging.INFO, logger="mecris.scheduler"):
        await JOBS[name]()
    pg.connect.assert_not_called()
    mcp.trigger_reminder_check.assert_not_called()
    mcp.language_sync_service.sync_all.assert_not_called()
    mcp.get_user_beeminder_client.assert_not_called()
    archivist.run.assert_not_called()
    assert helix.mock_calls == []
    assert any(f"Leader job {name} fired: off" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_a_job_does_not_fire_on_a_standby(monkeypatch, caplog):
    standby = MagicMock()
    standby.is_leader = False
    for active in (None, standby):
        monkeypatch.setattr(sched, "_ACTIVE_LEADER", active, raising=False)
        with caplog.at_level(logging.INFO, logger="mecris.scheduler"):
            await sched._global_archivist_job("u1")
    assert not any("fired" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_the_firing_names_its_keys_and_never_their_values(leader, monkeypatch, caplog):
    monkeypatch.setenv("NEON_DB_URL", "postgres://user:hunter2@host/db")
    monkeypatch.setenv("BEEMINDER_AUTH_TOKEN", "s3cr3t-token-value")
    monkeypatch.delenv("BEEMINDER_USERNAME", raising=False)
    with caplog.at_level(logging.INFO, logger="mecris.scheduler"):
        await sched._global_walk_sync_job("u1")
    line = next(r.getMessage() for r in caplog.records if "Leader job walk_sync fired" in r.getMessage())
    assert re.search(r"keys set: [^;]*NEON_DB_URL", line)
    assert re.search(r"keys set: [^;]*BEEMINDER_AUTH_TOKEN", line)
    assert re.search(r"keys not set: [^;]*BEEMINDER_USERNAME", line)
    assert "hunter2" not in line and "s3cr3t" not in line and "u1" not in line


@pytest.mark.asyncio
async def test_a_job_switched_on_does_its_work(leader, monkeypatch):
    monkeypatch.setenv("MECRIS_LEADER_JOBS", "archivist")
    archivist = MagicMock()
    archivist.run = AsyncMock()
    with patch.dict(sys.modules, {"ghost": MagicMock(), "ghost.archivist": archivist}):
        await sched._global_archivist_job("u1")
    archivist.run.assert_called_once_with(user_id="u1")


def test_starting_leader_jobs_records_the_leader(tmp_path):
    src = Path(sched.__file__).read_text()
    start = src[src.index("async def _start_leader_jobs"):src.index("def _stop_leader_jobs")]
    assert "_ACTIVE_LEADER = self" in start


def test_a_script_run_server_is_importable_as_mcp_server():
    """`python mcp_server.py` is `__main__`; jobs that import mcp_server must get that module."""
    src = (Path(sched.__file__).parent / "mcp_server.py").read_text()
    alias = src.index('sys.modules.setdefault("mcp_server", sys.modules[__name__])')
    first_project_import = min(src.index(m) for m in ("\nfrom scheduler import", "\nfrom services") if m in src)
    assert alias < first_project_import
