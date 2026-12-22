"""
Tests for POST /internal/cloud-sync on the MCP server's HTTP bridge.

The endpoint answers 202 at once and runs the sync in the background, so the phone is
never held while Clozemaster is scraped. (Until 2026-12-21 these tests described an
older endpoint that waited for the sync, and CI skipped the file.)
"""

import json
import logging
import sys

import pytest
from unittest.mock import patch, AsyncMock


def _make_mcp_importable():
    """Patch env + psycopg2 so mcp_server can be imported without a real DB."""
    return [
        patch.dict("os.environ", {"NEON_DB_URL": "postgres://fake", "DEFAULT_USER_ID": "test-user"}),
        patch("psycopg2.connect"),
    ]


@pytest.mark.asyncio
async def test_cloud_sync_answers_202_without_waiting_for_the_sync():
    sys.modules.pop("mcp_server", None)
    env_patch, db_patch = _make_mcp_importable()
    with env_patch, db_patch:
        import mcp_server
        background = AsyncMock()
        with patch.object(mcp_server, "_run_cloud_sync_background", background), \
             patch.object(mcp_server.asyncio, "create_task") as create_task:
            result = await mcp_server.trigger_cloud_sync_endpoint(user_id="test-user")
            create_task.call_args.args[0].close()  # the coroutine is never run here

    assert result.status_code == 202
    assert result.headers["Retry-After"] == "30"
    assert json.loads(result.body)["status"] == "accepted"
    background.assert_called_once_with("test-user")
    create_task.assert_called_once()


@pytest.mark.asyncio
async def test_background_sync_runs_sync_all_for_the_user():
    sys.modules.pop("mcp_server", None)
    env_patch, db_patch = _make_mcp_importable()
    with env_patch, db_patch:
        import mcp_server
        with patch.object(mcp_server, "language_sync_service") as service:
            service.sync_all = AsyncMock(return_value={"synced": 3})
            await mcp_server._run_cloud_sync_background("test-user")
    service.sync_all.assert_awaited_once_with(user_id="test-user")


@pytest.mark.asyncio
async def test_background_sync_failure_is_logged_not_raised(caplog):
    sys.modules.pop("mcp_server", None)
    env_patch, db_patch = _make_mcp_importable()
    with env_patch, db_patch:
        import mcp_server
        with patch.object(mcp_server, "language_sync_service") as service, \
             patch.object(mcp_server, "logger") as log:
            service.sync_all = AsyncMock(side_effect=RuntimeError("Clozemaster scraper down"))
            await mcp_server._run_cloud_sync_background("test-user")  # must not raise
    assert "Clozemaster scraper down" in log.error.call_args.args[0]
