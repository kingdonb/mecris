import pytest
from unittest.mock import MagicMock, patch, AsyncMock, call
from datetime import datetime
import zoneinfo
from scripts.clozemaster_scraper import sync_clozemaster_to_beeminder


@pytest.fixture
def mock_scraper():
    with patch("scripts.clozemaster_scraper.ClozemasterScraper") as mock:
        instance = mock.return_value
        instance.login = AsyncMock(return_value=True)
        instance.close = AsyncMock()
        instance.get_review_forecast = AsyncMock()
        yield instance


@pytest.fixture
def mock_beeminder():
    with patch("scripts.clozemaster_scraper.BeeminderClient") as mock:
        instance = mock.return_value
        instance.get_all_goals = AsyncMock()
        instance.get_goal_datapoints = AsyncMock()
        instance.add_datapoint = AsyncMock(return_value=True)
        instance.close = AsyncMock()
        yield instance


@pytest.mark.asyncio
async def test_clozemaster_sync_pushes_with_requestid(mock_scraper, mock_beeminder):
    """add_datapoint is always called with a deterministic requestid."""
    mock_scraper.get_review_forecast.side_effect = [
        {"today": 2600, "tomorrow": 5, "next_7_days": 100},
        {"today": 10, "tomorrow": 1, "next_7_days": 5}
    ]
    mock_beeminder.get_all_goals.return_value = [{"slug": "reviewstack"}]
    await sync_clozemaster_to_beeminder(dry_run=False)

    assert mock_beeminder.add_datapoint.call_count == 1
    _, kwargs = mock_beeminder.add_datapoint.call_args
    assert "requestid" in kwargs
    assert kwargs["requestid"].startswith("reviewstack-")


@pytest.mark.asyncio
async def test_clozemaster_sync_requestid_format(mock_scraper, mock_beeminder):
    """requestid is {goal_slug}-{YYYY-MM-DD} in Eastern time."""
    mock_scraper.get_review_forecast.side_effect = [
        {"today": 42, "tomorrow": 0, "next_7_days": 0},
        {"today": 0, "tomorrow": 0, "next_7_days": 0}
    ]
    mock_beeminder.get_all_goals.return_value = [{"slug": "reviewstack"}]
    eastern = zoneinfo.ZoneInfo("US/Eastern")
    expected_date = datetime.now(eastern).strftime("%Y-%m-%d")
    expected_requestid = f"reviewstack-{expected_date}"

    await sync_clozemaster_to_beeminder(dry_run=False)

    _, kwargs = mock_beeminder.add_datapoint.call_args
    assert kwargs["requestid"] == expected_requestid


@pytest.mark.asyncio
async def test_clozemaster_sync_does_not_prefetch_datapoints(mock_scraper, mock_beeminder):
    """get_goal_datapoints is never called — requestid handles deduplication server-side."""
    mock_scraper.get_review_forecast.side_effect = [
        {"today": 2600, "tomorrow": 5, "next_7_days": 100},
        {"today": 0, "tomorrow": 0, "next_7_days": 0}
    ]
    mock_beeminder.get_all_goals.return_value = [{"slug": "reviewstack"}]
    await sync_clozemaster_to_beeminder(dry_run=False)

    assert mock_beeminder.get_goal_datapoints.call_count == 0


@pytest.mark.asyncio
async def test_clozemaster_sync_dry_run_no_push(mock_scraper, mock_beeminder):
    """Dry run skips both the push and requestid generation."""
    mock_scraper.get_review_forecast.side_effect = [
        {"today": 2600, "tomorrow": 5, "next_7_days": 100},
        {"today": 0, "tomorrow": 0, "next_7_days": 0}
    ]
    mock_beeminder.get_all_goals.return_value = [{"slug": "reviewstack"}]
    results = await sync_clozemaster_to_beeminder(dry_run=True)

    assert results["arabic"]["count"] == 2600
    assert mock_beeminder.add_datapoint.call_count == 0


@pytest.mark.asyncio
async def test_clozemaster_sync_skips_unknown_goal(mock_scraper, mock_beeminder):
    """Goals not on Beeminder are skipped without calling add_datapoint."""
    mock_scraper.get_review_forecast.side_effect = [
        {"today": 2600, "tomorrow": 5, "next_7_days": 100},
        {"today": 0, "tomorrow": 0, "next_7_days": 0}
    ]
    mock_beeminder.get_all_goals.return_value = []  # reviewstack not present
    await sync_clozemaster_to_beeminder(dry_run=False)

    assert mock_beeminder.add_datapoint.call_count == 0


GOOD = {"today": 12, "tomorrow": 1, "next_7_days": 5}


@pytest.mark.asyncio
async def test_failed_read_is_neither_pushed_nor_stored(mock_scraper, mock_beeminder, monkeypatch):
    """A failed Arabic read leaves Beeminder, the database and the results alone; Greek still syncs."""
    monkeypatch.setenv("NEON_DB_URL", "postgres://fake")
    mock_scraper.get_review_forecast.side_effect = [None, dict(GOOD)]
    mock_beeminder.get_all_goals.return_value = [{"slug": "reviewstack"}]
    with patch("psycopg2.connect") as connect:
        results = await sync_clozemaster_to_beeminder(dry_run=False)

    mock_beeminder.add_datapoint.assert_not_called()
    connect.assert_not_called()
    assert set(results) == {"greek"}
    assert results["greek"]["count"] == 12


@pytest.mark.asyncio
async def test_failed_greek_read_does_not_stop_arabic(mock_scraper, mock_beeminder):
    mock_scraper.get_review_forecast.side_effect = [dict(GOOD), None]
    mock_beeminder.get_all_goals.return_value = [{"slug": "reviewstack"}]
    with patch("psycopg2.connect"):
        results = await sync_clozemaster_to_beeminder(dry_run=False)

    assert mock_beeminder.add_datapoint.call_args.args == ("reviewstack", 12.0)
    assert set(results) == {"arabic"}


@pytest.mark.asyncio
async def test_real_zero_is_still_pushed(mock_scraper, mock_beeminder):
    mock_scraper.get_review_forecast.side_effect = [
        {"today": 0, "tomorrow": 0, "next_7_days": 0}, dict(GOOD)]
    mock_beeminder.get_all_goals.return_value = [{"slug": "reviewstack"}]
    with patch("psycopg2.connect"):
        await sync_clozemaster_to_beeminder(dry_run=False)

    assert mock_beeminder.add_datapoint.call_args.args == ("reviewstack", 0.0)


@pytest.mark.asyncio
async def test_service_reports_failure_and_stores_nothing_when_every_read_fails(mock_scraper, mock_beeminder):
    from services.language_sync_service import LanguageSyncService

    mock_scraper.get_review_forecast.side_effect = [None, None]
    mock_beeminder.get_all_goals.return_value = [{"slug": "reviewstack"}]
    service = LanguageSyncService(mock_beeminder)
    service.neon_url = "postgres://fake"
    with patch("usage_tracker.UsageTracker") as tracker, patch.object(service, "_update_neon_db") as store:
        tracker.return_value.resolve_user_id.return_value = "test-user"
        result = await service.sync_all(user_id="test-user")

    assert result["success"] is False
    store.assert_not_called()
    mock_beeminder.add_datapoint.assert_not_called()
