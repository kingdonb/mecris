#!/usr/bin/env python3
"""
Groq Odometer Tracker - Solving the monthly cumulative usage problem

This system tracks Groq's monotonically increasing monthly usage (odometer)
and intelligently handles month boundaries, missed readings, and reminder scheduling.
"""

import json
from datetime import datetime, date, timedelta
from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass
from enum import Enum
import logging
import os
import psycopg2
from psycopg2.extras import RealDictCursor

logger = logging.getLogger("groq_odometer")

class OdometerStatus(Enum):
    NORMAL = "normal"              # Mid-month, tracking normally
    APPROACHING_RESET = "approaching"  # Last 3 days of month
    NEEDS_READING = "needs_reading"   # User should input current value
    RESET_DETECTED = "reset_detected" # Odometer has reset to 0
    STALE = "stale"                # No reading for >7 days

@dataclass
class OdometerReading:
    timestamp: str
    month: str  # YYYY-MM format
    value: float  # Cumulative cost for the month
    is_final: bool  # True if this is the last reading of the month
    notes: str = ""

class GroqOdometerTracker:
    def __init__(self, user_id: str = None):
        self.neon_url = os.getenv("NEON_DB_URL")
        self.user_id = user_id or os.getenv("DEFAULT_USER_ID")
        if not self.neon_url:
            logger.warning("NEON_DB_URL not set in GroqOdometerTracker. Odometer tracking will fail.")
        else:
            self.init_database()
        
    def resolve_user_id(self, user_id: str) -> str:
        """Resolve familiar_id (e.g. 'yebyen') to pocket_id_sub (UUID)."""
        if not self.neon_url or not user_id:
            return user_id or self.user_id
            
        try:
            with psycopg2.connect(self.neon_url) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT pocket_id_sub FROM users WHERE familiar_id = %s", (user_id,))
                    row = cur.fetchone()
                    if row:
                        return row[0]
        except Exception as e:
            logger.error(f"GroqOdometerTracker: resolve_user_id failed: {e}")
            
        return user_id

    def init_database(self):
        """Initialize odometer tracking tables in Neon."""
        try:
            with psycopg2.connect(self.neon_url) as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        CREATE TABLE IF NOT EXISTS groq_odometer_readings (
                            id SERIAL PRIMARY KEY,
                            timestamp TIMESTAMPTZ NOT NULL,
                            month TEXT NOT NULL,
                            cumulative_value DOUBLE PRECISION NOT NULL,
                            is_final_reading BOOLEAN DEFAULT FALSE,
                            is_reset BOOLEAN DEFAULT FALSE,
                            notes TEXT DEFAULT '',
                            created_at TIMESTAMPTZ NOT NULL
                        )
                    """)
                    cur.execute("""
                        CREATE TABLE IF NOT EXISTS groq_monthly_summaries (
                            month TEXT PRIMARY KEY,
                            total_cost DOUBLE PRECISION NOT NULL,
                            first_reading_date DATE,
                            last_reading_date DATE,
                            reading_count INTEGER,
                            finalized BOOLEAN DEFAULT FALSE,
                            created_at TIMESTAMPTZ NOT NULL,
                            updated_at TIMESTAMPTZ NOT NULL
                        )
                    """)
                    cur.execute("""
                        CREATE TABLE IF NOT EXISTS groq_reminders (
                            id SERIAL PRIMARY KEY,
                            reminder_type TEXT NOT NULL,
                            scheduled_for DATE NOT NULL,
                            sent BOOLEAN DEFAULT FALSE,
                            sent_at TIMESTAMPTZ,
                            response TEXT,
                            created_at TIMESTAMPTZ NOT NULL
                        )
                    """)
            logger.info("GroqOdometerTracker: Neon database initialized successfully.")
        except Exception as e:
            logger.error(f"GroqOdometerTracker: Neon init failed: {e}.")
    
    def record_odometer_reading(self, value: float, notes: str = "", month: Optional[str] = None, user_id: str = None) -> Dict:
        """Record a new odometer reading, handling month boundaries intelligently."""
        target_user_id = self.resolve_user_id(user_id)
        if not self.neon_url:
            return {"recorded": False, "reason": "No DB configured"}
            
        from datetime import timezone
        import calendar
        now = datetime.now(timezone.utc)
        target_month = month if month else now.strftime("%Y-%m")
        
        # Check for odometer reset (only for current month recordings)
        last_reading = self.get_last_reading(target_user_id)
        reset_detected = False
        
        if last_reading and not month:
            last_month = last_reading['month']
            last_value = last_reading['value']
            
            if value < last_value and target_month != last_month:
                reset_detected = True
                self._finalize_month(last_month, last_value, target_user_id)
            elif target_month != last_month and value < 1.0:
                reset_detected = True
                self._finalize_month(last_month, last_value, target_user_id)
        
        try:
            # For historical records, use the last day of the specified month at 12:00 noon UTC
            if month:
                year, m = map(int, month.split("-"))
                _, last_day = calendar.monthrange(year, m)
                historical_date = datetime(year, m, last_day, 12, 0, tzinfo=timezone.utc)
                record_timestamp = historical_date
            else:
                record_timestamp = now

            with psycopg2.connect(self.neon_url) as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        INSERT INTO groq_odometer_readings 
                        (timestamp, month, cumulative_value, is_reset, notes, created_at, user_id)
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """, (record_timestamp, target_month, value, reset_detected, notes, now, target_user_id))
                    
                    # Update summary
                    self._update_monthly_summary_neon(cur, target_month, value, target_user_id)

            # A backfill for a month that has already ended is that month's
            # final reading. Without this the month stays unfinalized and
            # check_reminder_needs reports it as not recorded (#406).
            finalized = bool(month) and target_month < now.strftime("%Y-%m")
            if finalized:
                self._finalize_month(target_month, value, target_user_id)

            # Daily usage and reminder
            daily_usage = self._calculate_daily_usage(target_month, value) if not month else 0.0
            return {
                "recorded": True, "month": target_month, "cumulative_value": value,
                "reset_detected": reset_detected, "daily_usage_estimate": daily_usage,
                "reminder_status": self.check_reminder_needs(target_user_id) if not month else {"status": "historical"},
                "timestamp": record_timestamp.isoformat(), "historical_record": bool(month),
                "finalized": finalized,
                "source": "neon"
            }
        except Exception as e:
            logger.error(f"GroqOdometerTracker: Neon record_odometer_reading failed: {e}")
            raise

    def get_last_reading(self, user_id: str = None) -> Optional[Dict]:
        """Get the most recent odometer reading."""
        target_user_id = self.resolve_user_id(user_id)
        if not self.neon_url: return None
        try:
            with psycopg2.connect(self.neon_url) as conn:
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute("""
                        SELECT timestamp, created_at, month, cumulative_value as value, is_final_reading as is_final, is_reset
                        FROM groq_odometer_readings
                        WHERE user_id = %s
                        ORDER BY created_at DESC
                        LIMIT 1
                    """, (target_user_id,))
                    row = cur.fetchone()
                    if row:
                        row['timestamp'] = row['timestamp'].isoformat()
                        row['created_at'] = row['created_at'].isoformat()
                        return dict(row)
        except Exception as e:
            logger.error(f"GroqOdometerTracker: Neon get_last_reading failed: {e}")
        return None
    
    def _calculate_daily_usage(self, month: str, current_value: float) -> float:
        now = datetime.now()
        day_of_month = now.day
        if day_of_month > 0:
            return current_value / day_of_month
        return 0.0
    
    def _finalize_month(self, month: str, final_value: float, user_id: str):
        """Mark a month as finalized with its total cost."""
        if not self.neon_url: return
        now = datetime.now()
        try:
            with psycopg2.connect(self.neon_url) as conn:
                with conn.cursor() as cur:
                    cur.execute("UPDATE groq_odometer_readings SET is_final_reading = TRUE WHERE month = %s AND user_id = %s", (month, user_id))
                    cur.execute("UPDATE groq_monthly_summaries SET total_cost = %s, finalized = TRUE, updated_at = %s WHERE month = %s AND user_id = %s", (final_value, now, month, user_id))
        except Exception as e:
            logger.error(f"GroqOdometerTracker: Neon _finalize_month failed: {e}")
    
    def _update_monthly_summary_neon(self, cur, month: str, value: float, user_id: str):
        now = datetime.now()
        cur.execute("SELECT month FROM groq_monthly_summaries WHERE month = %s AND user_id = %s", (month, user_id))
        if cur.fetchone():
            cur.execute("UPDATE groq_monthly_summaries SET total_cost = %s, last_reading_date = %s, reading_count = reading_count + 1, updated_at = %s WHERE month = %s AND user_id = %s", (value, now.date(), now, month, user_id))
        else:
            cur.execute("INSERT INTO groq_monthly_summaries (month, total_cost, first_reading_date, last_reading_date, reading_count, created_at, updated_at, user_id) VALUES (%s, %s, %s, %s, 1, %s, %s, %s)", (month, value, now.date(), now.date(), now, now, user_id))
    
    def check_reminder_needs(self, user_id: str = None) -> Dict:
        """Check if we need to remind the user about readings."""
        target_user_id = self.resolve_user_id(user_id)
        now = datetime.now()
        status = OdometerStatus.NORMAL
        reminders_needed = []
        
        days_until_month_end = self._days_until_month_end()
        if days_until_month_end <= 3:
            status = OdometerStatus.APPROACHING_RESET
            reminders_needed.append({"type": "month_end", "urgency": "high" if days_until_month_end <= 1 else "medium", "message": f"📊 Groq usage reading needed in {days_until_month_end} days"})
        
        last_reading = self.get_last_reading(target_user_id)
        days_since = None
        if last_reading:
            # Use created_at for "stale" calculation, as timestamp might be backdated to month-start
            last_actual = datetime.fromisoformat(last_reading['created_at'].replace('Z', '+00:00'))
            days_since = (now.astimezone() - last_actual.astimezone()).days
            if days_since > 7:
                status = OdometerStatus.STALE
                reminders_needed.append({"type": "stale_data", "urgency": "low", "message": f"📈 Groq data is {days_since} days old"})
        else:
            status = OdometerStatus.NEEDS_READING
            reminders_needed.append({"type": "initial_reading", "urgency": "medium", "message": "🆕 No Groq data recorded yet"})
        
        if now.day <= 3 and self.neon_url:
            last_month = (now.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
            finalized = False
            try:
                with psycopg2.connect(self.neon_url) as conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT finalized FROM groq_monthly_summaries WHERE month = %s AND user_id = %s", (last_month, target_user_id))
                        row = cur.fetchone()
                        if row: finalized = row[0]
            except Exception as e:
                logger.error(f"GroqOdometerTracker: Neon check_reminder_needs failed: {e}")
            
            if not finalized:
                reminders_needed.append({"type": "missed_month_end", "urgency": "high", "message": f"⚠️ Last month's Groq usage not recorded: {last_month}"})
        
        return {
            "status": status.value, "reminders": reminders_needed, "days_until_reset": days_until_month_end,
            "last_reading_age_days": days_since if last_reading else None
        }
    
    def _days_until_month_end(self) -> int:
        now = datetime.now()
        if now.month == 12: last_day = date(now.year + 1, 1, 1) - timedelta(days=1)
        else: last_day = date(now.year, now.month + 1, 1) - timedelta(days=1)
        return (last_day - now.date()).days
    
    def get_usage_for_virtual_budget(self, user_id: str = None) -> Dict:
        target_user_id = self.resolve_user_id(user_id)
        if not self.neon_url: return {"has_data": False, "error": "No DB Configured"}
        now = datetime.now()
        current_month = now.strftime("%Y-%m")
        try:
            with psycopg2.connect(self.neon_url) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT cumulative_value, timestamp FROM groq_odometer_readings WHERE month = %s AND user_id = %s ORDER BY timestamp DESC LIMIT 1", (current_month, target_user_id))
                    curr = cur.fetchone()
                    if not curr: return {"has_data": False, "needs_reading": True}
                    
                    val, ts = curr[0], curr[1]
                    day = now.day
                    avg = val / day if day > 0 else 0
                    
                    yesterday = now - timedelta(days=1)
                    cur.execute("SELECT cumulative_value FROM groq_odometer_readings WHERE user_id = %s AND timestamp::date = %s ORDER BY timestamp DESC LIMIT 1", (target_user_id, yesterday.date()))
                    yest = cur.fetchone()
                    diff = val - yest[0] if yest else 0
                    return {"has_data": True, "month": current_month, "cumulative_cost": val, "daily_average": avg, "daily_actual": diff if diff > 0 else avg, "day_of_month": day, "last_reading": ts.isoformat()}
        except Exception as e:
            logger.error(f"GroqOdometerTracker: Neon get_usage_for_virtual_budget failed: {e}")
            return {"has_data": False, "error": str(e)}
    
    def generate_narrator_context(self, user_id: str = None) -> Dict:
        target_user_id = self.resolve_user_id(user_id)
        reminder_status = self.check_reminder_needs(target_user_id)
        usage_data = self.get_usage_for_virtual_budget(target_user_id)
        context = {
            "groq_tracking": {
                "status": reminder_status["status"], "has_current_data": usage_data.get("has_data", False),
                "days_until_reset": reminder_status["days_until_reset"], "needs_action": len(reminder_status["reminders"]) > 0
            }
        }
        if reminder_status["reminders"]:
            urgent = [r for r in reminder_status["reminders"] if r["urgency"] == "high"]
            if urgent: context["groq_tracking"]["urgent_reminder"] = urgent[0]["message"]
        if usage_data.get("has_data"):
            context["groq_tracking"]["current_month_spend"] = usage_data["cumulative_cost"]
            context["groq_tracking"]["daily_average"] = usage_data["daily_average"]
        return context

_global_tracker = None
def _get_tracker() -> GroqOdometerTracker:
    global _global_tracker
    if _global_tracker is None: _global_tracker = GroqOdometerTracker()
    return _global_tracker

def record_groq_reading(value: float, notes: str = "", month: Optional[str] = None, user_id: str = None) -> Dict:
    return _get_tracker().record_odometer_reading(value, notes, month, user_id)

def get_groq_reminder_status(user_id: str = None) -> Dict:
    return _get_tracker().check_reminder_needs(user_id)

def get_groq_context_for_narrator(user_id: str = None) -> Dict:
    return _get_tracker().generate_narrator_context(user_id)

if __name__ == "__main__":
    vbm = GroqOdometerTracker()
    print("=== Groq Odometer Status ===")
    print(json.dumps(vbm.check_reminder_needs(), indent=2))
