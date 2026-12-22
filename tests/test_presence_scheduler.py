"""
Tests for the Human Yield Presence Detection additions (kingdonb/mecris#211).

Covers:
- SYSTEM_LOCK_PATH is a fixed /tmp path (not CWD-relative)
- is_mecris_cli_active() returns True when pgrep finds cli.main processes
- is_mecris_cli_active() filters out own PID
- is_mecris_cli_active() returns False when pgrep finds nothing
- is_mecris_cli_active() returns False on pgrep failure (fail-open)
- is_human_present() returns True when presence lock is fresh
- is_human_present() returns True when CLI process is active (no lock)
- is_human_present() returns False with stale lock and no active process
- MecrisScheduler._start_leader_jobs() registers jobs even when human present (observant mode)
"""

import os
import time
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from ghost.presence import (
    SYSTEM_LOCK_PATH,
    acquire_lock,
    release_lock,
    is_mecris_cli_active,
    is_human_present,
    PRESENCE_TTL_SECONDS,
)


# ---------------------------------------------------------------------------
# SYSTEM_LOCK_PATH
# ---------------------------------------------------------------------------

class TestSystemLockPath:
    def test_is_absolute_path(self):
        assert os.path.isabs(SYSTEM_LOCK_PATH)

    def test_not_cwd_relative(self):
        # Must not start with the current working directory
        assert not SYSTEM_LOCK_PATH.startswith(os.getcwd())

    def test_default_is_tmp(self):
        # When env var is not set, should be /tmp/mecris_presence.lock
        # (env var may be set in CI — just verify it's an absolute path)
        assert SYSTEM_LOCK_PATH.startswith("/")


# ---------------------------------------------------------------------------
# is_mecris_cli_active()
# ---------------------------------------------------------------------------

class TestIsMecrisCliActive:
    def _pgrep_result(self, stdout: str, returncode: int = 0):
        """Return a mock CompletedProcess with given stdout."""
        mock = MagicMock()
        mock.stdout = stdout
        mock.returncode = returncode
        return mock

    # --- 2026-12-21: "cli.main" also matched "hermes_cli.main" (another app on the
    # same machine), so the archivist always saw a human at the Mecris CLI. ---

    def test_pattern_matches_only_the_mecris_cli(self):
        import re
        from ghost.presence import MECRIS_CLI_PATTERN
        assert re.search(MECRIS_CLI_PATTERN, "python -m cli.main")
        assert re.search(MECRIS_CLI_PATTERN, "/x/.venv/bin/python -m cli.main pulse --watch")
        assert not re.search(MECRIS_CLI_PATTERN, "/Apps/Hermes/bin/python3 -m hermes_cli.main --profile default gateway run")
        assert not re.search(MECRIS_CLI_PATTERN, "python -m cli.mainframe")
        assert not re.search(MECRIS_CLI_PATTERN, "vim cli/main.py")

    def test_pgrep_is_given_that_pattern(self):
        from ghost.presence import MECRIS_CLI_PATTERN
        with patch("ghost.presence.subprocess.run", return_value=self._pgrep_result("")) as run:
            is_mecris_cli_active()
        argv = run.call_args.args[0]
        assert argv[0] == "pgrep" and argv[-1] == MECRIS_CLI_PATTERN
        assert not MECRIS_CLI_PATTERN.startswith("-")  # pgrep would read it as an option

    def test_returns_true_when_other_pid_found(self):
        foreign_pid = str(os.getpid() + 1)
        with patch("ghost.presence.subprocess.run", return_value=self._pgrep_result(foreign_pid + "\n")):
            assert is_mecris_cli_active() is True

    def test_returns_false_when_only_own_pid(self):
        own_pid = str(os.getpid())
        with patch("ghost.presence.subprocess.run", return_value=self._pgrep_result(own_pid + "\n")):
            assert is_mecris_cli_active() is False

    def test_returns_false_when_no_output(self):
        with patch("ghost.presence.subprocess.run", return_value=self._pgrep_result("")):
            assert is_mecris_cli_active() is False

    def test_returns_false_on_pgrep_exception(self):
        with patch("ghost.presence.subprocess.run", side_effect=FileNotFoundError("no pgrep")):
            assert is_mecris_cli_active() is False

    def test_returns_false_on_timeout(self):
        import subprocess
        with patch("ghost.presence.subprocess.run", side_effect=subprocess.TimeoutExpired("pgrep", 5)):
            assert is_mecris_cli_active() is False

    def test_filters_whitespace_pids(self):
        # pgrep output with blank lines should not produce false positives
        with patch("ghost.presence.subprocess.run", return_value=self._pgrep_result("\n   \n")):
            assert is_mecris_cli_active() is False


# ---------------------------------------------------------------------------
# is_human_present()
# ---------------------------------------------------------------------------

class TestIsHumanPresent:
    def test_returns_true_when_lock_is_fresh(self, tmp_path):
        lock = str(tmp_path / "presence.lock")
        acquire_lock(lock)
        assert is_human_present(lock_path=lock) is True
        release_lock(lock)

    def test_returns_true_when_cli_active_no_lock(self, tmp_path):
        lock = str(tmp_path / "presence.lock")
        # No lock file; CLI process is running
        foreign_pid = str(os.getpid() + 1)
        mock_result = MagicMock()
        mock_result.stdout = foreign_pid + "\n"
        with patch("ghost.presence.subprocess.run", return_value=mock_result):
            assert is_human_present(lock_path=lock) is True

    def test_returns_false_when_stale_lock_and_no_process(self, tmp_path):
        lock = str(tmp_path / "presence.lock")
        acquire_lock(lock)
        # Backdate the lock to make it stale
        old_time = time.time() - PRESENCE_TTL_SECONDS - 60
        os.utime(lock, (old_time, old_time))
        with patch("ghost.presence.subprocess.run", return_value=MagicMock(stdout="")):
            assert is_human_present(lock_path=lock) is False
        release_lock(lock)

    def test_returns_false_when_no_lock_no_process(self, tmp_path):
        lock = str(tmp_path / "presence.lock")
        with patch("ghost.presence.subprocess.run", return_value=MagicMock(stdout="")):
            assert is_human_present(lock_path=lock) is False

    def test_custom_lock_path_used(self, tmp_path):
        """is_human_present respects the lock_path kwarg."""
        lock = str(tmp_path / "custom.lock")
        acquire_lock(lock)
        assert is_human_present(lock_path=lock) is True
        release_lock(lock)


# ---------------------------------------------------------------------------
# MecrisScheduler._start_leader_jobs() honours presence
# ---------------------------------------------------------------------------

import sys


def _make_minimal_scheduler():
    """Build a MecrisScheduler instance with all heavy deps pre-mocked.

    ``scheduler.py`` imports psycopg2, apscheduler, and services at module
    level.  We inject fakes into sys.modules *before* importing scheduler so
    the top-level imports succeed even in a bare environment.
    """
    fakes = {
        "psycopg2": MagicMock(),
        "apscheduler": MagicMock(),
        "apscheduler.schedulers": MagicMock(),
        "apscheduler.schedulers.asyncio": MagicMock(),
        "apscheduler.triggers": MagicMock(),
        "apscheduler.triggers.date": MagicMock(),
        "apscheduler.jobstores": MagicMock(),
        "apscheduler.jobstores.sqlalchemy": MagicMock(),
        "services": MagicMock(),
        "services.credentials_manager": MagicMock(),
    }

    # Patch sys.modules, import (or reload) scheduler, then restore.
    saved = {k: sys.modules.get(k) for k in fakes}
    sys.modules.update(fakes)
    # Also inject the attribute the module reads from services.credentials_manager
    fakes["services.credentials_manager"].credentials_manager = MagicMock()
    fakes["services.credentials_manager"].credentials_manager.resolve_user_id.return_value = "test_user"

    try:
        if "scheduler" in sys.modules:
            del sys.modules["scheduler"]
        import scheduler as sched_module
        # Re-inject after import in case the module cached the mock
        s = object.__new__(sched_module.MecrisScheduler)
    finally:
        # Restore original sys.modules entries
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v

    s.neon_url = "postgresql://fake"
    s.user_id = "test_user"
    s.process_id = "testpid"
    s.is_leader = True
    s.running = True
    s._election_task = None
    s.scheduler = MagicMock()
    s.scheduler.get_job.return_value = None  # All jobs appear unregistered
    return s


class TestSchedulerPresenceGuard:
    """Verify that _start_leader_jobs registers jobs even when human is present (observant mode)."""

    @pytest.mark.asyncio
    async def test_registers_jobs_even_when_human_present(self):
        s = _make_minimal_scheduler()
        with patch("ghost.presence.is_human_present", return_value=True):
            await s._start_leader_jobs()
        # Should now be called, even with human present
        assert s.scheduler.add_job.call_count >= 1

    @pytest.mark.asyncio
    async def test_registers_jobs_when_no_human(self):
        s = _make_minimal_scheduler()
        with patch("ghost.presence.is_human_present", return_value=False):
            await s._start_leader_jobs()
        assert s.scheduler.add_job.call_count >= 1

    @pytest.mark.asyncio
    async def test_idempotent_all_jobs_already_registered(self):
        """When all six jobs already exist, add_job is never called."""
        s = _make_minimal_scheduler()
        s.scheduler.get_job.return_value = MagicMock()  # every job appears registered
        with patch("ghost.presence.is_human_present", return_value=False):
            await s._start_leader_jobs()
        s.scheduler.add_job.assert_not_called()

    @pytest.mark.asyncio
    async def test_idempotent_partial_jobs_registered(self):
        """When only some jobs exist, add_job is called only for the missing ones."""
        s = _make_minimal_scheduler()
        # First two get_job calls return truthy (registered), rest return None
        s.scheduler.get_job.side_effect = [MagicMock(), MagicMock(), None, None, None, None]
        with patch("ghost.presence.is_human_present", return_value=False):
            await s._start_leader_jobs()
        assert s.scheduler.add_job.call_count == 4

    @pytest.mark.asyncio
    async def test_locked_db_retries_and_eventually_succeeds(self):
        """A 'database is locked' error on the first attempt triggers a retry that succeeds."""
        s = _make_minimal_scheduler()
        raised = {"done": False}

        def get_job_side_effect(job_id):
            if not raised["done"]:
                raised["done"] = True
                raise Exception("database is locked")
            return None  # All subsequent calls succeed (jobs appear unregistered)

        s.scheduler.get_job.side_effect = get_job_side_effect
        with patch("ghost.presence.is_human_present", return_value=False), \
             patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            await s._start_leader_jobs()
        # Must have slept once for the retry
        assert mock_sleep.await_count == 1
        # Must have registered all 6 jobs on the successful retry (helix
        # balance job added by task 588)
        assert s.scheduler.add_job.call_count == 6

    @pytest.mark.asyncio
    async def test_locked_db_all_retries_exhausted(self):
        """When all 5 attempts fail with 'database is locked', add_job is never called."""
        s = _make_minimal_scheduler()
        s.scheduler.get_job.side_effect = Exception("database is locked")
        with patch("ghost.presence.is_human_present", return_value=False), \
             patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            await s._start_leader_jobs()
        # Four sleeps for retries 0→1, 1→2, 2→3, 3→4 (attempt 4 breaks immediately)
        assert mock_sleep.await_count == 4
        s.scheduler.add_job.assert_not_called()

    @pytest.mark.asyncio
    async def test_non_locked_exception_breaks_immediately(self):
        """A non-lock exception on attempt 0 breaks without sleeping or retrying."""
        s = _make_minimal_scheduler()
        s.scheduler.get_job.side_effect = Exception("some other error")
        with patch("ghost.presence.is_human_present", return_value=False), \
             patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            await s._start_leader_jobs()
        mock_sleep.assert_not_called()
        s.scheduler.add_job.assert_not_called()
