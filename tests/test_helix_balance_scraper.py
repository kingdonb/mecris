"""Tests for task 588 lever C1b/C1c: helix_balance_scraper (all mocked, no live calls)."""
import asyncio
from datetime import datetime, timezone

import pytest

from scripts import helix_balance_scraper as scr


# ---------------------------------------------------------------------------
# C1c — compute_scalars (§5.1 merge)
# ---------------------------------------------------------------------------

NOW = datetime(2026, 9, 19, 15, 0, tzinfo=timezone.utc)
PERIOD_END = NOW.timestamp() + 28 * 86400  # Oct 17-ish


def scalars(**kw):
    base = dict(current_balance=499.0, start_of_day_balance=500.0, period_end_ts=PERIOD_END,
                now=NOW, grant=100.0, cap=5.0, floor=1.0)
    base.update(kw)
    return scr.compute_scalars(base.pop("current_balance"), base.pop("start_of_day_balance"),
                               base.pop("period_end_ts"), now=base.pop("now"), **base)


def test_normal_day_pump_pace_wins():
    # 28 days left -> pump 3.57 > road 1 -> allowance 3.57 (< cap, cap never binds)
    s = scalars(beeminder_required_today=1.0)
    assert s["burn_allowance"] == round(min(5.0, max(100 / 28, 1.0, 1.0)), 2)
    assert s["burned_today"] == 1.0
    assert not s["inflow"]


def test_road_pressure_wins_when_more_urgent():
    s = scalars(current_balance=500.0, start_of_day_balance=500.0,
                period_end_ts=NOW.timestamp() + 100 * 86400,  # pump pace ~1.0
                beeminder_required_today=2.0)
    assert s["burn_allowance"] == 2.0  # BM 2 beats pump ~1


def test_topup_day_cap_refuses_the_number():
    # Top-up day: road demands ~$100; cap refuses the NUMBER (allowance = ordinary 5)
    s = scalars(beeminder_required_today=100.0, current_balance=599.0,
                start_of_day_balance=499.0)
    assert s["burn_allowance"] == 5.0
    assert s["burned_today"] == 0.0  # inflow floored at 0...
    assert s["inflow"] is True       # ...and flagged, never absorbed

def test_no_bm_tempo_floor_is_one():
    s = scalars(current_balance=500.0, start_of_day_balance=500.0,
                period_end_ts=NOW.timestamp() + 100 * 86400, beeminder_required_today=None)
    assert s["burn_allowance"] == 1.0  # pump ~1.0 == floor 1.0

def test_unknown_balance_yields_unknown_velocity():
    s = scalars(current_balance=None, start_of_day_balance=None)
    assert s["live_balance"] is None
    assert s["burned_today"] is None


# --- spend target (owner decision 2026-12-01): steer toward $150, floor $100 ---

def test_owner_defaults_are_named_constants(monkeypatch):
    for var in ("HELIX_MONTHLY_GRANT", "HELIX_SPEND_TARGET", "HELIX_BURN_CAP", "HELIX_BURN_FLOOR"):
        monkeypatch.delenv(var, raising=False)
    assert scr.HELIX_MONTHLY_GRANT_DEFAULT == 100.0
    assert scr.HELIX_SPEND_TARGET_DEFAULT == 150.0
    assert scr.HELIX_BURN_CAP_DEFAULT == 8.5
    assert (scr._grant(), scr._target(), scr._cap()) == (100.0, 150.0, 8.5)


def test_pace_steers_toward_target_using_spend_so_far():
    # 2026-12-01 live shape: $46.05 spent, 16 days left, target $150 -> $6.50/day
    s = scalars(period_end_ts=NOW.timestamp() + 16 * 86400, spent_this_period=46.05,
                target=150.0, cap=8.5)
    assert s["pump_pace"] == round((150 - 46.05) / 16, 2) == 6.5
    assert s["burn_allowance"] == 6.5
    assert s["spent_this_period"] == 46.05
    assert s["spend_target"] == 150.0
    assert s["monthly_floor"] == 100.0
    assert s["floor_remaining"] == 53.95


def test_falling_behind_raises_pace_until_the_cap_refuses():
    # $20 spent with 10 days left -> needs $13/day; the cap holds the number at 8.5
    s = scalars(period_end_ts=NOW.timestamp() + 10 * 86400, spent_this_period=20.0,
                target=150.0, cap=8.5)
    assert s["pump_pace"] == 13.0
    assert s["burn_allowance"] == 8.5


def test_target_reached_falls_back_to_the_floor():
    s = scalars(period_end_ts=NOW.timestamp() + 5 * 86400, spent_this_period=162.0,
                target=150.0, cap=8.5)
    assert s["pump_pace"] == 0.0
    assert s["burn_allowance"] == 1.0  # keep-the-pulse floor
    assert s["floor_remaining"] == 0.0


def test_unknown_spend_keeps_the_grant_pace():
    # No history to measure spend from: the old grant / days_left pace stands.
    s = scalars(spent_this_period=None, target=150.0)
    assert s["pump_pace"] == round(100 / 28, 2)
    assert s["spent_this_period"] is None
    assert s["floor_remaining"] is None


def test_scalars_reader_measures_spend_since_the_grant(monkeypatch):
    period_start = NOW.timestamp() - 14 * 86400
    seen = {}

    def fake_burned_since(user_id, start):
        seen["since"] = start.timestamp()
        return 44.72  # decreases between logged readings since the grant

    monkeypatch.setattr(scr, "burned_since", fake_burned_since)
    monkeypatch.setattr(scr, "_fetch_last_ok_row", lambda uid: {
        "ts": NOW, "day": "2026-09-19", "balance": 587.21, "pushed_value": None})
    monkeypatch.setattr(scr, "_fetch_start_of_day_balance", lambda uid, day: 587.83)
    monkeypatch.setattr("scripts.helix_billing.get_wallet", lambda: {
        "balance": 585.88, "period_start": period_start,
        "period_end": datetime.now(timezone.utc).timestamp() + 16 * 86400})
    for var in ("HELIX_MONTHLY_GRANT", "HELIX_SPEND_TARGET", "HELIX_BURN_CAP", "HELIX_BURN_FLOOR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(scr, "_env_loaded", True)

    s = scr.get_helix_scalars_sync("u")
    assert seen["since"] == period_start
    # logged decreases + the drop from the last logged row to the live wallet
    assert s["spent_this_period"] == round(44.72 + (587.21 - 585.88), 2)
    assert s["pump_pace"] == round((150 - s["spent_this_period"]) / 16, 2)


def test_scalars_reader_survives_missing_spend_history(monkeypatch):
    def boom(user_id, start):
        raise RuntimeError("neon down")

    monkeypatch.setattr(scr, "burned_since", boom)
    monkeypatch.setattr(scr, "_fetch_last_ok_row", lambda uid: None)
    monkeypatch.setattr(scr, "_fetch_start_of_day_balance", lambda uid, day: None)
    monkeypatch.setattr("scripts.helix_billing.get_wallet", lambda: {
        "balance": 585.88, "period_start": NOW.timestamp(),
        "period_end": datetime.now(timezone.utc).timestamp() + 16 * 86400})
    monkeypatch.setattr(scr, "_env_loaded", True)
    s = scr.get_helix_scalars_sync("u")
    assert s["spent_this_period"] is None
    assert s["live_balance"] == 585.88


# ---------------------------------------------------------------------------
# C1b — sync: change-gated straight copy (§4 push contract)
# ---------------------------------------------------------------------------

class FakeBM:
    def __init__(self, fail_status=None):
        self.calls = []
        self.fail_status = fail_status

    async def add_datapoint(self, goal, value, comment="", requestid=None, daystamp=None):
        self.calls.append({"goal": goal, "value": value, "comment": comment,
                           "requestid": requestid})
        if self.fail_status:
            exc = Exception(f"Beeminder API call failed: {self.fail_status}")
            exc.status_code = self.fail_status
            raise exc
        return True

    async def get_goal_datapoints(self, goal, count=7):
        return [{"value": self.calls[-1]["value"], "comment": self.calls[-1]["comment"],
                 "daystamp": "20260919"}]


@pytest.fixture
def neon(monkeypatch):
    """In-memory Neon: rows list + last_ok + last_pushed + requests processed flag."""
    state = {"rows": [], "last_ok": None, "last_pushed": None, "processed": 0, "pushed": []}

    async def to_thread_noop(fn, *a, **k):
        return fn(*a, **k)

    monkeypatch.setattr(asyncio, "to_thread", to_thread_noop)

    def fake_last_ok(user_id):
        return state["last_ok"]

    def fake_last_pushed(user_id):
        # Mirrors production: the newest row ANYWHERE with a non-null
        # pushed_value — NOT the newest ok row (silent laps log ok rows with
        # pushed_value NULL; reading the newest row made the gate oscillate).
        return state["last_pushed"]

    def fake_insert(user_id, *, day, balance, delta, source, fetch_status, inflow,
                    last_error=None):
        row = {"id": len(state["rows"]) + 1, "day": day, "balance": balance,
               "delta": delta, "source": source, "fetch_status": fetch_status,
               "inflow": inflow, "pushed_value": None, "last_error": last_error}
        state["rows"].append(row)
        if fetch_status == "ok":
            state["last_ok"] = {"ts": NOW, "day": day, "balance": balance,
                                "pushed_value": None}
        return row["id"]

    def fake_mark_pushed(row_id, value):
        state["pushed"].append((row_id, value))
        state["last_pushed"] = value
        for r in state["rows"]:
            if r["id"] == row_id:
                r["pushed_value"] = value
        if state["last_ok"]:
            state["last_ok"]["pushed_value"] = value

    def fake_processed(user_id):
        state["processed"] += 1

    monkeypatch.setattr(scr, "_fetch_last_ok_row", fake_last_ok)
    monkeypatch.setattr(scr, "_fetch_last_pushed", fake_last_pushed)
    def fake_failures_since_ok(user_id):
        n = 0
        for r in reversed(state["rows"]):
            if r["fetch_status"] == "ok":
                break
            n += 1
        return n

    monkeypatch.setattr(scr, "_insert_row", fake_insert)
    monkeypatch.setattr(scr, "_count_failures_since_last_ok", fake_failures_since_ok,
                        raising=False)
    monkeypatch.setattr(scr, "_mark_pushed", fake_mark_pushed)
    monkeypatch.setattr(scr, "_mark_requests_processed", fake_processed)
    return state


def wallet(balance):
    return {"balance": balance, "subscription_current_period_end": PERIOD_END}


def run(monkeypatch, neon, balances, bm=None, **kw):
    """balances: list consumed per get_wallet call (None = fetch failure)."""
    seq = list(balances)

    def fake_get_wallet(force=False):
        return wallet(seq.pop(0)) if seq and seq[0] is not None else None

    monkeypatch.setattr("scripts.helix_billing.get_wallet", fake_get_wallet)
    bm = bm or FakeBM()
    result = asyncio.run(scr.sync_helix_balance_to_beeminder(
        "u@x.com", beeminder_client=bm, **kw))
    return result, bm


def test_first_reading_pushes_straight_copy(monkeypatch, neon):
    result, bm = run(monkeypatch, neon, [499.11])
    assert result["pushed"] is True
    assert bm.calls[0]["value"] == 499.11
    assert bm.calls[0]["goal"] == "helix-ml"
    assert "source=api" in bm.calls[0]["comment"]
    assert bm.calls[0]["requestid"].startswith("helix-balance-")
    assert neon["pushed"] == [(1, 499.11)]
    assert result["readback"]["value"] == 499.11


def test_unchanged_value_is_silence(monkeypatch, neon):
    run(monkeypatch, neon, [499.11])                     # first: pushes 499.11
    result, bm = run(monkeypatch, neon, [499.11])        # same value again
    assert result["pushed"] is False
    assert "unchanged" in result["reason"]
    assert bm.calls == []                                # second run pushed nothing
    assert len(neon["rows"]) == 2                        # reading still logged (R2)


def test_silence_survives_silent_laps(monkeypatch, neon):
    """Regression (v0.1.0 overnight, 15 duplicate datapoints): every silent
    lap logs a new ok row with pushed_value NULL. The gate must compare
    against the last ACTUAL push anywhere in history, not the newest ok row
    — otherwise it oscillates push/silent/push every other lap."""
    run(monkeypatch, neon, [499.11])                     # lap 1: pushes
    r2, bm2 = run(monkeypatch, neon, [499.11])           # lap 2: silence
    r3, bm3 = run(monkeypatch, neon, [499.11])           # lap 3: must stay silent
    assert r2["pushed"] is False and r3["pushed"] is False
    assert "unchanged" in r3["reason"]
    assert bm3.calls == []                               # lap 3 pushed nothing
    assert len(neon["rows"]) == 3                        # all readings logged (R2)
    assert neon["pushed"] == [(1, 499.11)]               # exactly one push ever


def test_moved_value_pushes_new_datapoint_same_day(monkeypatch, neon):
    run(monkeypatch, neon, [499.11])
    result, bm = run(monkeypatch, neon, [498.20])
    assert result["pushed"] is True
    assert bm.calls[0]["value"] == 498.20
    assert result["delta"] == pytest.approx(-0.91)


def test_force_pushes_even_unchanged(monkeypatch, neon):
    run(monkeypatch, neon, [499.11])
    result, bm = run(monkeypatch, neon, [499.11], force=True)
    assert result["pushed"] is True and len(bm.calls) == 1


def test_fetch_failure_logs_row_and_pushes_nothing(monkeypatch, neon):
    result, bm = run(monkeypatch, neon, [None])
    assert result["ok"] is False and result["pushed"] is False
    assert bm.calls == []
    row = neon["rows"][0]
    assert row["fetch_status"] == "failed" and row["balance"] is None  # unknown ≠ $0


def test_dry_run_would_push(monkeypatch, neon):
    result, bm = run(monkeypatch, neon, [499.11], dry_run=True)
    assert result["pushed"] is False and "dry-run" in result["reason"]
    assert bm.calls == []


def test_requestid_422_counts_as_success(monkeypatch, neon):
    bm = FakeBM(fail_status=422)  # dedupe fired = already in (Rust twin semantics)
    result, _ = run(monkeypatch, neon, [499.11], bm=bm)
    assert result["pushed"] is True and "dedupe" in result["note"]
    assert neon["pushed"] == [(1, 499.11)]


def test_real_push_failure_marks_nothing(monkeypatch, neon):
    bm = FakeBM(fail_status=500)
    result, _ = run(monkeypatch, neon, [499.11], bm=bm)
    assert result["pushed"] is False and "push failed" in result["reason"]
    assert neon["pushed"] == []  # must retry later; row stays unpushed


# ---------------------------------------------------------------------------
# Edge-primary enablement: provision_helix_token (users.helix_api_token_encrypted)
# ---------------------------------------------------------------------------

def test_provision_helix_token_stores_encrypted(monkeypatch):
    calls = []

    class FakeCur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, q, p): calls.append((q, p))

    class FakeConn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def cursor(self): return FakeCur()
        def commit(self): calls.append(("commit", None))

    monkeypatch.setattr(scr.psycopg2, "connect", lambda url: FakeConn())
    monkeypatch.setenv("NEON_DB_URL", "postgres://fake/db")
    monkeypatch.setenv("HELIX_BILLING_API_TOKEN", "hl-secretkey")
    monkeypatch.setenv("MASTER_ENCRYPTION_KEY",
                       "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f")
    assert scr.provision_helix_token("uuid-1") is True
    q, p = calls[0]
    assert "helix_api_token_encrypted" in q and p[1] == "uuid-1"
    assert "hl-secretkey" not in p[0]  # AES-GCM hex, never plaintext (C6)


def test_provision_helix_token_noop_without_env(monkeypatch):
    monkeypatch.delenv("HELIX_BILLING_API_TOKEN", raising=False)
    assert scr.provision_helix_token("uuid-1") is False


# ---------------------------------------------------------------------------
# helix_balance_dark alert logs to real message_log columns (kingdonb/mecris#167)
# ---------------------------------------------------------------------------

def test_balance_dark_alert_inserts_status_column(monkeypatch):
    """message_log has no compliance_status column; the insert must use status."""
    import asyncio
    import sys
    import types
    import scripts.helix_balance_scraper as scr

    executed = []

    class FakeCur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=None): executed.append(sql)
        def fetchone(self): return None

    class FakeConn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def cursor(self): return FakeCur()
        def commit(self): pass

    monkeypatch.setattr(scr, "_neon_url", lambda: "postgres://fake")
    monkeypatch.setattr(scr.psycopg2, "connect", lambda url: FakeConn())
    fake_sender = types.SimpleNamespace(smart_send_message=lambda msg: {"sent": True})
    monkeypatch.setitem(sys.modules, "twilio_sender", fake_sender)

    asyncio.run(scr._alert_balance_dark("user-1", 3))

    inserts = [s for s in executed if s.lstrip().upper().startswith("INSERT INTO MESSAGE_LOG")]
    assert len(inserts) == 1
    assert "compliance_status" not in inserts[0]
    assert "status" in inserts[0]


def test_balance_dark_alert_inserts_date_column(monkeypatch):
    """Live Neon message_log.date is NOT NULL with no default; the insert must supply it."""
    import asyncio
    import sys
    import types
    import scripts.helix_balance_scraper as scr

    executed = []

    class FakeCur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=None): executed.append((sql, params))
        def fetchone(self): return None

    class FakeConn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def cursor(self): return FakeCur()
        def commit(self): pass

    monkeypatch.setattr(scr, "_neon_url", lambda: "postgres://fake")
    monkeypatch.setattr(scr.psycopg2, "connect", lambda url: FakeConn())
    monkeypatch.setitem(sys.modules, "twilio_sender", types.SimpleNamespace(smart_send_message=lambda msg: {"sent": True}))

    asyncio.run(scr._alert_balance_dark("user-1", 3))

    sql, params = next((s, p) for s, p in executed if s.lstrip().upper().startswith("INSERT INTO MESSAGE_LOG"))
    cols = sql[sql.index("(") + 1: sql.index(")")].replace(" ", "").split(",")
    assert "date" in cols


def test_burn_cap_env_overrides_the_default(monkeypatch):
    """The code states the owner's cap ($8.50 since 2026-12-01); the env var overrides it."""
    from scripts import helix_balance_scraper as s
    monkeypatch.delenv("HELIX_BURN_CAP", raising=False)
    assert s._cap() == s.HELIX_BURN_CAP_DEFAULT == 8.5
    monkeypatch.setenv("HELIX_BURN_CAP", "7.5")
    assert s._cap() == 7.5


def test_spend_stands_when_only_the_newest_reading_is_unreadable(monkeypatch):
    """CI caught this: a failed newest-reading lookup must not void the logged spend."""
    def boom(user_id):
        raise RuntimeError("neon down")

    monkeypatch.setattr(scr, "burned_since", lambda user_id, start: 12.5)
    monkeypatch.setattr(scr, "_fetch_last_ok_row", boom)
    assert scr.spent_this_period("u", {"balance": 600.0, "period_start": NOW.timestamp()}) == 12.5


def _fake_log(monkeypatch, scr, rows):
    """A Neon double holding ok helix_balance_log rows as (ts, day, balance), oldest first.
    It answers the two start-of-day queries by their WHERE clause on day."""
    class FakeCur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=None):
            day = params[1]
            if "day < %s" in sql:
                hits = [r for r in rows if r[1] < day][-1:]
            else:
                hits = [r for r in rows if r[1] == day][:1]
            self._row = (hits[0][2],) if hits else None
        def fetchone(self): return self._row

    class FakeConn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def cursor(self): return FakeCur()

    monkeypatch.setattr(scr, "_neon_url", lambda: "postgres://fake")
    monkeypatch.setattr(scr.psycopg2, "connect", lambda url: FakeConn())


def test_start_of_day_is_last_reading_before_the_day(monkeypatch):
    """Spend between yesterday's last reading and today's first counts today.
    Live log 2026-12-09: 583.8259 at 23:43 ET, then 582.5235 at 00:21 ET. Taking
    today's first reading as the baseline lost the $1.30 between them, so
    burned_today read $0.77 against a real $2.07."""
    import scripts.helix_balance_scraper as scr
    _fake_log(monkeypatch, scr, [
        ("2026-12-09T03:58Z", "2026-12-08", 583.8893),
        ("2026-12-09T04:43Z", "2026-12-08", 583.8259),
        ("2026-12-09T05:21Z", "2026-12-09", 582.5235),
        ("2026-12-09T05:34Z", "2026-12-09", 581.7532),
    ])
    sod = scr._fetch_start_of_day_balance("u", "2026-12-09")
    assert sod == 583.8259
    assert scr.compute_scalars(581.7532, sod, None)["burned_today"] == 2.0727


def test_start_of_day_falls_back_to_first_reading_when_no_history(monkeypatch):
    """With no reading before today, today's first reading is the baseline."""
    import scripts.helix_balance_scraper as scr
    _fake_log(monkeypatch, scr, [
        ("2026-12-09T05:21Z", "2026-12-09", 582.5235),
        ("2026-12-09T05:34Z", "2026-12-09", 581.7532),
    ])
    assert scr._fetch_start_of_day_balance("u", "2026-12-09") == 582.5235


def test_failed_fetch_row_records_the_reason(monkeypatch, neon):
    """The failed row carries why, like the edge's rows do (row 755 had none)."""
    monkeypatch.setattr("scripts.helix_billing.last_error",
                        lambda: "status 401: error getting API key: not found")
    run(monkeypatch, neon, [None])
    assert neon["rows"][0]["last_error"] == "status 401: error getting API key: not found"


def test_consecutive_failures_count_the_log_not_the_process(monkeypatch, neon):
    """2026-12-09: three failed rows (edge and earlier processes) then a fresh
    process failed and reported consecutive_failures 1, so the dark alert never
    fired. The count is the failed rows since the newest ok row, from the log."""
    for _ in range(3):
        neon["rows"].append({"id": len(neon["rows"]) + 1, "fetch_status": "failed",
                             "balance": None})
    alerts = []

    async def fake_alert(user_id, count):
        alerts.append(count)

    monkeypatch.setattr(scr, "_alert_balance_dark", fake_alert)
    result, _ = run(monkeypatch, neon, [None])
    assert result["consecutive_failures"] == 4
    assert alerts == [4]
