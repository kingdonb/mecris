import pytest

from beeminder_client import BeeminderClient


@pytest.mark.asyncio
async def test_skips_critical_when_road_known_and_due_today_is_zero():
    client = BeeminderClient()
    goals = [
        {
            "slug": "reviewstack",
            "derail_risk": "CRITICAL",
            "safebuf": 0,
            "yaw": -1,
            "beeminder_road_today": 10.0,
            "beeminder_due_today": 0,
            "current_value": 10.0,
            "target_value": 0.0,
        }
    ]

    emergencies = await client.get_emergencies(goals)
    assert emergencies == []


@pytest.mark.asyncio
async def test_keeps_critical_when_due_today_is_positive_or_road_unknown():
    client = BeeminderClient()
    goals = [
        {
            "slug": "due-now",
            "derail_risk": "CRITICAL",
            "safebuf": 0,
            "yaw": 1,
            "beeminder_road_today": 100.0,
            "beeminder_due_today": 10,
            "current_value": 90.0,
            "target_value": 100.0,
        },
        {
            "slug": "unknown-road",
            "derail_risk": "CRITICAL",
            "safebuf": 0,
            "yaw": None,
            "beeminder_road_today": None,
            "beeminder_due_today": 0,
            "current_value": 0.0,
            "target_value": 0.0,
        },
    ]

    emergencies = await client.get_emergencies(goals)
    slugs = [e["goal_slug"] for e in emergencies]
    assert slugs == ["due-now", "unknown-road"]
    assert emergencies[0]["suggested_action"] == "Add 10.0 units"
    assert emergencies[1]["suggested_action"] == "Data entry required"


@pytest.mark.asyncio
async def test_warning_and_caution_keep_alert_with_no_action_today():
    client = BeeminderClient()
    goals = [
        {
            "slug": "ellinika",
            "derail_risk": "CAUTION",
            "safebuf": 2,
            "yaw": 1,
            "beeminder_road_today": 46000.0,
            "beeminder_due_today": 0,
            "current_value": 46168.0,
            "target_value": 46000.0,
        },
        {
            "slug": "reviewstack",
            "derail_risk": "WARNING",
            "safebuf": 1,
            "yaw": -1,
            "beeminder_road_today": 100.0,
            "beeminder_due_today": 0,
            "current_value": 12.0,
            "target_value": 0.0,
        },
    ]

    emergencies = await client.get_emergencies(goals)
    by_slug = {e["goal_slug"]: e for e in emergencies}
    assert set(by_slug.keys()) == {"ellinika", "reviewstack"}
    assert by_slug["ellinika"]["suggested_action"] == "No action required today"
    assert by_slug["reviewstack"]["suggested_action"] == "No action required today"
