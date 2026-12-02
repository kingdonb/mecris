"""#393: the budget follows the Helix monthly grant and rolls over by itself.

The period is the wallet's own (subscription_current_period_start..end), so it
never goes stale. "Used" is what the balance dropped since the period started,
inflows excluded. An optional balance target (e.g. $500 by 2026-12-31, later
$0 by a set date) gives the daily pace needed to get there.
"""
from datetime import datetime, timezone

import pytest

import usage_tracker
from scripts.helix_balance_scraper import sum_burn

UTC = timezone.utc
START = datetime(2026, 11, 17, 22, 21, 23, tzinfo=UTC)
END = datetime(2026, 12, 17, 22, 21, 23, tzinfo=UTC)
NOW = datetime(2026, 11, 20, 15, 0, tzinfo=UTC)


def evaluate(**kw):
    args = dict(grant=100.0, period_start=START, period_end=END, burned=12.5, balance=619.43, now=NOW)
    args.update(kw)
    return usage_tracker.evaluate_helix_grant(**args)


class TestSumBurn:
    def test_drops_add_up(self):
        assert sum_burn([631.93, 630.0, 627.5]) == pytest.approx(4.43)

    def test_inflows_are_not_burn(self):
        assert sum_burn([531.93, 631.93, 630.93]) == pytest.approx(1.0)

    def test_too_few_readings_burn_nothing(self):
        assert sum_burn([]) == 0
        assert sum_burn([500.0]) == 0


class TestEvaluateHelixGrant:
    def test_the_period_is_the_wallets(self):
        out = evaluate()
        assert out["source_type"] == "helix_grant"
        assert out["period_start"] == "2026-11-17"
        assert out["period_end"] == "2026-12-17"
        assert out["period_expired"] is False

    def test_used_and_remaining_come_from_the_burn(self):
        out = evaluate(burned=12.5)
        assert out["total_budget"] == 100.0
        assert out["used_budget"] == 12.5
        assert out["remaining_budget"] == 87.5

    def test_spending_more_than_the_grant_is_fine(self):
        out = evaluate(burned=130.0)
        assert out["remaining_budget"] == 0
        assert out["used_budget"] == 130.0
        assert out["budget_health"] == "GOOD"
        assert out["alerts"] == []

    def test_days_remaining_counts_to_the_next_grant(self):
        assert evaluate()["days_remaining"] == 28  # 11-20 15:00 to 12-17 22:21 UTC, rounded up

    def test_no_spend_pressure_alerts(self):
        out = evaluate(burned=0.0)
        assert out["alerts"] == [] and out["budget_health"] == "GOOD"

    def test_balance_is_reported(self):
        assert evaluate()["helix_balance"] == 619.43

    def test_no_target_means_no_pace(self):
        out = evaluate()
        assert out["target"] is None and out["target_pace_per_day"] is None

    def test_target_pace_counts_the_grants_still_to_land(self):
        # $619.43 now; grants on 12-17 land before 12-31; reach $500 by 12-31.
        out = evaluate(target_balance=500.0, target_date=datetime(2026, 12, 31, tzinfo=UTC).date())
        assert out["target"] == {"balance": 500.0, "date": "2026-12-31", "grants_before": 1}
        # (619.43 + 100 - 500) / 41 days (11-20 to 12-31)
        assert out["target_pace_per_day"] == pytest.approx(5.35, abs=0.005)

    def test_zero_target_six_months_out(self):
        out = evaluate(target_balance=0.0, target_date=datetime(2027, 6, 16, tzinfo=UTC).date())
        # grants on 12-17, 1-17 ... 5-17: 6 of them before 6-16
        assert out["target"]["grants_before"] == 6
        assert out["target_pace_per_day"] == pytest.approx((619.43 + 600) / 208, abs=0.01)

    def test_a_target_already_met_needs_no_pace(self):
        out = evaluate(balance=450.0, target_balance=500.0, target_date=datetime(2026, 11, 30, tzinfo=UTC).date())
        assert out["target_pace_per_day"] == 0

    def test_a_past_target_date_is_ignored(self):
        out = evaluate(target_balance=500.0, target_date=datetime(2026, 11, 1, tzinfo=UTC).date())
        assert out["target"] is None and out["target_pace_per_day"] is None

    def test_unknown_balance_or_burn_says_so(self):
        out = evaluate(balance=None, burned=None)
        assert out["helix_balance"] is None
        assert out["used_budget"] is None and out["remaining_budget"] is None
        assert out["budget_health"] == "UNKNOWN"


def test_helix_grant_is_a_source_type():
    assert "helix_grant" in usage_tracker.SOURCE_TYPES


# --- migration v11 ---------------------------------------------------------------

def test_migration_v11_widens_the_check_and_touches_no_rows():
    from unittest.mock import MagicMock
    from scripts import migrate_v11_helix_grant_budget as m
    conn = MagicMock()
    cur = conn.cursor.return_value
    m.migrate(conn)
    sql = " ".join(c.args[0] for c in cur.execute.call_args_list)
    assert "DROP CONSTRAINT IF EXISTS budget_tracking_source_type_check" in sql
    for v in ("api_credit", "subscription", "retired", "helix_grant"):
        assert f"'{v}'" in sql
    for forbidden in ("UPDATE ", "DELETE ", "TRUNCATE ", "DROP TABLE", "DROP COLUMN"):
        assert forbidden not in sql.upper()
    conn.commit.assert_called_once()


def test_migration_v11_rolls_back_on_failure():
    from unittest.mock import MagicMock
    from scripts import migrate_v11_helix_grant_budget as m
    conn = MagicMock()
    conn.cursor.return_value.execute.side_effect = [None, RuntimeError("boom")]
    with pytest.raises(RuntimeError):
        m.migrate(conn)
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()


# --- get_budget_status dispatch --------------------------------------------------

def _tracker(row):
    from unittest.mock import MagicMock
    tracker = usage_tracker.UsageTracker.__new__(usage_tracker.UsageTracker)
    tracker.neon_url = "postgres://fake"
    tracker.user_id = "test-user"
    tracker._use_neon = True
    tracker._db_initialized = True
    tracker.resolve_user_id = lambda user_id=None: user_id or "test-user"
    cur = MagicMock()
    cur.fetchone.side_effect = [row, {"sum": 0}, {"sum": 0}]
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    return tracker, conn


HELIX_ROW = {"total_budget": 100.0, "remaining_budget": 20.72, "budget_period_start": "2025-11-22",
             "budget_period_end": "2026-10-07", "source_type": "helix_grant", "plan": None,
             "monthly_price_usd": None}


def test_get_budget_status_reads_the_wallet_period_for_a_helix_grant(monkeypatch):
    from unittest.mock import patch
    from scripts import helix_billing, helix_balance_scraper
    monkeypatch.setattr(helix_billing, "get_wallet", lambda force=False: {
        "balance": 619.43, "period_start": START.timestamp(), "period_end": END.timestamp()})
    seen = {}
    def burned(user_id, start):
        seen["args"] = (user_id, start)
        return 12.5
    monkeypatch.setattr(helix_balance_scraper, "burned_since", burned)
    monkeypatch.setattr(helix_balance_scraper, "_fetch_last_ok_row", lambda user_id: None)
    monkeypatch.setenv("HELIX_TARGET_BALANCE", "500")
    monkeypatch.setenv("HELIX_TARGET_DATE", "2099-12-31")
    tracker, conn = _tracker(dict(HELIX_ROW))
    with patch("psycopg2.connect", return_value=conn):
        status = tracker.get_budget_status("test-user")
    assert status["source_type"] == "helix_grant"
    assert status["period_start"] == "2026-11-17" and status["period_end"] == "2026-12-17"
    # tracked against the owner's $150 spend target; the $100 grant is the minimum
    assert status["total_budget"] == 150.0 and status["monthly_floor"] == 100.0
    assert status["used_budget"] == 12.5 and status["remaining_budget"] == 137.5
    assert status["period_expired"] is False  # the stored 2026-10-07 end is not used
    assert seen["args"] == ("test-user", START)
    assert status["target"]["balance"] == 500.0


def test_helix_grant_without_a_wallet_is_unknown_not_stale(monkeypatch):
    from unittest.mock import patch
    from scripts import helix_billing
    monkeypatch.setattr(helix_billing, "get_wallet", lambda force=False: None)
    tracker, conn = _tracker(dict(HELIX_ROW))
    with patch("psycopg2.connect", return_value=conn):
        status = tracker.get_budget_status("test-user")
    assert status["source_type"] == "helix_grant"
    assert status["budget_health"] == "UNKNOWN"
    assert status["period_expired"] is False
    assert status["alerts"] == []


# --- narrator text ----------------------------------------------------------------

def _status(**kw):
    s = evaluate(**kw)
    return s


def test_phrase_without_a_target():
    import importlib, sys
    from unittest.mock import patch
    sys.modules.pop("mcp_server", None)
    with patch.dict("os.environ", {"NEON_DB_URL": "postgres://fake"}), patch("psycopg2.connect"):
        import mcp_server
        phrase, rec = mcp_server._helix_budget_text(_status())
    sys.modules.pop("mcp_server", None)
    assert phrase == "Budget: Helix $12.50 of $100 used this period, 28 days to the next grant (balance $619.43)"
    assert rec is None


def test_phrase_with_a_target_recommends_the_pace_and_flags_the_cap(monkeypatch):
    import sys
    from unittest.mock import patch
    monkeypatch.setenv("HELIX_BURN_CAP", "5")
    sys.modules.pop("mcp_server", None)
    with patch.dict("os.environ", {"NEON_DB_URL": "postgres://fake"}), patch("psycopg2.connect"):
        import mcp_server
        _, rec = mcp_server._helix_budget_text(
            _status(target_balance=500.0, target_date=datetime(2026, 12, 31, tzinfo=UTC).date()))
    sys.modules.pop("mcp_server", None)
    assert rec == ("💸 Helix: about $5.35/day reaches $500 by 2026-12-31 "
                   "(above the $5.00/day burn cap; raise HELIX_BURN_CAP to allow it)")


def test_unknown_helix_budget_phrase():
    import sys
    from unittest.mock import patch
    sys.modules.pop("mcp_server", None)
    with patch.dict("os.environ", {"NEON_DB_URL": "postgres://fake"}), patch("psycopg2.connect"):
        import mcp_server
        phrase, rec = mcp_server._helix_budget_text(_status(balance=None, burned=None))
    sys.modules.pop("mcp_server", None)
    assert phrase == "Budget: Helix grant (wallet unavailable)"
    assert rec is None


# --- the monthly spend target (owner decision 2026-12-01: $150, at least $100) ---

DEC1 = datetime(2026, 12, 1, 23, 0, tzinfo=UTC)  # 16 days to the 12-17 grant


def test_spend_target_is_the_total_and_the_grant_is_the_floor():
    out = evaluate(spend_target=150.0, burned=46.65, now=DEC1)
    assert out["total_budget"] == 150.0
    assert out["remaining_budget"] == 103.35
    assert out["monthly_floor"] == 100.0
    assert out["floor_remaining"] == 53.35
    assert out["days_remaining"] == 16
    assert out["spend_pace_per_day"] == round(103.35 / 16, 2) == 6.46
    assert out["alerts"] == [] and out["budget_health"] == "GOOD"


def test_past_the_floor_and_past_the_target():
    out = evaluate(spend_target=150.0, burned=120.0, now=DEC1)
    assert out["floor_remaining"] == 0.0 and out["spend_pace_per_day"] == round(30 / 16, 2)
    out = evaluate(spend_target=150.0, burned=170.0, now=DEC1)
    assert out["remaining_budget"] == 0.0 and out["spend_pace_per_day"] == 0.0
    assert out["alerts"] == []


def test_balance_target_still_counts_real_grants_not_the_spend_target():
    # the $100 grant, not the $150 target, is what lands on 12-17
    with_target = evaluate(spend_target=150.0, target_balance=500.0,
                           target_date=datetime(2026, 12, 31, tzinfo=UTC).date())
    without = evaluate(target_balance=500.0, target_date=datetime(2026, 12, 31, tzinfo=UTC).date())
    assert with_target["target_pace_per_day"] == without["target_pace_per_day"]


def test_unknown_spend_has_no_pace():
    out = evaluate(spend_target=150.0, burned=None)
    assert out["spend_pace_per_day"] is None and out["floor_remaining"] is None


def _helix_text(status, **env):
    import sys
    from unittest.mock import patch
    sys.modules.pop("mcp_server", None)
    with patch.dict("os.environ", {"NEON_DB_URL": "postgres://fake", **env}), patch("psycopg2.connect"):
        import mcp_server
        out = mcp_server._helix_budget_text(status)
    sys.modules.pop("mcp_server", None)
    return out


def test_phrase_and_recommendation_for_the_spend_target():
    phrase, rec = _helix_text(evaluate(spend_target=150.0, burned=46.65, balance=585.27, now=DEC1))
    assert phrase == "Budget: Helix $46.65 of $150 used this period, 16 days to the next grant (balance $585.27)"
    assert rec == "💸 Helix: about $6.46/day reaches $150 by 2026-12-17 ($53.35 to go to the $100 minimum)"


def test_recommendation_says_when_the_minimum_is_met_and_flags_the_cap():
    _, rec = _helix_text(evaluate(spend_target=150.0, burned=120.0, now=DEC1), HELIX_BURN_CAP="1.5")
    assert rec == ("💸 Helix: about $1.88/day reaches $150 by 2026-12-17 (the $100 minimum is met; "
                   "above the $1.50/day burn cap; raise HELIX_BURN_CAP to allow it)")


def test_no_recommendation_once_the_target_is_reached():
    _, rec = _helix_text(evaluate(spend_target=150.0, burned=151.0, now=DEC1))
    assert rec is None


def test_status_counts_the_drop_since_the_last_logged_reading(monkeypatch):
    from unittest.mock import patch
    from scripts import helix_billing, helix_balance_scraper
    monkeypatch.setattr(helix_billing, "get_wallet", lambda force=False: {
        "balance": 585.27, "period_start": START.timestamp(), "period_end": END.timestamp()})
    monkeypatch.setattr(helix_balance_scraper, "burned_since", lambda user_id, start: 44.72)
    monkeypatch.setattr(helix_balance_scraper, "_fetch_last_ok_row", lambda user_id: {
        "ts": NOW, "day": "2026-12-01", "balance": 587.21, "pushed_value": None})
    tracker, conn = _tracker(dict(HELIX_ROW))
    with patch("psycopg2.connect", return_value=conn):
        status = tracker.get_budget_status("test-user")
    assert status["used_budget"] == 46.66  # 44.72 logged + 1.94 since the last reading


def test_status_writes_the_live_numbers_back_for_the_column_readers(monkeypatch):
    """Spin and the web dashboard read budget_tracking.remaining_budget directly."""
    from unittest.mock import patch
    from scripts import helix_billing, helix_balance_scraper
    monkeypatch.setattr(helix_billing, "get_wallet", lambda force=False: {
        "balance": 585.27, "period_start": START.timestamp(), "period_end": END.timestamp()})
    monkeypatch.setattr(helix_balance_scraper, "burned_since", lambda user_id, start: 46.65)
    monkeypatch.setattr(helix_balance_scraper, "_fetch_last_ok_row", lambda user_id: None)
    tracker, conn = _tracker(dict(HELIX_ROW))
    cur = conn.cursor.return_value.__enter__.return_value
    with patch("psycopg2.connect", return_value=conn):
        tracker.get_budget_status("test-user")
    updates = [c for c in cur.execute.call_args_list if c.args[0].lstrip().upper().startswith("UPDATE BUDGET_TRACKING")]
    assert len(updates) == 1
    assert updates[0].args[1][:4] == (150.0, 103.35, "2026-11-17", "2026-12-17")


def test_status_does_not_write_when_nothing_changed(monkeypatch):
    from unittest.mock import patch
    from scripts import helix_billing, helix_balance_scraper
    monkeypatch.setattr(helix_billing, "get_wallet", lambda force=False: {
        "balance": 585.27, "period_start": START.timestamp(), "period_end": END.timestamp()})
    monkeypatch.setattr(helix_balance_scraper, "burned_since", lambda user_id, start: 46.65)
    monkeypatch.setattr(helix_balance_scraper, "_fetch_last_ok_row", lambda user_id: None)
    row = dict(HELIX_ROW, total_budget=150.0, remaining_budget=103.35,
               budget_period_start="2026-11-17", budget_period_end="2026-12-17")
    tracker, conn = _tracker(row)
    cur = conn.cursor.return_value.__enter__.return_value
    with patch("psycopg2.connect", return_value=conn):
        tracker.get_budget_status("test-user")
    assert not [c for c in cur.execute.call_args_list if "UPDATE" in c.args[0].upper()]


def test_no_wallet_leaves_the_stored_row_alone(monkeypatch):
    from unittest.mock import patch
    from scripts import helix_billing
    monkeypatch.setattr(helix_billing, "get_wallet", lambda force=False: None)
    tracker, conn = _tracker(dict(HELIX_ROW))
    cur = conn.cursor.return_value.__enter__.return_value
    with patch("psycopg2.connect", return_value=conn):
        tracker.get_budget_status("test-user")
    assert not [c for c in cur.execute.call_args_list if "UPDATE" in c.args[0].upper()]
