import fcntl
import logging
import asyncio
import os
import re
import uuid
import psycopg2
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, Optional, Callable, Coroutine
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger
from apscheduler.jobstores.memory import MemoryJobStore

logger = logging.getLogger("mecris.scheduler")

# Neon suspends a compute after 5 idle minutes and bills every minute it is awake.
# Until 2026-12-20 every MCP server process opened a Neon connection every 30 s for
# the leader election, so the compute never slept: ~182 CU-hours, ~$19 a month on
# the Launch plan. The owner chose a 30-minute tick (2026-12-20): the leader renews
# its lease and runs its periodic jobs on one shared beat, so Neon wakes once per
# tick. Processes on the same machine elect a leader with a local lock file and
# never touch Neon for it.
LEADER_TICK_MINUTES = 30
# Another machine may take the lead once the lease is this old. It equals the pulse
# contract's leader degraded_under (contracts/pulse_roles.json): offline means up for grabs.
LEADER_LEASE_MINUTES = 75
# How often a process checks the local lock. Free: it never leaves this machine.
LOCAL_POLL_SECONDS = 30
# After a failed Neon lease attempt, wait this long before trying again.
NEON_RETRY_MINUTES = 5
# Other leader-only loops wake this long after each grid point, so their Neon
# reads land right after the lease renewal, inside the same Neon wake.
TICK_FOLLOW_SECONDS = 15


# The leader's background jobs. Until 2026-12-21 each job asked
# `from mcp_server import scheduler` whether it led. The server runs as
# `python mcp_server.py`, so that import loaded a second copy of the module whose
# scheduler never leads: every job returned at once and none had run for months.
# The phone and the Akamai cron did the work in the meantime.
# Owner decision 2026-12-21: the jobs stay, because a new user with no cloud account
# tries Mecris by starting this server. Each one fires on the tick and logs that it
# fired, with the names of the keys it would use. Its work stays off until it is
# named in MECRIS_LEADER_JOBS (comma-separated, or "all"), so each can be checked
# and switched on by itself. "keys" are environment variable names, never values.
_BEEMINDER_KEYS = ("BEEMINDER_USERNAME", "BEEMINDER_AUTH_TOKEN", "MASTER_ENCRYPTION_KEY")
_TWILIO_KEYS = ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_WHATSAPP_FROM", "TWILIO_TO_NUMBER")
LEADER_JOBS: Dict[str, Dict[str, Any]] = {
    "reminder": {"keys": ("NEON_DB_URL", *_BEEMINDER_KEYS, *_TWILIO_KEYS, "OPENWEATHER_API_KEY")},
    "language_sync": {"keys": ("NEON_DB_URL", "CLOZEMASTER_EMAIL", "CLOZEMASTER_PASSWORD", *_BEEMINDER_KEYS)},
    "walk_sync": {"keys": ("NEON_DB_URL", *_BEEMINDER_KEYS)},
    "helix_balance": {"keys": ("NEON_DB_URL", "HELIX_BILLING_API_TOKEN", *_BEEMINDER_KEYS)},
    "cooperative_monitor": {"keys": ("NEON_DB_URL", *_TWILIO_KEYS)},
    "archivist": {"keys": ()},
}
# The scheduler whose leader jobs are registered in this process, if any.
_ACTIVE_LEADER: Optional["MecrisScheduler"] = None


def enabled_leader_jobs() -> frozenset:
    """Jobs whose work is switched on. None by default (owner decision 2026-12-21)."""
    names = {n.strip() for n in os.environ.get("MECRIS_LEADER_JOBS", "").split(",")}
    if "all" in names:
        return frozenset(LEADER_JOBS)
    return frozenset(names & set(LEADER_JOBS))


def _leader_job_fires(name: str) -> bool:
    """Log one firing of a leader job. True when its work is switched on.

    False, and no log line, when this process does not lead. The line carries the
    names of the job's keys and whether each is set: no values, no user id.
    """
    lead = _ACTIVE_LEADER
    if lead is None or not lead.is_leader:
        return False
    on = name in enabled_leader_jobs()
    keys = LEADER_JOBS[name]["keys"]
    have = [k for k in keys if os.environ.get(k)]
    lack = [k for k in keys if not os.environ.get(k)]
    logger.info(
        f"Leader job {name} fired: {'on' if on else 'off'}; "
        f"keys set: {', '.join(have) or 'none'}; keys not set: {', '.join(lack) or 'none'}"
    )
    return on


def default_lock_path(user_id: Optional[str]) -> str:
    """One leader lock per user on this machine (MECRIS_LEADER_LOCK overrides)."""
    override = os.environ.get("MECRIS_LEADER_LOCK")
    if override:
        return override
    # Only a real id names the lock. The scheduler is built at mcp_server import,
    # where a mocked credentials manager can hand back a non-string.
    name = user_id if isinstance(user_id, str) and user_id else "default"
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
    return f"/tmp/mecris_leader_{safe}.lock"


class LocalLeaderLock:
    """An exclusive flock that elects one leader among processes on this machine.

    The OS releases the lock when the holder exits or crashes, so there is no
    heartbeat. The holder writes its process id into the file so standbys can
    name the leader without asking Neon.
    """

    def __init__(self, path: str):
        self.path = path
        self._fd: Optional[int] = None
        # The id found in the file when this process took the lock: a holder that
        # died without releasing it. None after a clean release or on a new file.
        self.inherited_from: Optional[str] = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def try_acquire(self, process_id: str) -> bool:
        if self._fd is not None:
            return True
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        previous = os.read(fd, 64).decode(errors="ignore").strip()
        self.inherited_from = previous if previous and previous != process_id else None
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, process_id.encode())
        os.fsync(fd)
        self._fd = fd
        return True

    def holder(self) -> Optional[str]:
        try:
            with open(self.path) as f:
                return f.read().strip() or None
        except OSError:
            return None

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            os.ftruncate(self._fd, 0)
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None

# We need a separate task function that doesn't capture the Scheduler instance
# so it can be serialized by SQLAlchemyJobStore
async def _global_reminder_job(trigger_func_name: str, user_id: str):
    """
    Background job that runs on the leader.
    """
    try:
        if not _leader_job_fires("reminder"):
            return
        from mcp_server import trigger_reminder_check

        logger.info(f"Background job (Leader) for {user_id}: Checking for reminders (with fuzz)...")
        result = await trigger_reminder_check(user_id=user_id, apply_fuzz=True)
        if result.get("triggered"):
            logger.info(f"Reminder sent for {user_id}: {result.get('send', {}).get('method')}")
    except Exception as e:
        logger.error(f"Background reminder job failed for {user_id}: {e}")

async def _global_language_sync_job(user_id: str):
    """
    Background job that syncs Clozemaster stats to Beeminder and Neon DB.
    Now uses a fixed interval for reliability.
    """
    try:
        if not _leader_job_fires("language_sync"):
            return
        from mcp_server import language_sync_service

        logger.info(f"Background job (Leader) for {user_id}: Syncing Clozemaster stats to Beeminder...")
        
        # Perform sync
        result = await language_sync_service.sync_all(dry_run=False, user_id=user_id)
        min_safebuf = result.get("min_safebuf", 999)
        logger.info(f"Language sync completed for {user_id} (min safebuf: {min_safebuf})")
                    
    except Exception as e:
        logger.error(f"Clozemaster sync job failed for {user_id}: {e}")

async def _global_helix_balance_job(user_id: str):
    """
    Leader-only Helix wallet odometer (task 588, lever C4). Runs every
    LEADER_TICK_MINUTES (15 until 2026-12-20) with two triggers:
      - the Android hook: app POST /helix-balance/request -> helix_balance_requests
        row pending -> sync NOW (the walk-sync pattern);
      - the hourly cadence (R1, same family as reviewstack sync): skipped while
        the newest ok reading is < 55 min old and no request is pending.
    The push itself is change-gated inside the lever (R3), so extra runs are
    silence, not datapoints. Fetch failures are logged rows; >= 2 consecutive
    fires the R6 pulse inside the lever.

    Edge-primary (rev): the Rust edge now syncs inline on POST /helix-balance/request
    (users.helix_api_token_encrypted, provisioned by provision_helix_token on each
    leader sync). This job is the FALLBACK: it covers users whose token was never
    provisioned, edge/wallet outages, and the R1 hourly pulse with the laptop open.
    Both actors share the requestid scheme + Neon log, so a race dedupes (422).
    """
    try:
        if not _leader_job_fires("helix_balance"):
            return

        from scripts.helix_balance_scraper import (
            has_pending_requests, minutes_since_last_ok, sync_helix_balance_to_beeminder)
        pending = await asyncio.to_thread(has_pending_requests, user_id)
        mins_since_ok = await asyncio.to_thread(minutes_since_last_ok, user_id)
        if not pending and mins_since_ok is not None and mins_since_ok < 55:
            return  # cadence gate: fresh reading on file, nobody asked

        source = "api" + ("+app_request" if pending else "")
        result = await sync_helix_balance_to_beeminder(user_id, source=source)
        if result.get("pushed"):
            logger.info(f"Helix balance datapoint pushed for {user_id}: {result.get('reason')}")
        elif not result.get("ok"):
            logger.warning(f"Helix balance read failed for {user_id}: {result.get('reason')}")
        else:
            logger.debug(f"Helix balance sync for {user_id}: {result.get('reason')}")
    except Exception as e:
        logger.error(f"Helix balance job failed for {user_id}: {e}")

async def _global_walk_sync_job(user_id: str):
    """
    Background job that checks Neon for pending walk inferences and syncs them to Beeminder.
    """
    try:
        if not _leader_job_fires("walk_sync"):
            return
        from mcp_server import get_user_beeminder_client

        beeminder_client = get_user_beeminder_client(user_id)
            
        neon_url = os.getenv("NEON_DB_URL")
        if not neon_url:
            return
            
        import psycopg2
        
        pending_walks = []
        with psycopg2.connect(neon_url) as conn:
            with conn.cursor() as cur:
                # We target 'logging' status which is used by the Spin backend
                cur.execute("SELECT id, start_time, step_count, distance_meters, distance_source FROM walk_inferences WHERE status = 'logging' AND user_id = %s", (user_id,))
                rows = cur.fetchall()
                for row in rows:
                    pending_walks.append({
                        'id': row[0],
                        'start_time': row[1],
                        'step_count': row[2],
                        'distance_meters': row[3],
                        'distance_source': row[4]
                    })
        
        if not pending_walks:
            return
            
        logger.info(f"Background job (Leader) for {user_id}: Found {len(pending_walks)} walks to sync. Synchronizing...")
        for walk in pending_walks:
            try:
                # get user configuration
                with psycopg2.connect(neon_url) as conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT beeminder_goal FROM users WHERE pocket_id_sub = %s", (user_id,))
                        row = cur.fetchone()
                        beeminder_goal = row[0] if row else 'bike'
                
                goal = beeminder_goal
                
                # Health Connect distance is the TOTAL for the day so far.
                # We use a daystamp-based request_id so Beeminder overwrites the day's total
                # instead of summing snapshots.
                miles = float(walk['distance_meters']) / 1609.34
                
                # Use US/Eastern daystamp for the request_id to align with Beeminder
                import zoneinfo
                eastern = zoneinfo.ZoneInfo("US/Eastern")
                if isinstance(walk['start_time'], datetime):
                    dt = walk['start_time']
                else:
                    # Parse ISO string if needed
                    from dateutil.parser import parse
                    dt = parse(walk['start_time'])
                
                daystamp = dt.astimezone(eastern).strftime("%Y%m%d")
                request_id = f"{user_id}_{daystamp}"
                
                comment = f"Logged via Mecris MCP Sync (Steps: {walk['step_count']}, Source: {walk['distance_source']})"
                
                # Push (Beeminder handles deduplication/update via requestid)
                success = await beeminder_client.add_datapoint(goal, miles, comment=comment, requestid=request_id)
                if success:
                    with psycopg2.connect(neon_url) as conn:
                        with conn.cursor() as cur:
                            cur.execute("UPDATE walk_inferences SET status = 'logged' WHERE id = %s", (walk['id'],))
                        conn.commit()
            except Exception as e:
                logger.error(f"Failed to sync walk {walk['id']} for user {user_id}: {e}")

    except Exception as e:
        logger.error(f"Neon walk sync job failed for {user_id}: {e}")

async def _global_archivist_job(user_id: str):
    """
    Background job that fires a ghost archivist pulse every LEADER_TICK_MINUTES.
    Yields silently when a human session is active.
    """
    try:
        if not _leader_job_fires("archivist"):
            return

        from ghost.archivist import run as archivist_run
        await archivist_run(user_id=user_id)
        logger.info(f"Archivist pulse logged for {user_id}")
    except Exception as e:
        logger.error(f"Archivist job failed for {user_id}: {e}")


async def _global_cooperative_monitor_job(user_id: str):
    """
    Background job that monitors the Android heartbeat and sends alerts if dark for > 4 hours.
    """
    try:
        if not _leader_job_fires("cooperative_monitor"):
            return
            
        neon_url = os.getenv("NEON_DB_URL")
        if not neon_url:
            return

        import psycopg2
        from psycopg2.extras import RealDictCursor
        from twilio_sender import smart_send_message

        with psycopg2.connect(neon_url) as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                # Scoped by user_id
                cur.execute("SELECT heartbeat FROM scheduler_election WHERE role = 'android_client' AND user_id = %s", (user_id,))
                row = cur.fetchone()
                
                if row and row['heartbeat']:
                    last_hb = row['heartbeat']
                    if datetime.now(timezone.utc) - last_hb > timedelta(hours=4):
                        logger.warning(f"Android worker for {user_id} is DARK (> 4h). Sending alert.")
                        # Check message log to prevent spamming
                        today = datetime.now().date()
                        cur.execute("SELECT 1 FROM message_log WHERE date = %s AND type = 'android_dark' AND user_id = %s", (today, user_id))
                        if not cur.fetchone():
                            msg = "🤖 Mecris: I haven't heard from your phone's background worker in over 4 hours. Please open the Mecris-Go app to ensure sync is active! 🐕"
                            # Note: smart_send_message needs to be user-aware in the future
                            result = smart_send_message(msg)
                            if result.get("sent"):
                                cur.execute("INSERT INTO message_log (date, type, sent_at, user_id) VALUES (%s, 'android_dark', NOW(), %s)", (today, user_id))
                                conn.commit()
                else:
                    logger.info(f"No android_client heartbeat record found yet for {user_id}.")

    except Exception as e:
        logger.error(f"Cooperative monitor job failed for {user_id}: {e}")

from services.credentials_manager import credentials_manager

class MecrisScheduler:
    def __init__(self, trigger_reminder_func: Optional[Callable] = None, user_id: str = None,
                 lock_path: Optional[str] = None):
        self.neon_url = os.getenv("NEON_DB_URL")
        self.user_id = user_id or credentials_manager.resolve_user_id()
        
        if not self.neon_url:
            logger.error("MecrisScheduler: NEON_DB_URL not found.")
            raise EnvironmentError("NEON_DB_URL must be set for persistent scheduler operation.")

        # Jobs live in memory: the leader registers them when elected, and a Neon
        # jobstore made every process poll Neon whenever a job came due.
        jobstores = {'default': MemoryJobStore()}

        job_defaults = {
            'misfire_grace_time': 3600
        }
        self.scheduler = AsyncIOScheduler(jobstores=jobstores, job_defaults=job_defaults)
        self.process_id = str(uuid.uuid4())[:8]
        self.is_leader = False
        self.running = False
        self._election_task = None
        # Cached flag: True if scheduler_election has observability columns (migration v8+).
        # None = unknown (check on first write). False = columns absent (pre-migration).
        self._has_obs_columns: Optional[bool] = None
        # In-memory mirror of the last obs write — updated by _write_obs_status().
        # Allows get_narrator_context to surface current scheduler state without a DB query.
        self.last_status: Optional[str] = None
        self.intent: Optional[str] = None
        self.last_error: Optional[str] = None
        # Process id named in the leader row at the last election pass (#346).
        self.leader_process_id: Optional[str] = None
        self._local_lock = LocalLeaderLock(lock_path or default_lock_path(self.user_id))
        # The tick grid: Neon lease renewals and leader jobs fire at anchor + k * tick.
        self._tick_anchor: Optional[datetime] = None
        self._next_neon_at: Optional[datetime] = None

    @property
    def role_state(self) -> str:
        """'leader', 'standby' (another process leads) or 'starting' (no election seen yet)."""
        if self.is_leader:
            return "leader"
        return "standby" if self.leader_process_id else "starting"

    def _mark_standby(self, leader_id: Optional[str]) -> None:
        """Record standby in memory. Standby is a state, not an error (#346)."""
        self.leader_process_id = leader_id
        self.last_status = f"standby (leader {leader_id or 'unknown'})"
        self.intent = "standby"
        self.last_error = None

    def start(self):
        """Start the coordination engine."""
        if not self.running:
            self._init_db()
            self.running = True
            self._election_task = asyncio.create_task(self._election_loop())
            self.scheduler.start()
            logger.info(f"Mecris Coordination Engine started (PID: {self.process_id}).")

    def _init_db(self):
        """Initialize the coordination tables."""
        if self.neon_url:
            try:
                with psycopg2.connect(self.neon_url) as conn:
                    with conn.cursor() as cur:
                        cur.execute("""
                            CREATE TABLE IF NOT EXISTS scheduler_election (
                                user_id TEXT,
                                role TEXT,
                                process_id TEXT,
                                heartbeat TIMESTAMP WITH TIME ZONE,
                                PRIMARY KEY (user_id, role)
                            )
                        """)
                        if self.user_id:
                            cur.execute("INSERT INTO scheduler_election (user_id, role) VALUES (%s, 'leader') ON CONFLICT DO NOTHING", (self.user_id,))
                return
            except Exception as e:
                logger.error(f"Neon scheduler init failed: {e}. SQLite fallback is disabled.")
                raise ConnectionError(f"Critical error: Neon database is required but unreachable: {e}")
        else:
            raise EnvironmentError("NEON_DB_URL must be set. SQLite fallback is no longer supported.")

    async def _election_loop(self):
        """Local lock every LOCAL_POLL_SECONDS; Neon lease once per tick, holder only."""
        while self.running:
            try:
                await self._election_step(datetime.now(timezone.utc))
                await asyncio.sleep(LOCAL_POLL_SECONDS)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Election error: {e}")
                await asyncio.sleep(LOCAL_POLL_SECONDS)

    async def _election_step(self, now: datetime) -> None:
        """One election pass. Only the local lock holder talks to Neon, once per tick."""
        if not self._local_lock.try_acquire(self.process_id):
            # Another process on this machine leads; it owns the Neon lease.
            if self.is_leader:
                self.is_leader = False
                self._stop_leader_jobs()
            self._mark_standby(self._local_lock.holder())
            return
        if self._next_neon_at is not None and now < self._next_neon_at:
            return
        if self._tick_anchor is None:
            self._tick_anchor = now
        try:
            await self._attempt_leadership()
        except Exception as e:
            logger.error(f"Neon lease attempt failed: {e}")
            self._next_neon_at = now + timedelta(minutes=NEON_RETRY_MINUTES)
            return
        tick = timedelta(minutes=LEADER_TICK_MINUTES)
        self._next_neon_at = self._tick_anchor + ((now - self._tick_anchor) // tick + 1) * tick

    def _write_obs_status(self, cur, last_status: str, intent: str, error: str = None) -> None:
        """Write last_status, intent, and optionally last_error to scheduler_election.

        Uses a SAVEPOINT so that a missing column does not abort the outer transaction.
        Sets self._has_obs_columns = False and logs at DEBUG if columns are absent.
        Pass error=str(exc) to record the exception string in last_error; omit to write NULL.
        """
        if self._has_obs_columns is False:
            return
        try:
            cur.execute("SAVEPOINT obs_write")
            cur.execute(
                "UPDATE scheduler_election SET last_status = %s, intent = %s, last_error = %s "
                "WHERE user_id = %s AND role = 'leader' AND process_id = %s",
                (last_status, intent, error, self.user_id, self.process_id),
            )
            cur.execute("RELEASE SAVEPOINT obs_write")
            self._has_obs_columns = True
            self.last_status = last_status
            self.intent = intent
            self.last_error = error
        except Exception:
            cur.execute("ROLLBACK TO SAVEPOINT obs_write")
            cur.execute("RELEASE SAVEPOINT obs_write")
            if self._has_obs_columns is None:
                logger.debug(
                    "Observability columns absent in scheduler_election — run migrate_v8_observability.py"
                )
            self._has_obs_columns = False

    def seconds_until_next_tick(self, now: datetime) -> float:
        """Seconds until TICK_FOLLOW_SECONDS past the next grid point (one tick before any anchor)."""
        tick = timedelta(minutes=LEADER_TICK_MINUTES)
        anchor = getattr(self, "_tick_anchor", None)
        if anchor is None:
            return tick.total_seconds()
        follow = timedelta(seconds=TICK_FOLLOW_SECONDS)
        target = anchor + ((now - anchor - follow) // tick + 1) * tick + follow
        return (target - now).total_seconds()

    async def _attempt_leadership(self):
        """Try to claim or maintain the leader role."""
        if not self.user_id:
            return

        now = datetime.now(timezone.utc)
        timeout = now - timedelta(minutes=LEADER_LEASE_MINUTES)
        
        if self.neon_url:
            try:
                with psycopg2.connect(self.neon_url) as conn:
                    with conn.cursor() as cur:
                        # 1. Try to claim if the slot is empty, stale, or held by the dead
                        # process this one took the local lock from. Holding that lock
                        # proves the process is gone, so its lease need not run out:
                        # on 2026-12-21 a restart left no leader for up to 105 minutes.
                        # With nobody inherited the id is NULL, which matches no row.
                        cur.execute(
                            "UPDATE scheduler_election SET process_id = %s, heartbeat = %s "
                            "WHERE user_id = %s AND role = 'leader' AND (process_id = %s OR heartbeat < %s OR process_id IS NULL OR process_id = %s)",
                            (self.process_id, now, self.user_id, self.process_id, timeout, self._local_lock.inherited_from)
                        )
                        
                        if cur.rowcount > 0:
                            if not self.is_leader:
                                logger.info(f"🏆 Process {self.process_id} ELECTED as Leader for {self.user_id} (Neon).")
                                self.is_leader = True
                            self.leader_process_id = self.process_id
                            self._write_obs_status(cur, "Elected as leader", "claim leadership")
                        else:
                            # Check if WE are currently the leader
                            cur.execute("SELECT process_id, heartbeat FROM scheduler_election WHERE user_id = %s AND role = 'leader'", (self.user_id,))
                            row = cur.fetchone()
                            leader_id = row[0] if row else None
                            if self.is_leader:
                                if not row or row[0] != self.process_id:
                                    logger.warning(f"🏳️ Process {self.process_id} LOST leadership for {self.user_id} (Neon). Current leader: {leader_id or 'None'}")
                                    self.is_leader = False
                                    standby = f"standby (leader {leader_id or 'unknown'})"
                                    self._write_obs_status(cur, standby, "standby")
                                    self._mark_standby(leader_id)
                                    self._stop_leader_jobs()
                                else:
                                    # We are still leader, maintain heartbeat
                                    cur.execute("UPDATE scheduler_election SET heartbeat = %s WHERE user_id = %s AND role = 'leader' AND process_id = %s", (now, self.user_id, self.process_id))
                                    self.leader_process_id = self.process_id
                                    self._write_obs_status(cur, "Heartbeat active", "maintain leadership")
                                    logger.debug(f"💓 Leader {self.process_id} heartbeat active.")
                            else:
                                # Another process leads: label only, in memory (that row is not ours to write).
                                self._mark_standby(leader_id)
                if self.is_leader:
                    await self._start_leader_jobs()
                return
            except Exception as e:
                logger.error(f"Neon leadership attempt failed for {self.user_id}: {e}")

        raise RuntimeError("MecrisScheduler: Neon connection not active. Cannot attempt leadership.")

    async def _start_leader_jobs(self):
        """Register recurring jobs that only the leader should run."""
        from ghost.presence import is_human_present, SYSTEM_LOCK_PATH
        if is_human_present(SYSTEM_LOCK_PATH):
            logger.info("Human presence detected. Proceeding with autonomous registration (observant mode).")
        
        # The jobs ask this scheduler, not an imported one, whether it leads.
        global _ACTIVE_LEADER
        _ACTIVE_LEADER = self
        # Every job fires on the tick grid, so Neon wakes once per tick.
        tick_start = getattr(self, "_tick_anchor", None)
        for attempt in range(5):
            try:
                # IDs are scoped by user_id
                reminder_job_id = f'auto_reminder_check_{self.user_id}'
                lang_sync_job_id = f'auto_language_sync_{self.user_id}'
                walk_sync_job_id = f'auto_walk_sync_{self.user_id}'
                helix_balance_job_id = f'auto_helix_balance_{self.user_id}'
                monitor_job_id = f'auto_cooperative_monitor_{self.user_id}'
                archivist_job_id = f'auto_archivist_{self.user_id}'

                if not self.scheduler.get_job(reminder_job_id):
                    self.scheduler.add_job(
                        _global_reminder_job, 
                        'interval',
                        minutes=LEADER_TICK_MINUTES,
                        start_date=tick_start,
                        id=reminder_job_id,
                        args=['trigger_reminder_check', self.user_id],
                        replace_existing=True
                    )
                
                if not self.scheduler.get_job(lang_sync_job_id):
                    self.scheduler.add_job(
                        _global_language_sync_job,
                        'interval',
                        minutes=2 * LEADER_TICK_MINUTES,
                        start_date=tick_start,
                        id=lang_sync_job_id,
                        args=[self.user_id],
                        replace_existing=True
                    )
                
                if not self.scheduler.get_job(walk_sync_job_id):
                    self.scheduler.add_job(
                        _global_walk_sync_job,
                        'interval',
                        minutes=LEADER_TICK_MINUTES,
                        start_date=tick_start,
                        id=walk_sync_job_id,
                        args=[self.user_id],
                        replace_existing=True
                    )

                if not self.scheduler.get_job(helix_balance_job_id):
                    self.scheduler.add_job(
                        _global_helix_balance_job,
                        'interval',
                        minutes=LEADER_TICK_MINUTES,
                        start_date=tick_start,
                        id=helix_balance_job_id,
                        args=[self.user_id],
                        replace_existing=True
                    )

                if not self.scheduler.get_job(monitor_job_id):
                    self.scheduler.add_job(
                        _global_cooperative_monitor_job,
                        'interval',
                        minutes=2 * LEADER_TICK_MINUTES,
                        start_date=tick_start,
                        id=monitor_job_id,
                        args=[self.user_id],
                        replace_existing=True
                    )

                if not self.scheduler.get_job(archivist_job_id):
                    self.scheduler.add_job(
                        _global_archivist_job,
                        'interval',
                        minutes=LEADER_TICK_MINUTES,
                        start_date=tick_start,
                        id=archivist_job_id,
                        args=[self.user_id],
                        replace_existing=True
                    )
                break
            except Exception as e:
                if "database is locked" in str(e).lower() and attempt < 4:
                    await asyncio.sleep(1)
                else:
                    if attempt == 4:
                        logger.error(f"Failed to start leader jobs after 5 attempts for {self.user_id}: {e}")
                    break

    def _stop_leader_jobs(self):
        """Remove jobs when leadership is lost."""
        try:
            if self.scheduler.running:
                self.scheduler.remove_job(f'auto_reminder_check_{self.user_id}')
                self.scheduler.remove_job(f'auto_language_sync_{self.user_id}')
                self.scheduler.remove_job(f'auto_walk_sync_{self.user_id}')
                self.scheduler.remove_job(f'auto_helix_balance_{self.user_id}')
                self.scheduler.remove_job(f'auto_cooperative_monitor_{self.user_id}')
                self.scheduler.remove_job(f'auto_archivist_{self.user_id}')
        except: pass

    def _update_heartbeat(self, role: str, process_id: str, user_id: str):
        """Record a heartbeat for a specific role and process."""
        if not self.neon_url:
            return

        now = datetime.now(timezone.utc)
        try:
            with psycopg2.connect(self.neon_url) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO scheduler_election (user_id, role, process_id, heartbeat) "
                        "VALUES (%s, %s, %s, %s) "
                        "ON CONFLICT (user_id, role) DO UPDATE SET process_id = EXCLUDED.process_id, heartbeat = EXCLUDED.heartbeat",
                        (user_id, role, process_id, now)
                    )
        except Exception as e:
            logger.error(f"Failed to update heartbeat for {role}/{process_id}: {e}")

    def enqueue_delayed_message(self, message: str, delay_minutes: int, to_number: Optional[str] = None):
        """Enqueue a job into the shared job store."""
        run_time = datetime.now(timezone.utc) + timedelta(minutes=delay_minutes)
        job_id = f"msg_{int(run_time.timestamp())}_{self.process_id}"
        
        from twilio_sender import smart_send_message
        
        for attempt in range(5):
            try:
                self.scheduler.add_job(
                    smart_send_message,
                    trigger=DateTrigger(run_date=run_time),
                    args=[message, to_number],
                    id=job_id
                )
                logger.info(f"Enqueued delayed message at {run_time.isoformat()} (ID: {job_id})")
                return {"job_id": job_id, "run_at": run_time.isoformat(), "leader": self.is_leader}
            except Exception as e:
                if ("database is locked" in str(e).lower() or "deadlock" in str(e).lower()) and attempt < 4:
                    import time
                    time.sleep(1)
                else:
                    logger.error(f"Failed to enqueue message: {e}")
                    return {"error": str(e), "leader": self.is_leader}
        
        return {"error": "Failed to enqueue after retries", "leader": self.is_leader}

    def get_queue(self):
        """View all pending jobs in the shared store."""
        try:
            jobs = self.scheduler.get_jobs()
            return [
                {
                    "id": j.id, 
                    "next_run": j.next_run_time.isoformat() if j.next_run_time else None,
                    "func": j.func_ref
                } 
                for j in jobs
            ]
        except:
            return []

    def shutdown_lock_only(self):
        """Release the local leader lock without touching Neon or APScheduler."""
        lock = getattr(self, "_local_lock", None)
        if lock is not None:
            lock.release()

    def shutdown(self):
        self.running = False
        if self._election_task:
            self._election_task.cancel()
        if self.is_leader:
            if self.neon_url:
                try:
                    with psycopg2.connect(self.neon_url) as conn:
                        with conn.cursor() as cur:
                            cur.execute("UPDATE scheduler_election SET process_id = NULL WHERE user_id = %s AND process_id = %s", (self.user_id, self.process_id))
                except: pass
        
        self.shutdown_lock_only()
        if self.scheduler.running:
            self.scheduler.shutdown()
        logger.info(f"Mecris Coordination Engine shut down (PID: {self.process_id}).")
