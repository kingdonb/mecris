"""Helix balance → Beeminder sync (task 588: levers C1b + C1c).

The odometer pipeline (design.md §1, pattern §8 of the article):

    C1a wallet read (scripts/helix_billing.get_balance, 5-min cache, None-safe)
      → Neon helix_balance_log row (every reading, source-tagged; velocity =
        differencing OUR OWN history — never Beeminder, R8)
      → change-gated straight-copy push to goal HELIX_BEEMINDER_GOAL (helix-ml)
      → read-back verification

The push contract (settled at Spec Review, design.md §4):

    value      = round(balance, 2)                      # straight copy, nothing else
    fetch fail → store the row, push NOTHING            # unknown is never $0
    value == last pushed → silence (no rewrite, no dup)
    requestid  = helix-balance-{day}T{HHMM}             # unique per reading; a crash
                # retry of the SAME reading dedupes (BeeminderAPIError 422 = already-in)
    comment    = "Helix balance $498.20 (source=api)"

R8 boundary: the Beeminder goal is a SINK. Position and velocity here come from the
provider + our Neon log only. The one sink reading allowed is `beeminder_required_today`
(the road's tempo), injected by the host into §5.1's merge — tempo, never wealth.

Hand-drive (M3/M4 gate, on the laptop with .env):

    python scripts/helix_balance_scraper.py            # sync once, push if moved
    python scripts/helix_balance_scraper.py --dry-run  # show what would push
    python scripts/helix_balance_scraper.py --force    # push even if unchanged
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

# Direct invocation (python scripts/helix_balance_scraper.py) puts scripts/ on
# sys.path, not the repo root — make `from scripts import ...` resolvable.
if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from zoneinfo import ZoneInfo
    _TZ_DAY = ZoneInfo("US/Eastern")  # reviewstack daystamp convention (D3 default; M2 confirms)
except Exception:  # pragma: no cover - tz data missing (CI containers)
    _TZ_DAY = timezone.utc

try:
    import psycopg2
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    psycopg2 = None
    load_dotenv = None

logger = logging.getLogger(__name__)

GOAL_SLUG = os.getenv("HELIX_BEEMINDER_GOAL", "helix-ml")

_env_loaded = False


def _ensure_env() -> None:
    global _env_loaded
    if _env_loaded or load_dotenv is None:
        return
    load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), "..", ".env"))
    _env_loaded = True


def _neon_url() -> Optional[str]:
    _ensure_env()
    return os.getenv("NEON_DB_URL")


def provision_helix_token(user_id: str) -> bool:
    """Store the local Helix API token in the per-user encrypted column
    (users.helix_api_token_encrypted) so the Rust edge can sync balance inline —
    Android + edge become self-sufficient and this job degrades to fallback.
    AES-256-GCM, compatible with the edge's decrypt_token; never plaintext.
    Best-effort by design: without it the leader keeps doing the whole sync."""
    token = os.getenv("HELIX_BILLING_API_TOKEN")
    url = _neon_url()
    if not token or not url or psycopg2 is None:
        return False
    try:
        from services.encryption_service import EncryptionService
        enc = EncryptionService().encrypt(token)
        with psycopg2.connect(url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE users SET helix_api_token_encrypted = %s WHERE pocket_id_sub = %s",
                    (enc, user_id))
            conn.commit()
        return True
    except Exception as exc:  # provisioning must never break the sync path
        logger.debug("helix token provisioning skipped: %s", exc)
        return False


# ---- Owner-set operating values. The code states the decision; an env var of
# ---- the same name (minus _DEFAULT) overrides it for one machine. ----

# The monthly grant, and the least that must be spent each period: spend below
# this is credit left unused. Lands on the 17th (wallet period start).
HELIX_MONTHLY_GRANT_DEFAULT = 100.0

# What the pace steers toward each period. Owner decision 2026-12-01: aim for
# $150/month, spread evenly over the days left, so the banked balance (about
# $585 that day) comes down about $50 a month on top of the grant.
HELIX_SPEND_TARGET_DEFAULT = 150.0

# The know-better ceiling on one day's allowance. A human raises it; the
# machine never does. $5 at first; the owner raised it to $6 on 2026-11-17
# (#393 spend-down) and to $8.50 on 2026-12-01, because the $150 target needed $6.50 a
# day with 16 days left and a day or two behind pushes that higher.
HELIX_BURN_CAP_DEFAULT = 8.5

# Keep-the-pulse floor (the Beeminder road's ~$1/day pressure).
HELIX_BURN_FLOOR_DEFAULT = 1.0


def _grant() -> float:
    return float(os.getenv("HELIX_MONTHLY_GRANT", HELIX_MONTHLY_GRANT_DEFAULT))


def _target() -> float:
    return float(os.getenv("HELIX_SPEND_TARGET", HELIX_SPEND_TARGET_DEFAULT))


def _cap() -> float:
    return float(os.getenv("HELIX_BURN_CAP", HELIX_BURN_CAP_DEFAULT))


def _floor() -> float:
    return float(os.getenv("HELIX_BURN_FLOOR", HELIX_BURN_FLOOR_DEFAULT))


def sum_burn(balances: List[float]) -> float:
    """What a run of balance readings (oldest first) spent: the drops added up.
    A rise is a grant or top-up landing, never negative spend (#393)."""
    return round(sum(max(0.0, a - b) for a, b in zip(balances, balances[1:])), 4)


def burned_since(user_id: str, start: datetime) -> Optional[float]:
    """Helix spend since `start`, from the ok readings in the Neon log: the last
    reading before `start` is the baseline. None when there is no database (#393)."""
    url = _neon_url()
    if not url or psycopg2 is None:
        return None
    with psycopg2.connect(url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "(SELECT ts, balance FROM helix_balance_log WHERE user_id = %s AND fetch_status = 'ok' "
                " AND ts < %s ORDER BY ts DESC LIMIT 1) "
                "UNION ALL "
                "(SELECT ts, balance FROM helix_balance_log WHERE user_id = %s AND fetch_status = 'ok' "
                " AND ts >= %s ORDER BY ts ASC)",
                (user_id, start, user_id, start),
            )
            rows = sorted(cur.fetchall(), key=lambda r: r[0])
    return sum_burn([float(r[1]) for r in rows if r[1] is not None])


def spent_this_period(user_id: str, wallet: Optional[Dict[str, Any]],
                      last: Optional[Dict[str, Any]] = None) -> Optional[float]:
    """Helix spend since the wallet's period start: the one number both the
    daily pace and the budget status use. It is the logged drops (burned_since)
    plus the drop from the newest logged reading to the live wallet. None when
    the wallet or the log cannot be read; if only the newest reading cannot be
    read, the logged drops stand alone."""
    if not wallet or not wallet.get("period_start"):
        return None
    start = datetime.fromtimestamp(float(wallet["period_start"]), timezone.utc)
    try:
        spent = burned_since(user_id, start)
    except Exception as exc:
        logger.debug("helix spend-so-far unavailable: %s", exc)
        return None
    if spent is None:
        return None
    if last is None:
        try:
            last = _fetch_last_ok_row(user_id)
        except Exception as exc:
            logger.debug("helix newest reading unavailable: %s", exc)
    if last and wallet.get("balance") is not None:
        spent += max(0.0, last["balance"] - float(wallet["balance"]))
    return round(spent, 4)


def _daystamp(dt: Optional[datetime] = None) -> str:
    return (dt or datetime.now(timezone.utc)).astimezone(_TZ_DAY).strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# C1c — pure scalar merge (design.md §5.1). Pump-side math only; the host
# injects beeminder_required_today (the sink's tempo). Zero-Split-Brain shape.
# ---------------------------------------------------------------------------

def compute_scalars(
    current_balance: Optional[float],
    start_of_day_balance: Optional[float],
    period_end_ts: Optional[float],          # epoch seconds (wallet: subscription_current_period_end)
    *,
    beeminder_required_today: Optional[float] = None,  # host-injected tempo (never wealth)
    grant: Optional[float] = None,
    cap: Optional[float] = None,
    floor: Optional[float] = None,
    now: Optional[datetime] = None,
    spent_this_period: Optional[float] = None,  # host-measured spend since the grant
    target: Optional[float] = None,
) -> Dict[str, Any]:
    """The three scalars (R7): live_balance / burned_today / burn_allowance.

    burn_allowance = min(cap, max(pump_pace, beeminder_required_today, floor)).
    The cap is the know-better gate: it refuses top-up day's ≈$100 *number*,
    not the work — the day degrades to an ordinary day. Operator may raise the
    cap; the machine never does.

    pump_pace is what is still to spend this period, spread evenly over the
    days left: (target - spent_this_period) / days_left, never below zero. So a
    slow day raises tomorrow's pace and a heavy one lowers it. When the spend
    so far is unknown, it is grant / days_left.
    """
    now = now or datetime.now(timezone.utc)
    grant = _grant() if grant is None else grant
    target = _target() if target is None else target
    cap = _cap() if cap is None else cap
    floor = _floor() if floor is None else floor

    burned: Optional[float] = None
    inflow = False
    if current_balance is not None and start_of_day_balance is not None:
        raw = start_of_day_balance - current_balance
        if raw < 0:  # a top-up inflow is flagged, never absorbed into "burned"
            inflow = True
            burned = 0.0
        else:
            burned = raw

    days_left: Optional[int] = None
    pump_pace: Optional[float] = None
    if period_end_ts:
        days_left = max(1, math.ceil((period_end_ts - now.timestamp()) / 86400))
        if spent_this_period is not None:
            pump_pace = max(0.0, target - spent_this_period) / days_left
        else:
            pump_pace = grant / days_left

    required_today = max(
        pump_pace if pump_pace is not None else 0.0,
        beeminder_required_today if beeminder_required_today is not None else 0.0,
        floor,
    )
    burn_allowance = min(cap, required_today)

    return {
        "live_balance": current_balance,
        "burned_today": round(burned, 4) if burned is not None else None,
        "burn_allowance": round(burn_allowance, 2),
        "inflow": inflow,
        "days_left_in_period": days_left,
        "pump_pace": round(pump_pace, 2) if pump_pace is not None else None,
        "beeminder_tempo_used": beeminder_required_today,
        "spent_this_period": round(spent_this_period, 2) if spent_this_period is not None else None,
        "spend_target": target,
        "monthly_floor": grant,
        "floor_remaining": (round(max(0.0, grant - spent_this_period), 2)
                            if spent_this_period is not None else None),
    }


# ---------------------------------------------------------------------------
# Neon helpers (module-level so tests monkeypatch them; psycopg2 is sync)
# ---------------------------------------------------------------------------

def _fetch_last_ok_row(user_id: str) -> Optional[Dict[str, Any]]:
    url = _neon_url()
    if not url or psycopg2 is None:
        return None
    with psycopg2.connect(url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ts, day, balance, pushed_value FROM helix_balance_log "
                "WHERE user_id = %s AND fetch_status = 'ok' ORDER BY ts DESC LIMIT 1",
                (user_id,),
            )
            row = cur.fetchone()
    if not row:
        return None
    return {"ts": row[0], "day": row[1], "balance": float(row[2]),
            "pushed_value": float(row[3]) if row[3] is not None else None}


def _fetch_last_pushed(user_id: str) -> Optional[float]:
    """Newest NON-NULL pushed_value anywhere in history — the R3 gate anchor.

    NOT the newest ok row: every silent lap logs a new ok row with
    pushed_value NULL, so anchoring on the newest row lets the gate
    oscillate push/silent/push (v0.1.0 overnight: 15 duplicate datapoints).
    """
    url = _neon_url()
    if not url or psycopg2 is None:
        return None
    with psycopg2.connect(url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pushed_value FROM helix_balance_log "
                "WHERE user_id = %s AND pushed_value IS NOT NULL "
                "ORDER BY ts DESC LIMIT 1",
                (user_id,),
            )
            row = cur.fetchone()
    return float(row[0]) if row and row[0] is not None else None


def _fetch_start_of_day_balance(user_id: str, day: str) -> Optional[float]:
    """The newest ok reading before today; else the first ok reading of today.

    Yesterday's last reading is the baseline, the same one burned_since uses, so
    spend between the last sync before midnight and the first one after it
    counts today. Taking today's first reading lost that gap: $1.30 of a real
    $2.07 on 2026-12-09, when the syncs either side of midnight were 38 min apart."""
    url = _neon_url()
    if not url or psycopg2 is None:
        return None
    with psycopg2.connect(url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT balance FROM helix_balance_log "
                "WHERE user_id = %s AND fetch_status = 'ok' AND day < %s ORDER BY ts DESC LIMIT 1",
                (user_id, day),
            )
            row = cur.fetchone()
            if row:
                return float(row[0])
            cur.execute(
                "SELECT balance FROM helix_balance_log "
                "WHERE user_id = %s AND fetch_status = 'ok' AND day = %s ORDER BY ts ASC LIMIT 1",
                (user_id, day),
            )
            row = cur.fetchone()
    return float(row[0]) if row else None


def _insert_row(user_id: str, *, day: str, balance: Optional[float], delta: Optional[float],
                source: str, fetch_status: str, inflow: bool,
                last_error: Optional[str] = None) -> int:
    url = _neon_url()
    if not url or psycopg2 is None:
        raise RuntimeError("NEON_DB_URL not set — cannot log the reading (R2)")
    with psycopg2.connect(url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO helix_balance_log "
                "(user_id, day, balance, delta, source, fetch_status, inflow, last_error) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (user_id, day, balance, delta, source, fetch_status, inflow, last_error),
            )
            rid = cur.fetchone()[0]
            conn.commit()
    return rid


def _count_failures_since_last_ok(user_id: str) -> int:
    """Failed readings since the newest ok one, from the log: the edge's and every
    laptop process's. A count kept in memory started at 0 in each new process, so
    on 2026-12-09 four failures in a row reported 1 and the dark alert never fired."""
    url = _neon_url()
    if not url or psycopg2 is None:
        return 0
    with psycopg2.connect(url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM helix_balance_log WHERE user_id = %s AND fetch_status = 'failed' "
                "AND ts > COALESCE((SELECT MAX(ts) FROM helix_balance_log "
                "WHERE user_id = %s AND fetch_status = 'ok'), '-infinity'::timestamptz)",
                (user_id, user_id),
            )
            return int(cur.fetchone()[0])


def _mark_pushed(row_id: int, pushed_value: float) -> None:
    url = _neon_url()
    if not url or psycopg2 is None:
        return
    with psycopg2.connect(url) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE helix_balance_log SET pushed_value = %s WHERE id = %s",
                        (pushed_value, row_id))
            conn.commit()


def has_pending_requests(user_id: str) -> bool:
    """Android hook: any request newer than its processed_at?"""
    url = _neon_url()
    if not url or psycopg2 is None:
        return False
    with psycopg2.connect(url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM helix_balance_requests "
                "WHERE user_id = %s AND (processed_at IS NULL OR requested_at > processed_at) LIMIT 1",
                (user_id,),
            )
            return cur.fetchone() is not None


def _mark_requests_processed(user_id: str) -> None:
    url = _neon_url()
    if not url or psycopg2 is None:
        return
    with psycopg2.connect(url) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE helix_balance_requests SET processed_at = NOW() WHERE user_id = %s",
                        (user_id,))
            conn.commit()


def minutes_since_last_ok(user_id: str) -> Optional[float]:
    """Hours-cadence self-gating for the 15-minute scheduler job."""
    url = _neon_url()
    if not url or psycopg2 is None:
        return None
    with psycopg2.connect(url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT MAX(ts) FROM helix_balance_log WHERE user_id = %s AND fetch_status = 'ok'",
                (user_id,),
            )
            ts = cur.fetchone()[0]
    if not ts:
        return None
    return (datetime.now(timezone.utc) - ts).total_seconds() / 60


# ---------------------------------------------------------------------------
# C1b — the sync lever
# ---------------------------------------------------------------------------

async def sync_helix_balance_to_beeminder(
    user_id: str,
    *,
    source: str = "api",
    force: bool = False,
    dry_run: bool = False,
    beeminder_client=None,
    beeminder_required_today: Optional[float] = None,
) -> Dict[str, Any]:
    """Fetch → log → change-gate → push → read-back. Never raises.

    Returns {ok, balance, pushed, reason, readback?}. A fetch failure is LOGGED
    as fetch_status='failed' (balance NULL) and pushes NOTHING.
    """
    _ensure_env()  # tokens/env must be loaded BEFORE the first wallet fetch
    from scripts import helix_billing
    await asyncio.to_thread(provision_helix_token, user_id)  # edge-primary enablement (best-effort)

    now = datetime.now(timezone.utc)
    day = _daystamp(now)

    wallet = await asyncio.to_thread(helix_billing.get_wallet, True)  # force fresh; M3 gate
    if wallet is None or wallet.get("balance") is None:
        why = helix_billing.last_error()
        row_id = await asyncio.to_thread(
            _insert_row, user_id, day=day, balance=None, delta=None,
            source=source, fetch_status="failed", inflow=False, last_error=why)
        await asyncio.to_thread(_mark_requests_processed, user_id)
        try:
            failures = await asyncio.to_thread(_count_failures_since_last_ok, user_id)
        except Exception as exc:  # counting is best-effort; the row is already logged
            logger.debug("helix failure count unavailable: %s", exc)
            failures = 1
        if failures >= 2:
            await _alert_balance_dark(user_id, failures)
        return {"ok": False, "balance": None, "pushed": False, "row_id": row_id,
                "reason": f"wallet fetch failed: {why or 'unknown'} (logged; nothing pushed)",
                "consecutive_failures": failures}

    balance = float(wallet["balance"])
    value = round(balance, 2)
    last = await asyncio.to_thread(_fetch_last_ok_row, user_id)
    delta = None if last is None else round(balance - last["balance"], 4)
    inflow = delta is not None and delta > 0
    row_id = await asyncio.to_thread(
        _insert_row, user_id, day=day, balance=balance, delta=delta,
        source=source, fetch_status="ok", inflow=inflow)

    result: Dict[str, Any] = {"ok": True, "balance": balance, "row_id": row_id,
                              "delta": delta, "pushed": False}

    last_pushed = await asyncio.to_thread(_fetch_last_pushed, user_id)
    if not force and last_pushed is not None and value == last_pushed:
        result["reason"] = f"unchanged since last push ({value}) — silence (R3)"
        await asyncio.to_thread(_mark_requests_processed, user_id)
        return result

    hhmm = now.strftime("%H%M")
    requestid = f"helix-balance-{day}T{hhmm}"
    comment = f"Helix balance ${value:.2f} (source={source})"

    if dry_run:
        result["reason"] = f"dry-run: would push {value} requestid={requestid}"
        return result

    if beeminder_client is None:
        from mcp_server import get_user_beeminder_client
        beeminder_client = get_user_beeminder_client(user_id)

    goal = os.getenv("HELIX_BEEMINDER_GOAL", GOAL_SLUG)
    try:
        await beeminder_client.add_datapoint(goal, value, comment=comment, requestid=requestid)
        pushed = True
    except Exception as exc:  # BeeminderAPIError
        # 422 = requestid dedupe fired = the same reading is already in (Rust twin
        # semantics, sync-service/src/lib.rs:584-594). Any other error: do NOT mark.
        if getattr(exc, "status_code", None) == 422:
            pushed = True
            result["note"] = "requestid dedupe fired (422) — already in, treated as success"
        else:
            result["reason"] = f"push failed: {exc}"
            await asyncio.to_thread(_mark_requests_processed, user_id)
            return result

    await asyncio.to_thread(_mark_pushed, row_id, value)
    await asyncio.to_thread(_mark_requests_processed, user_id)
    result["pushed"] = True
    result["reason"] = f"pushed {value} to {goal} (requestid={requestid})"

    try:
        dps = await beeminder_client.get_goal_datapoints(goal, count=1)
        if dps:
            result["readback"] = {"value": dps[0].get("value"), "comment": dps[0].get("comment"),
                                  "daystamp": dps[0].get("daystamp")}
    except Exception as exc:
        result["readback"] = {"error": str(exc)}
    return result


# ---------------------------------------------------------------------------
# Scalars exposure (C5b narrator + MCP tool read path)
# ---------------------------------------------------------------------------

def get_helix_scalars_sync(user_id: str,
                           beeminder_required_today: Optional[float] = None) -> Dict[str, Any]:
    """Latest position/velocity/allowance from Neon history + wallet. Scalar-only (R7).

    Sync core (narrator summary is a sync call path); the async wrapper below is
    for the MCP tool. Provenance (R9 spirit): a stale Neon row is LABELLED stale,
    never passed off as live.
    """
    from scripts import helix_billing

    _ensure_env()
    last = _fetch_last_ok_row(user_id)
    wallet = helix_billing.get_wallet()
    balance = float(wallet["balance"]) if wallet and wallet.get("balance") is not None \
        else (last["balance"] if last else None)
    day = _daystamp()
    sod = _fetch_start_of_day_balance(user_id, day)
    # C1a normalizes the raw API keys to period_start/period_end
    period_end = wallet.get("period_end") if wallet else None
    # unknown spend: the pace falls back to grant / days_left
    spent = spent_this_period(user_id, wallet, last)
    scalars = compute_scalars(balance, sod, float(period_end) if period_end else None,
                              beeminder_required_today=beeminder_required_today,
                              spent_this_period=spent)
    if wallet:
        scalars["balance_source"] = "live (wallet)"
    elif last:
        age_min = round((datetime.now(timezone.utc) - last["ts"]).total_seconds() / 60, 1)
        scalars["balance_source"] = f"neon_log (stale {age_min} min) — wallet fetch unavailable"
    else:
        scalars["balance_source"] = "unavailable (no log rows, no wallet)"
    return scalars


async def get_helix_scalars(user_id: str,
                            beeminder_required_today: Optional[float] = None) -> Dict[str, Any]:
    """Async wrapper around get_helix_scalars_sync."""
    return await asyncio.to_thread(get_helix_scalars_sync, user_id, beeminder_required_today)


async def _alert_balance_dark(user_id: str, count: int) -> None:
    """R6 pulse: ≥2 consecutive fetch failures → existing reminder channel, 1/day (walk-monitor pattern)."""
    url = _neon_url()
    if not url or psycopg2 is None:
        return
    try:
        today = datetime.now(timezone.utc).date()
        with psycopg2.connect(url) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM message_log WHERE date = %s AND type = %s AND user_id = %s LIMIT 1",
                            (today, "helix_balance_dark", user_id))
                if cur.fetchone():
                    return
        from twilio_sender import smart_send_message
        result = smart_send_message(
            f"🌀 Mecris: Helix balance reads failed {count}× in a row. The odometer is "
            "dark — check HELIX_BILLING_API_TOKEN / network.")
        if result.get("sent"):
            with psycopg2.connect(url) as conn:
                with conn.cursor() as cur:
                    cur.execute("INSERT INTO message_log (date, user_id, type, sent_at, status) "
                                "VALUES (%s, %s, %s, CURRENT_TIMESTAMP, 'sent')",
                                (today, user_id, "helix_balance_dark"))
                    conn.commit()
    except Exception as exc:  # the pulse alert is best-effort, never fatal
        logger.warning("helix balance dark alert failed: %s", exc)


def _resolve_cli_user_id() -> Optional[str]:
    """Same identity the live system uses: env override, else the logged-in
    credentials (pocket_id_sub), exactly like MecrisScheduler.__init__."""
    v = os.getenv("MECRIS_USER_ID") or os.getenv("DEFAULT_USER_ID")
    if v:
        return v
    try:
        from services.credentials_manager import credentials_manager
        return credentials_manager.resolve_user_id()
    except Exception:
        return None


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="Hand-drive the Helix balance → Beeminder sync")
    parser.add_argument("--user-id", default=None,
                        help="defaults to MECRIS_USER_ID/DEFAULT_USER_ID env, "
                             "else the logged-in pocket_id_sub")
    parser.add_argument("--force", action="store_true", help="push even if unchanged")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--scalars", action="store_true", help="print scalars only, no write")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)
    _ensure_env()
    user_id = args.user_id or _resolve_cli_user_id()
    if not user_id:
        print(json.dumps({"error": "no user_id: pass --user-id, set DEFAULT_USER_ID, "
                                    "or run `mecris login`"}, indent=2))
        sys.exit(1)

    async def _run():
        if args.scalars:
            return await get_helix_scalars(user_id)
        return await sync_helix_balance_to_beeminder(user_id, force=args.force, dry_run=args.dry_run)

    print(json.dumps(asyncio.run(_run()), indent=2, default=str))


if __name__ == "__main__":
    main()
