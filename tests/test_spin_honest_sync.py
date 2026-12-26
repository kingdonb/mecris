"""The Spin service says when something did not happen, and strangers cannot keep the
database busy. Live tests: they need the CI Spin service (tests/spin_e2e.py)."""
import json
import re

from spin_e2e import ROOT, cleanup_user, connect, http, http_json, internal_key, make_user, refusal_count, requires_spin

LIB = (ROOT / "mecris-go-spin/sync-service/src/lib.rs").read_text()


def _cap():
    src = (ROOT / "mecris-go-spin/sync-service/src/outcome.rs").read_text()
    return int(re.search(r"REFUSAL_WRITES_PER_DAY: u32 = (\d+)", src).group(1))


def _auth(uid):
    return {"Authorization": f"Bearer TestUser {uid}", "Content-Type": "application/json"}


def test_the_deploy_check_knows_the_refusal_cap():
    script = (ROOT / "scripts/verify_spin_deploy.sh").read_text()
    assert f"REFUSAL_CAP={_cap()}\n" in script


def test_the_store_is_asked_before_the_database_opens():
    body = LIB[LIB.index("async fn record_refusal("):]
    body = body[:body.index("\n}\n")]
    assert body.index("refusal_write_allowed(") < body.index("Connection::open(")


@requires_spin
def test_refusals_stop_reaching_the_database():
    conn = connect()
    try:
        cur = conn.cursor()
        for _ in range(_cap() + 5):
            assert http("GET", "/internal/failover-sync?key=not-the-key")[0] == 401
        assert 1 <= refusal_count(cur, "failover-sync", "bad_key") <= _cap()
    finally:
        conn.close()


@requires_spin
def test_oversized_twilio_body_is_refused():
    status, _ = http("POST", "/internal/twilio-status",
                     headers={"Content-Type": "application/x-www-form-urlencoded", "X-Twilio-Signature": "AAAAAAAAAAAAAAAAAAAAAAAAAAA="},
                     body="a&" * 500_000)
    assert status == 403


@requires_spin
def test_failover_sync_refuses_a_dry_run():
    assert http("GET", f"/internal/failover-sync?key={internal_key()}&dry_run=1")[0] == 400


@requires_spin
def test_vacation_date_is_saved_shown_and_cleared():
    uid = "e2e-vacation"
    conn = connect()
    try:
        cur = conn.cursor()
        make_user(cur, uid)

        def save(**fields):
            return http("POST", "/profile", headers=_auth(uid), body=json.dumps(fields))[0]

        def shown():
            _, profile, _ = http_json("GET", "/profile", headers=_auth(uid))
            _, status, _ = http_json("GET", "/aggregate-status", headers=_auth(uid))
            return profile["vacation_mode_until"], status["vacation_mode_until"]

        assert save(vacation_mode_until="2099-12-30") == 200
        assert shown() == ("2099-12-31T05:00:00Z",) * 2, "to the end of that New York day"
        assert save(vacation_mode_until="2099-12-31T05:00:00Z") == 200, "what we return can be sent back"
        assert save(vacation_mode_until="someday", latitude=1.5) == 400
        cur.execute("SELECT location_lat FROM users WHERE pocket_id_sub = %s", (uid,))
        assert cur.fetchone()[0] is None, "a refused save changes nothing"
        assert save(latitude=2.5) == 200
        assert shown()[0] == "2099-12-31T05:00:00Z", "a save without the field leaves it alone"
        assert save(vacation_mode_until="2020-01-01") == 200
        assert shown() == ("2020-01-02T05:00:00Z", None), "a past date is no vacation"
        assert save(vacation_mode_until="") == 200
        assert shown() == (None, None)
    finally:
        cleanup_user(cur, uid)
        conn.close()


@requires_spin
def test_blank_beeminder_user_is_not_stored():
    uid = "e2e-blank-bee"
    conn = connect()
    try:
        cur = conn.cursor()
        make_user(cur, uid)
        assert http("POST", "/profile", headers=_auth(uid), body=json.dumps({"beeminder_user": " "}))[0] == 200
        cur.execute("SELECT beeminder_user_encrypted FROM users WHERE pocket_id_sub = %s", (uid,))
        assert not cur.fetchone()[0]
    finally:
        cleanup_user(cur, uid)
        conn.close()


@requires_spin
def test_walk_without_a_beeminder_token_is_still_accepted():
    """No token is final, not a retry: the phone must not send the same walk forever."""
    uid = "e2e-walk-no-token"
    conn = connect()
    try:
        cur = conn.cursor()
        make_user(cur, uid)
        walk = {"start_time": "2026-01-02T05:00:00Z", "end_time": "2026-01-02T06:00:00Z", "step_count": 3000,
                "distance_meters": 2000.0, "distance_source": "test", "confidence_score": 1.0, "gps_route_points": 0}
        assert http("POST", "/walks", headers=_auth(uid), body=json.dumps(walk))[0] == 201
        cur.execute("SELECT distance_meters FROM walk_inferences WHERE user_id = %s", (uid,))
        assert float(cur.fetchone()[0]) == 2000.0
    finally:
        cleanup_user(cur, uid)
        conn.close()


@requires_spin
def test_language_upsert_keeps_the_forecast_and_clears_the_push_stamp():
    """Runs the sync's own SQL: Clozemaster itself is out of reach of a test."""
    sql = re.search(r'conn\.execute\("(INSERT INTO language_stats .*?)", &\[', LIB, re.S).group(1)
    sql = re.sub(r"\\\n\s*", "", sql)
    uid = "e2e-upsert"
    conn = connect()
    try:
        cur = conn.cursor()
        make_user(cur, uid)
        cur.execute("PREPARE up (text, text, int, int, int, text, int, int, int, boolean) AS " + sql)

        def sync(count, tomorrow, week, have_forecast):
            cur.execute("EXECUTE up (%s, 'ARABIC', %s, %s, %s, 'reviewstack', 0, 0, 0, %s)", (uid, count, tomorrow, week, have_forecast))
            cur.execute("SELECT current_reviews, tomorrow_reviews, next_7_days_reviews, beeminder_last_sync IS NULL FROM language_stats WHERE user_id = %s", (uid,))
            return cur.fetchone()

        assert sync(150, 20, 90, True) == (150, 20, 90, True)
        cur.execute("UPDATE language_stats SET beeminder_last_sync = now() WHERE user_id = %s", (uid,))
        assert sync(150, 0, 0, False) == (150, 20, 90, False), "same count: still pushed; no forecast: the last one stays"
        assert sync(220, 25, 95, True) == (220, 25, 95, True), "a changed count is due for a push"
    finally:
        cur.execute("DEALLOCATE ALL")
        cleanup_user(cur, uid)
        conn.close()


@requires_spin
def test_only_one_of_many_simultaneous_code_requests_gets_a_slot():
    from concurrent.futures import ThreadPoolExecutor
    uid = "e2e-verify-race"
    conn = connect()
    try:
        cur = conn.cursor()
        make_user(cur, uid)
        ask = lambda _: http("POST", "/internal/request-phone-verification", headers=_auth(uid), body=json.dumps({"phone_number": "+15005550006"}))[0]
        with ThreadPoolExecutor(8) as pool:
            answers = list(pool.map(ask, range(8)))
        # CI's Twilio token cannot be decrypted, so the one that gets through answers 502.
        assert sorted(set(answers)) == [429, 502] and answers.count(502) == 1, answers
    finally:
        cleanup_user(cur, uid)
        conn.close()
