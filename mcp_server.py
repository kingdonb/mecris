"""
Mecris MCP Server - Personal LLM Accountability System
This version is refactored to use the MCP Python SDK for stdio communication with the Handler Pattern.
"""

import os
import logging
import asyncio
import sys
import random
import hashlib

# Started as `python mcp_server.py`, this module is `__main__`. Without this alias a
# later `import mcp_server` (the scheduler's jobs do it) loads a second copy with its
# own scheduler that never leads, and its own clients (found 2026-12-21).
sys.modules.setdefault("mcp_server", sys.modules[__name__])

# Logging configuration.
#
# Two sinks:
#   1. stderr  -> ERROR only. Keeps the stdio MCP channel quiet and avoids
#      flooding Pi's captured stderr, matching prior behavior.
#   2. rotating file (MECRIS_LOG_FILE, default logs/mecris_server.log) -> INFO+.
#      Persists breadcrumbs and tracebacks so incidents can be diagnosed after
#      the fact instead of scrolling off a launch terminal and being lost.
#      tests/conftest.py points MECRIS_LOG_FILE at a temp file so test runs
#      never write into the production log.
#
# force=True ensures this takes precedence over any config set by imports.
import re as _re
import logging.handlers as _logging_handlers

_LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
_LOG_FILE = os.getenv("MECRIS_LOG_FILE", "").strip() or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "logs", "mecris_server.log"
)
_LOG_DIR = os.path.dirname(os.path.abspath(_LOG_FILE))

# Secrets that travel in URLs (Beeminder sends auth_token, OpenWeather sends appid).
_SECRET_QUERY_RE = _re.compile(r"\b(auth_token|access_token|api_key|appid)=[^&\s'\"]*", _re.IGNORECASE)


def redact_secrets(text: str) -> str:
    """Replace secret query parameters, name included, with a fixed marker."""
    return _SECRET_QUERY_RE.sub(lambda m: f"[{m.group(1).lower()} redacted]", text)


def _install_redacting_record_factory() -> None:
    """Redact secrets when a log record is created, so every sink sees the redacted text."""
    current = logging.getLogRecordFactory()
    if getattr(current, "_mecris_redacting", False):
        return

    def factory(*args, **kwargs):
        record = current(*args, **kwargs)
        try:
            message = record.getMessage()
        except Exception:
            return record
        redacted = redact_secrets(message)
        if redacted != message:
            record.msg, record.args = redacted, ()
        return record

    factory._mecris_redacting = True
    logging.setLogRecordFactory(factory)


_install_redacting_record_factory()

_stderr_handler = logging.StreamHandler(sys.stderr)
_stderr_handler.setLevel(logging.ERROR)
_stderr_handler.setFormatter(logging.Formatter(_LOG_FORMAT))

_log_handlers = [_stderr_handler]
try:
    os.makedirs(_LOG_DIR, exist_ok=True)
    _file_handler = _logging_handlers.RotatingFileHandler(
        _LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    _file_handler.setLevel(logging.INFO)
    _file_handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    _log_handlers.append(_file_handler)
except Exception as _log_setup_err:  # never let logging setup crash startup
    print(f"[MECRIS] Could not open log file {_LOG_FILE}: {_log_setup_err}", file=sys.stderr)

# Root at INFO so INFO records reach the file handler; each handler filters its own level.
logging.basicConfig(level=logging.INFO, handlers=_log_handlers, force=True)

# Namespace levels: our own code INFO+, noisy third-party MCP internals WARNING+.
logging.getLogger("mecris").setLevel(logging.INFO)
logging.getLogger("mcp").setLevel(logging.WARNING)
# httpx logs every request URL at INFO, query string included.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
# urllib3 (requests) repeats the whole URL in a WARNING when an answer has a malformed header.
logging.getLogger("urllib3.connection").setLevel(logging.ERROR)

from datetime import datetime, timedelta, date, timezone
from typing import List, Dict, Any, Optional

from dotenv import load_dotenv

# Load environment variables first, using absolute path relative to this script
dotenv_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env')
load_dotenv(dotenv_path=dotenv_path)

from mcp.server.fastmcp import FastMCP
from fastapi import FastAPI, Depends, HTTPException, Request, Security
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials
from services import auth_service
from services.auth_service import get_current_user, is_standalone_mode, security as bearer_scheme

from obsidian_client import ObsidianMCPClient
from beeminder_client import BeeminderClient
from usage_tracker import UsageTracker, get_budget_status as get_budget_status_from_tracker, record_usage, update_remaining_budget, get_goals, complete_goal as complete_goal_from_tracker, add_goal as add_goal_from_tracker
from virtual_budget_manager import VirtualBudgetManager
from billing_reconciliation import BillingReconciliation
from groq_odometer_tracker import get_groq_context_for_narrator, get_groq_reminder_status, record_groq_reading as record_groq_reading_from_tracker
import claude_plan_usage
import claude_statusline
from twilio_sender import smart_send_message, send_sms, send_message
from scripts.anthropic_cost_tracker import AnthropicCostTracker
from scripts.clozemaster_scraper import sync_clozemaster_to_beeminder
from services.weather_service import WeatherService
from services.neon_sync_checker import NeonSyncChecker
from services.reminder_service import ReminderService
from services.language_sync_service import LanguageSyncService
from services.review_pump import ReviewPump, ARABIC_POINTS_PER_CARD
from services.beeminder_road import combine_pump_and_due

# Feature Flags - set these to 'true' in .env to enable
ENABLE_OBSIDIAN = os.getenv("MECRIS_ENABLE_OBSIDIAN", "false").lower() == "true"
from services.credentials_manager import credentials_manager
from ghost.presence import get_neon_store, StatusType
from services.rag_retriever import RAGRetriever
from services.rag_generator import generate_answer as _rag_generate
from tools.chrome_bookmarks import get_bookmarks_by_topic as _get_bookmarks_by_topic
from services.semantic_index import BookmarkIndex, search_bookmarks as _search_bookmarks

logger = logging.getLogger("mecris")

async def _record_presence(user_id: str) -> None:
    """Record ACTIVE_HUMAN presence for user_id. No-op when Neon is unavailable."""
    store = get_neon_store()
    if store is None:
        return
    try:
        await asyncio.to_thread(store.upsert, user_id, StatusType.ACTIVE_HUMAN, "mcp_server")
    except Exception as e:
        logger.warning(f"Presence record failed (non-fatal): {e}")


async def _get_presence_summary(user_id: str) -> Dict[str, Any]:
    """Return a summary of presence data for user_id, including heartbeat info."""
    store = get_neon_store()
    if store is None:
        return {"status": "unknown", "error": "Neon store unavailable"}
    try:
        record = await asyncio.to_thread(store.get, user_id)
        if not record:
            return {"status": "none"}
        
        now = datetime.now(timezone.utc)
        
        # Calculate human age if possible
        human_age = None
        if record.last_human_activity:
            human_age = (now - record.last_human_activity.replace(tzinfo=timezone.utc)).total_seconds()
            
        # Calculate ghost age if possible
        ghost_age = None
        if record.last_ghost_activity:
            ghost_age = (now - record.last_ghost_activity.replace(tzinfo=timezone.utc)).total_seconds()

        return {
            "status": record.status_type.value,
            "source": record.source,
            "last_active": record.last_active.isoformat() if record.last_active else None,
            "last_human_activity": record.last_human_activity.isoformat() if record.last_human_activity else None,
            "last_ghost_activity": record.last_ghost_activity.isoformat() if record.last_ghost_activity else None,
            "human_age_seconds": human_age,
            "ghost_age_seconds": ghost_age
        }
    except Exception as e:
        return {"status": "error", "error": str(e)}


# Initialize the MCP Server
mcp = FastMCP("mecris")

# Create FastAPI app for HTTP endpoints
app = FastAPI(title="Mecris API")

# The local web UI (Vite dev server). Also the only browser Origin that may
# use the standalone default-user fallback.
LOCAL_WEB_ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")

# Add CORS middleware for Web UI development
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(LOCAL_WEB_ORIGINS),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

DEFAULT_BRIDGE_HOST = "127.0.0.1"
BRIDGE_PORT = 8080


def bridge_host() -> str:
    """Interface the HTTP bridge binds to (MECRIS_BRIDGE_HOST, default loopback)."""
    return os.getenv("MECRIS_BRIDGE_HOST", "").strip() or DEFAULT_BRIDGE_HOST


LOOPBACK_HOST_NAMES = frozenset({"localhost", "127.0.0.1", "::1"})


def _is_loopback_client(request: Request) -> bool:
    """True only when the TCP peer is a loopback address.

    Uses the socket peer (request.client), so a LAN caller cannot claim to
    be local by spoofing Host. On its own this does not stop a browser on
    this machine; see _is_trusted_local_request.
    """
    import ipaddress
    host = request.client.host if request.client else None
    if not host:
        return False
    try:
        addr = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    return addr.is_loopback or bool(mapped and mapped.is_loopback)


def _host_header_name(request: Request) -> str:
    """Host header without port or brackets, lower-cased ('' if absent)."""
    raw = (request.headers.get("host") or "").strip().lower()
    if raw.startswith("["):
        return raw[1:].split("]", 1)[0]
    return raw.rsplit(":", 1)[0] if raw.count(":") == 1 else raw


def _is_trusted_local_request(request: Request) -> bool:
    """True for a local process or the local web UI, not for a web page.

    All of these must hold:
    - the TCP peer is loopback (a LAN host cannot qualify);
    - the Host header names loopback (defeats DNS rebinding, where the peer
      is loopback but Host is the attacker's domain);
    - Origin is absent or the local web UI, and Sec-Fetch-Site is not
      cross-site (defeats cross-site simple requests, i.e. CSRF).
    """
    if not _is_loopback_client(request):
        return False
    if _host_header_name(request) not in LOOPBACK_HOST_NAMES:
        return False
    origin = request.headers.get("origin")
    if origin is not None and origin not in LOCAL_WEB_ORIGINS:
        return False
    if (request.headers.get("sec-fetch-site") or "").lower() == "cross-site":
        return False
    return True


def _verify_signed_token(token: str) -> Optional[str]:
    """Return the sub of a JWKS-verified RS256 token from our issuer, else None.

    Standalone verify_token (services/auth_service.py) skips the signature
    check, so callers that are not trusted-local go through this instead.
    """
    import jwt
    try:
        signing_key = auth_service._get_jwks_client().get_signing_key_from_jwt(token)
        payload = jwt.decode(
            token, signing_key.key, algorithms=["RS256"], options={"verify_aud": False}
        )
    except Exception as e:
        # Exception type only: messages can echo token contents.
        print(f"AUTH FAILURE: bearer token failed verification ({type(e).__name__})", file=sys.stderr)
        return None
    if payload.get("iss") != os.getenv("OIDC_ISSUER", auth_service.POCKET_ID_URL):
        print("AUTH FAILURE: bearer token issuer mismatch", file=sys.stderr)
        return None
    return payload.get("sub") or None


async def get_authorized_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Security(bearer_scheme),
    user_id: Optional[str] = Depends(get_current_user),
):
    """FastAPI Dependency: Enforces authentication and resolves target user ID.

    Cloud mode: get_current_user has already verified the token signature.
    Standalone mode: a trusted local request (see _is_trusted_local_request)
    may use the default user or an unverified token, as before. Everyone else
    needs a token that passes the JWKS signature check.
    """
    mode = os.getenv("MECRIS_MODE", "standalone")

    if mode != "standalone":
        if user_id:
            return user_id
    elif _is_trusted_local_request(request):
        if user_id:
            return user_id
        resolved_id = credentials_manager.resolve_user_id()
        if resolved_id:
            return resolved_id
    elif credentials and credentials.credentials:
        verified_id = await asyncio.to_thread(_verify_signed_token, credentials.credentials)
        if verified_id:
            return verified_id

    # No verified user, an untrusted caller, or no local user: REJECT.
    print(f"AUTH FAILURE: No valid user_id found (mode={mode})", file=sys.stderr)
    raise HTTPException(status_code=401, detail="Authentication Required")

@app.get("/health")
async def health_check():
    # Check Neon connectivity
    neon_active = False
    leader_pid = None
    try:
        import psycopg2
        conn = psycopg2.connect(os.getenv("NEON_DB_URL"))
        neon_active = True
        try:
            # The leader named in the election row, not this process (#346).
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT process_id FROM scheduler_election "
                    "WHERE role = 'leader' AND user_id = %s AND process_id IS NOT NULL "
                    "ORDER BY heartbeat DESC NULLS LAST LIMIT 1",
                    (scheduler.user_id,),
                )
                row = cur.fetchone()
                if isinstance(row, (tuple, list)) and row:
                    leader_pid = row[0]
        finally:
            conn.close()
    except Exception:
        pass

    return {
        "status": "healthy",
        "home_server_active": True,
        "neon_connected": neon_active,
        "leader_pid": leader_pid,
        "this_pid": scheduler.process_id if scheduler else None,
        "last_seen": datetime.now(timezone.utc).isoformat()
    }

@app.post("/walks")
async def upload_walk(walk_data: Dict[str, Any], user_id: str = Depends(get_authorized_user)):
    try:
        import psycopg2
        neon_url = os.getenv("NEON_DB_URL")
        
        # Encrypt gps_route_points if present and encryption is active
        gps_points = str(walk_data.get("gps_route_points", "0"))
        if gps_points != "0":
            gps_points = usage_tracker.encryption.try_encrypt(gps_points)

        with psycopg2.connect(neon_url) as conn:
            with conn.cursor() as cur:
                # Mirror Rust logic: Insert as 'logging' status
                cur.execute("""
                    INSERT INTO walk_inferences 
                    (user_id, start_time, end_time, step_count, distance_meters, distance_source, confidence_score, gps_route_points, status)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'logging')
                    ON CONFLICT (user_id, start_time) DO UPDATE SET 
                        end_time = EXCLUDED.end_time, 
                        step_count = EXCLUDED.step_count,
                        distance_meters = EXCLUDED.distance_meters,
                        gps_route_points = EXCLUDED.gps_route_points,
                        status = 'logging'
                """, (
                    user_id,
                    walk_data.get("start_time"),
                    walk_data.get("end_time"),
                    walk_data.get("step_count"),
                    walk_data.get("distance_meters"),
                    walk_data.get("distance_source"),
                    walk_data.get("confidence_score", 0.9),
                    gps_points,
                    'logging'
                ))
        
        # Trigger immediate sync for this user
        asyncio.create_task(_global_walk_sync_job(user_id))
        
        return {"status": "success", "message": "Walk ingested and sync triggered"}
    except Exception as e:
        logger.error(f"Failed to ingest walk: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/languages")
async def get_languages(user_id: str = Depends(get_authorized_user)):
    # Use the unified velocity calculator to get enriched stats (absolute_target, target_flow_rate, goal_met)
    stats_dict = await get_language_velocity_stats(user_id)
    if "error" in stats_dict:
        raise HTTPException(status_code=503, detail=stats_dict["error"])
    
    lang_list = []
    for name, data in stats_dict.items():
        # Mirror Android/Spec: Hide inactive languages that don't have an active Beeminder goal
        # (exception for Arabic which is always prioritized)
        has_goal = bool(data.get("beeminder_slug")) or name.lower() == "arabic"
        
        # If lever is 'No Goal (Unplanned)' and it's not arabic, skip it to reduce noise
        if not has_goal and data.get("lever_name") == "No Goal (Unplanned)":
            continue

        lang_list.append({
            "name": name,
            "current": data.get("debt_remaining", 0),
            "tomorrow": data.get("tomorrow_liability", 0),
            "next_7_days": data.get("next_7_days", 0),
            "daily_rate": 0.0, # deprecated
            "safebuf": data.get("safebuf", 0),
            "derail_risk": "STABLE",
            "pump_multiplier": data.get("multiplier", 1.0),
            "has_goal": has_goal,
            "daily_completions": data.get("current_flow_rate", 0),
            "target_flow_rate": data.get("target_flow_rate", 0),
            "absolute_target": data.get("absolute_target", 0),
            "goal_met": data.get("goal_met", False)
        })

    return {"languages": lang_list}

@app.post("/languages/multiplier")
async def update_multiplier(request: Dict[str, Any], user_id: str = Depends(get_authorized_user)):
    name = request.get("name")
    multiplier = request.get("multiplier")
    
    if not name or multiplier is None:
        raise HTTPException(status_code=400, detail="Missing name or multiplier")
        
    await set_review_pump_lever(name, multiplier, user_id)
    return {"status": "success"}

@app.get("/aggregate-status")
async def get_aggregate_status_endpoint(user_id: str = Depends(get_authorized_user)):
    status = await get_daily_aggregate_status(user_id)
    return status

@app.post("/heartbeat")
async def post_heartbeat(data: Dict[str, Any], user_id: str = Depends(get_authorized_user)):
    role = data.get("role", "android_client")
    process_id = data.get("process_id", "unknown")
    
    # scheduler manages the election table
    await asyncio.to_thread(scheduler._update_heartbeat, role, process_id, user_id)
    
    # Ghost archivist also updates presence table for ACTIVE_GHOST tracking
    if role == "active_ghost":
        try:
            store = get_neon_store()
            if store:
                await asyncio.to_thread(
                    store.upsert, user_id, StatusType.ACTIVE_GHOST, source="archivist"
                )
        except Exception as e:
            logger.warning(f"Heartbeat: Could not update ACTIVE_GHOST presence: {e}")
    
    return {"status": "success", "mcp_server_active": True}

@app.post("/internal/cloud-sync")
async def trigger_cloud_sync_endpoint(user_id: str = Depends(get_authorized_user)):
    """
    Trigger cloud sync asynchronously.
    Returns 202 Accepted immediately with Retry-After header.
    The sync runs in the background; client should poll /languages or /aggregate-status for updated data.
    """
    logger.info(f"Android app triggered cloud sync for {user_id}")
    
    # Fire-and-forget: run the sync in background
    asyncio.create_task(_run_cloud_sync_background(user_id))
    
    # Return 202 Accepted with Retry-After: 30 seconds
    # Android app will see isSuccessful=true (2xx), then poll /languages
    from fastapi import Response
    return Response(
        content='{"status": "accepted", "message": "Cloud sync started in background. Poll /languages for updated data."}',
        media_type="application/json",
        status_code=202,
        headers={"Retry-After": "30"}
    )


async def _run_cloud_sync_background(user_id: str):
    """Background task for cloud sync - runs without blocking the HTTP response."""
    try:
        await language_sync_service.sync_all(user_id=user_id)
        logger.info(f"Background cloud sync complete for {user_id}")
    except Exception as e:
        logger.error(f"Background cloud sync failed for {user_id}: {e}")

@app.post("/intelligent-reminder/trigger")
async def trigger_reminder_endpoint(user_id: str = Depends(get_authorized_user)):
    return await trigger_reminder_check(user_id)

@app.get("/narrator/context")
async def narrator_context_endpoint(user_id: str = Depends(get_authorized_user)):
    return await get_narrator_context(user_id)

@app.get("/beeminder/status")
async def beeminder_status_endpoint(user_id: str = Depends(get_authorized_user)):
    return await get_beeminder_status(user_id)

@app.get("/budget")
async def get_budget_endpoint(user_id: str = Depends(get_authorized_user)):
    status = get_budget_status(user_id)
    return {"remaining_budget": status.get("remaining_budget", 0.0)}

@app.get("/profile")
async def get_profile(user_id: str = Depends(get_authorized_user)):
    try:
        import psycopg2
        neon_url = os.getenv("NEON_DB_URL")
        with psycopg2.connect(neon_url) as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT phone_number_encrypted, beeminder_user, location_lat, location_lon, vacation_mode_until, autonomous_sync_enabled, phone_verified 
                    FROM users WHERE pocket_id_sub = %s
                """, (user_id,))
                row = cur.fetchone()
                if not row:
                    return {
                        "phone_number": None, "beeminder_user": None, "latitude": None, "longitude": None, 
                        "vacation_mode_until": None, "autonomous_sync_enabled": True, "phone_verified": False
                    }
                
                # Decrypt phone number if present
                phone_number = row[0]
                if phone_number and usage_tracker.encryption.aesgcm:
                    try:
                        phone_number = usage_tracker.encryption.decrypt(phone_number)
                    except: pass

                return {
                    "phone_number": phone_number,
                    "beeminder_user": row[1],
                    "latitude": float(row[2]) if row[2] else None,
                    "longitude": float(row[3]) if row[3] else None,
                    "vacation_mode_until": row[4].isoformat() if row[4] else None,
                    "autonomous_sync_enabled": bool(row[5]),
                    "phone_verified": bool(row[6])
                }
    except Exception as e:
        logger.error(f"Profile fetch failed: {e}")
        return {"error": str(e)}

@app.post("/profile")
async def update_profile_endpoint(request: Dict[str, Any], user_id: str = Depends(get_authorized_user)):
    try:
        import psycopg2
        neon_url = os.getenv("NEON_DB_URL")
        
        # Extract fields
        phone = request.get("phone_number")
        beeminder_user = request.get("beeminder_user")
        lat = request.get("latitude")
        lon = request.get("longitude")
        vacation_until = request.get("vacation_mode_until")
        auto_sync = request.get("autonomous_sync_enabled")

        # Encrypt phone if present
        if phone and usage_tracker.encryption.aesgcm:
            phone = usage_tracker.encryption.encrypt(phone)

        with psycopg2.connect(neon_url) as conn:
            with conn.cursor() as cur:
                # Update users table
                updates = []
                params = []
                if phone is not None:
                    updates.append("phone_number_encrypted = %s")
                    params.append(phone)
                    # Reset verification if phone changed? 
                    # For now we'll just let the user verify again.
                if beeminder_user is not None:
                    updates.append("beeminder_user = %s")
                    params.append(beeminder_user)
                if lat is not None:
                    updates.append("location_lat = %s")
                    params.append(lat)
                if lon is not None:
                    updates.append("location_lon = %s")
                    params.append(lon)
                if vacation_until is not None:
                    updates.append("vacation_mode_until = %s")
                    params.append(vacation_until)
                if auto_sync is not None:
                    updates.append("autonomous_sync_enabled = %s")
                    params.append(auto_sync)
                
                if updates:
                    params.append(user_id)
                    cur.execute(f"UPDATE users SET {', '.join(updates)} WHERE pocket_id_sub = %s", tuple(params))
        
        return {"status": "success", "message": "Profile updated"}
    except Exception as e:
        logger.error(f"Profile update failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/internal/request-phone-verification")
async def request_phone_verification_endpoint(request: Dict[str, Any], user_id: str = Depends(get_authorized_user)):
    phone = request.get("phone_number")
    if not phone:
        raise HTTPException(status_code=400, detail="Missing phone_number")
    
    # Generate 6-digit code
    import random
    import hashlib
    code = f"{random.randint(100000, 999999)}"
    code_hash = hashlib.sha1(code.encode()).hexdigest()
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=15)
    
    try:
        import psycopg2
        neon_url = os.getenv("NEON_DB_URL")
        with psycopg2.connect(neon_url) as conn:
            with conn.cursor() as cur:
                # Upsert into phone_verifications
                cur.execute("""
                    INSERT INTO phone_verifications (user_id, code_hash, expires_at)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (user_id) DO UPDATE SET 
                        code_hash = EXCLUDED.code_hash, 
                        expires_at = EXCLUDED.expires_at, 
                        attempts = 0
                """, (user_id, code_hash, expires_at))
                
                # Also update user's phone number (encrypted)
                enc_phone = phone
                if usage_tracker.encryption.aesgcm:
                    enc_phone = usage_tracker.encryption.encrypt(phone)
                cur.execute("UPDATE users SET phone_number_encrypted = %s, phone_verified = false WHERE pocket_id_sub = %s", (enc_phone, user_id))
        
        # Send Verification Code via WhatsApp Template (reliable delivery)
        try:
            from twilio_sender import send_whatsapp_template
            template_sid = os.getenv("TWILIO_WHATSAPP_TEMPLATE_SID", "HX9403f1b85350b8c05780a1128b79f3c2")
            # Map to mecris_status_v2: {{1}} is currently {{2}}. {{3}} is {{4}}. Review {{5}}.
            variables = {
                "1": "Identity",
                "2": "PENDING",
                "3": "Code",
                "4": code,
                "5": "Account"
            }
            sent = send_whatsapp_template(template_sid, variables, to_number=phone)
            logger.info(f"Verification code WhatsApp template for {user_id}: sent={sent}")
        except Exception as e:
            from twilio_sender import twilio_error_summary
            logger.error(f"Failed to send verification WhatsApp for {user_id}: {twilio_error_summary(e)}")

        return {"status": "success", "message": "Verification code sent"}
    except Exception as e:
        logger.error(f"Phone verification request failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/internal/confirm-phone-verification")
async def confirm_phone_verification_endpoint(request: Dict[str, Any], user_id: str = Depends(get_authorized_user)):
    code = request.get("code")
    if not code:
        raise HTTPException(status_code=400, detail="Missing code")
    
    import hashlib
    provided_hash = hashlib.sha1(code.encode()).hexdigest()
    
    try:
        import psycopg2
        neon_url = os.getenv("NEON_DB_URL")
        with psycopg2.connect(neon_url) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT code_hash, expires_at, attempts FROM phone_verifications WHERE user_id = %s", (user_id,))
                row = cur.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="No pending verification found")
                
                stored_hash, expires_at, attempts = row
                if attempts >= 5:
                    raise HTTPException(status_code=401, detail="Too many attempts")
                
                if datetime.now(timezone.utc) > expires_at:
                    raise HTTPException(status_code=401, detail="Code expired")
                
                if provided_hash != stored_hash:
                    cur.execute("UPDATE phone_verifications SET attempts = attempts + 1 WHERE user_id = %s", (user_id,))
                    raise HTTPException(status_code=401, detail="Invalid code")
                
                # Success!
                cur.execute("UPDATE users SET phone_verified = true WHERE pocket_id_sub = %s", (user_id,))
                cur.execute("DELETE FROM phone_verifications WHERE user_id = %s", (user_id,))
        
        return {"status": "success", "message": "Phone number verified"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Phone verification confirmation failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/internal/log-message")
async def log_message_endpoint(request: Dict[str, Any], user_id: str = Depends(get_authorized_user)):
    # Dummy implementation for now to satisfy Android app
    return {"status": "success"}

@app.get("/budget/status")
async def budget_status_endpoint(user_id: str = Depends(get_authorized_user)):
    return get_budget_status(user_id)

# The MCP protocol is served over stdio only. The SSE app used to be mounted
# at /mcp, which exposed every tool to the network without credentials (#39).

from scheduler import MecrisScheduler, _global_walk_sync_job

# Initialize clients
obsidian_client = ObsidianMCPClient()
default_beeminder_client = BeeminderClient()
neon_checker = NeonSyncChecker()
language_sync_service = LanguageSyncService(default_beeminder_client)
# Trackers will use DEFAULT_USER_ID from env if not specified
usage_tracker = UsageTracker()
virtual_budget_manager = VirtualBudgetManager()
billing_reconciler = BillingReconciliation()
weather_service = WeatherService()
scheduler = MecrisScheduler() 
try:
    anthropic_cost_tracker = AnthropicCostTracker()
except Exception as e:
    logger.warning(f"Failed to initialize AnthropicCostTracker: {e}")
    anthropic_cost_tracker = None

# --- Cache Implementation ---
daily_activity_cache = {}
# Multi-tenant cache: {user_id: {"data": [...], "cache_expires": ...}}
beeminder_goals_cache: Dict[str, Dict[str, Any]] = {}

def get_user_beeminder_client(user_id: str = None) -> BeeminderClient:
    """Return a BeeminderClient for the specific user."""
    target_user_id = usage_tracker.resolve_user_id(user_id)
    return BeeminderClient(user_id=target_user_id)

async def get_cached_beeminder_goals(user_id: str = None) -> List[Dict[str, Any]]:
    """Get Beeminder goals with 30-minute cache per user."""
    target_user_id = usage_tracker.resolve_user_id(user_id)
    now = datetime.now()
    
    user_cache = beeminder_goals_cache.get(target_user_id, {})
    if ("data" in user_cache and "cache_expires" in user_cache and now < user_cache["cache_expires"]):
        return user_cache["data"]
    
    try:
        client = get_user_beeminder_client(target_user_id)
        goals_data = await client.get_all_goals()
        beeminder_goals_cache[target_user_id] = {
            "data": goals_data, 
            "last_check": now, 
            "cache_expires": now + timedelta(minutes=30)
        }
        return goals_data
    except Exception as e:
        logger.error(f"Failed to fetch Beeminder goals for user {target_user_id}: {e}")
        return user_cache.get("data", [])

async def get_cached_daily_activity(goal_slug: str = "bike", user_id: str = None) -> Dict[str, Any]:
    """Get daily activity status with 15-minute cache (refreshed for Cloud sync)."""
    target_user_id = usage_tracker.resolve_user_id(user_id)
    import zoneinfo
    eastern = zoneinfo.ZoneInfo("US/Eastern")
    local_now = datetime.now(eastern)
    today_str = local_now.strftime("%Y-%m-%d")
    
    cache_key = f"{target_user_id}:{goal_slug}:{today_str}"
    
    if cache_key in daily_activity_cache:
        cache_entry = daily_activity_cache[cache_key]
        if local_now < cache_entry["cache_expires"]:
            return {
                "goal_slug": goal_slug, 
                "has_activity_today": cache_entry["has_activity_today"], 
                "status": "completed" if cache_entry["has_activity_today"] else "needed", 
                "source": cache_entry.get("source", "cache"),
                "cached": True
            }

    try:
        # Phase 2: Check Neon Cloud DB first for 'bike' (walks)
        if goal_slug == "bike":
            has_walk = await asyncio.to_thread(neon_checker.has_walk_today, target_user_id)
            if has_walk:
                latest = await asyncio.to_thread(neon_checker.get_latest_walk, target_user_id)
                walk_info = f" (Steps: {latest['step_count']})" if latest else ""
                activity_status = {
                    "goal_slug": goal_slug,
                    "has_activity_today": True,
                    "status": "completed",
                    "check_time": local_now.isoformat(),
                    "message": f"✅ Walk detected in Cloud Sync (Neon){walk_info}",
                    "source": "neon_cloud"
                }
                daily_activity_cache[cache_key] = {
                    "last_check": local_now, 
                    "has_activity_today": True, 
                    "cache_expires": local_now + timedelta(minutes=15),
                    "source": "neon_cloud"
                }
                activity_status["cached"] = False
                return activity_status

        # Fallback to Beeminder (Legacy or non-walk goals)
        client = get_user_beeminder_client(target_user_id)
        activity_status = await client.get_daily_activity_status(goal_slug)
        daily_activity_cache[cache_key] = {
            "last_check": local_now, 
            "has_activity_today": activity_status["has_activity_today"], 
            "cache_expires": local_now + timedelta(minutes=15 if goal_slug == "bike" else 60),
            "source": "beeminder"
        }
        activity_status["cached"] = False
        activity_status["source"] = "beeminder"
        return activity_status
    except Exception as e:
        logger.error(f"Failed to fetch daily activity for {goal_slug}: {e}")
        if cache_key in daily_activity_cache:
            return {"goal_slug": goal_slug, "has_activity_today": daily_activity_cache[cache_key]["has_activity_today"], "status": "stale", "error": str(e)}
        return {"goal_slug": goal_slug, "has_activity_today": False, "status": "unknown", "error": str(e)}

# --- Tool Implementations ---


def _enrich_bookmarks_for_narrator(goals: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Build a BookmarkIndex once and search using active goal titles (sync, run via to_thread).

    Returns up to 5 deduplicated bookmark matches annotated with which goal_slug triggered them.
    Returns an empty list gracefully when no bookmarks file is present (e.g. CI).

    Plan: yebyen/mecris#281 / kingdonb/mecris#208
    """
    from tools.chrome_bookmarks import _default_bookmarks_path, flatten_bookmarks, load_bookmarks

    path = _default_bookmarks_path()
    raw = load_bookmarks(path)
    if not raw:
        return []

    all_bm = flatten_bookmarks(raw)
    index = BookmarkIndex()
    index.fit(all_bm)

    # Query most at-risk goals first
    sorted_goals = sorted(goals, key=lambda g: (
        0 if g.get("derail_risk") == "CRITICAL" else
        1 if g.get("derail_risk") in ("WARNING", "CAUTION") else 2
    ))

    seen_urls: set = set()
    results: List[Dict[str, Any]] = []
    for goal in sorted_goals[:5]:
        query = goal.get("title") or goal.get("slug", "")
        if not query:
            continue
        for match in index.search(query, top_k=2):
            url = match.get("url", "")
            if url and url not in seen_urls:
                seen_urls.add(url)
                results.append({**match, "goal_slug": goal.get("slug")})
                if len(results) >= 5:
                    return results
    return results


def _plan_display_name(plan: Optional[str]) -> str:
    plan = (plan or "").strip()
    return plan[:1].upper() + plan[1:] if plan else "subscription"


def _claude_subscription_phrase(budget_status: Dict[str, Any], claude_plan: Dict[str, Any]) -> str:
    """'Claude: Ultra until 2027-05-13, available (3% weekly, resets Mon 4:00 AM)' (#345)."""
    plan_name = _plan_display_name(budget_status.get("plan"))
    grant_end = budget_status.get("grant_end") or budget_status.get("period_end", "?")
    verb = "ended" if budget_status.get("budget_health") == "ENDED" else "until"
    phrase = f"Claude: {plan_name} {verb} {grant_end}"
    reading = (claude_plan or {}).get("summary_line") or ""
    if reading.startswith("Claude: "):
        reading = reading[len("Claude: "):]
    return f"{phrase}, {reading}" if reading else phrase


def _helix_budget_text(budget_status: Dict[str, Any]) -> tuple:
    """(summary phrase, recommendation or None) for the Helix grant budget (#393).
    Tracking, not rationing: the only recommendation is the pace to a target the
    owner set, with a note when the burn cap stands in its way."""
    if budget_status.get("used_budget") is None or budget_status.get("helix_balance") is None:
        return "Budget: Helix grant (wallet unavailable)", None
    phrase = (f"Budget: Helix ${budget_status['used_budget']:.2f} of ${budget_status['total_budget']:.0f} "
              f"used this period, {budget_status.get('days_remaining', '?')} days to the next grant "
              f"(balance ${budget_status['helix_balance']:.2f})")
    from scripts.helix_balance_scraper import _cap
    cap = _cap()
    over_cap = "above the ${:.2f}/day burn cap; raise HELIX_BURN_CAP to allow it".format(cap)
    target, pace = budget_status.get("target"), budget_status.get("target_pace_per_day")
    if target and pace is not None:
        rec = f"💸 Helix: about ${pace:.2f}/day reaches ${target['balance']:.0f} by {target['date']}"
        if pace > cap:
            rec += f" ({over_cap})"
        return phrase, rec
    # No balance target: the pace to the period's spend target, and how far the
    # grant (the least to spend) still is. Nothing once the target is reached.
    spend_pace = budget_status.get("spend_pace_per_day")
    if not spend_pace:
        return phrase, None
    floor, floor_left = budget_status.get("monthly_floor") or 0, budget_status.get("floor_remaining") or 0
    notes = [f"${floor_left:.2f} to go to the ${floor:.0f} minimum" if floor_left > 0
             else f"the ${floor:.0f} minimum is met"]
    if spend_pace > cap:
        notes.append(over_cap)
    rec = (f"💸 Helix: about ${spend_pace:.2f}/day reaches ${budget_status['total_budget']:.0f} "
           f"by {budget_status.get('period_end', '?')} ({'; '.join(notes)})")
    return phrase, rec


def _downgrade_not_due_goals(goals: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Relabel CRITICAL goals that cannot derail today (#346 fold-in).

    derail_risk comes from safebuf alone, so a goal whose road says nothing is
    due today, or a do-more goal on a flat road (paused), still reads CRITICAL.
    - DUE_LATER: the road and yaw are known and beeminder_due_today is 0.
    - PAUSED: rate 0 on a do-more goal (yaw 1) whose road could not be read.
    A CRITICAL goal with an unreadable road and a non-zero rate stays CRITICAL.
    """
    out = []
    for goal in goals or []:
        if isinstance(goal, dict) and goal.get("derail_risk") == "CRITICAL":
            road_known = goal.get("beeminder_road_today") is not None and goal.get("yaw") is not None
            if road_known and (goal.get("beeminder_due_today") or 0) == 0:
                goal = {**goal, "derail_risk": "DUE_LATER"}
            elif not road_known and goal.get("yaw") == 1 and float(goal.get("rate") or 0) == 0:
                goal = {**goal, "derail_risk": "PAUSED"}
        out.append(goal)
    return out


@mcp.tool(description="Get unified strategic context with goals, budget, and recommendations.")
async def get_narrator_context(user_id: str = None) -> Dict[str, Any]:
    """Get unified strategic context with goals, budget, and recommendations."""
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {
            "error": "Authentication Required",
            "instruction": "Please run `mecris login` in your terminal to authenticate."
        }
    await _record_presence(target_user_id)
    try:
        goals = usage_tracker.get_goals(target_user_id)
        active_goals = [g for g in goals if g.get("status") == "active"]
        
        todos = []
        if ENABLE_OBSIDIAN:
            try:
                todos = await obsidian_client.get_todos()
            except Exception as e:
                logger.warning(f"Failed to fetch Obsidian todos (server may be offline): {e}")
        
        try:
            beeminder_goals = await get_cached_beeminder_goals(target_user_id)
        except Exception as e:
            logger.error(f"Failed to fetch Beeminder goals: {e}")
            beeminder_goals = []
        beeminder_goals = _downgrade_not_due_goals(beeminder_goals)

        client = get_user_beeminder_client(target_user_id)
        
        emergencies = []
        try:
            emergencies = await client.get_emergencies(beeminder_goals)
        except Exception as e:
            logger.error(f"Failed to fetch Beeminder emergencies: {e}")

        goal_runway = []
        try:
            goal_runway = await client.get_runway_summary(limit=6, all_goals=beeminder_goals)
        except Exception as e:
            logger.error(f"Failed to fetch goal runway: {e}")

        budget_status = {}
        try:
            budget_status = await asyncio.to_thread(usage_tracker.get_budget_status, target_user_id)
        except Exception as e:
            logger.error(f"Failed to fetch budget status: {e}")

        daily_walk_status = {}
        try:
            daily_walk_status = await get_cached_daily_activity("bike", target_user_id)
        except Exception as e:
            logger.error(f"Failed to fetch daily activity: {e}")

        groq_context = {}
        try:
            groq_context = await asyncio.to_thread(get_groq_context_for_narrator, target_user_id)
        except Exception as e:
            logger.error(f"Failed to fetch Groq context: {e}")

        claude_plan = {}
        try:
            claude_plan = await asyncio.to_thread(_get_claude_plan_status_sync, target_user_id)
        except Exception as e:
            logger.error(f"Failed to fetch Claude plan status: {e}")
            claude_plan = {"state": "unknown", "summary_line": "Claude: unknown (status unavailable)", "error": str(e)}

        # Greek backlog boost: check if 7-day review forecast exceeds threshold
        lang_stats = await asyncio.to_thread(neon_checker.get_language_stats, target_user_id)
        greek_backlog_boost = language_sync_service._greek_backlog_active(lang_stats)
        greek_backlog_cards = int(lang_stats.get("greek", lang_stats.get("GREEK", {})).get("next_7_days") or 0)

        # Add latest cloud walk info if available (use to_thread to avoid blocking event loop)
        latest_cloud_walk = await asyncio.to_thread(neon_checker.get_latest_walk, target_user_id)
        if latest_cloud_walk:
            # Convert datetime to ISO string for JSON serialization
            if isinstance(latest_cloud_walk.get("start_time"), datetime):
                latest_cloud_walk["start_time"] = latest_cloud_walk["start_time"].isoformat()
        
        # Fetch user preferences for vacation_mode and time windows from Neon
        user_prefs = await asyncio.to_thread(neon_checker.get_notification_prefs, target_user_id)
        vacation_mode = user_prefs.get("vacation_mode", False)
        time_window_start = user_prefs.get("time_window_start", 13)
        time_window_end = user_prefs.get("time_window_end", 17)

        # Weather-aware logic
        weather = await asyncio.to_thread(weather_service.get_weather)
        is_appropriate, weather_msg = weather_service.is_walk_appropriate(weather)

        pending_todos = [t for t in todos if not t.get("completed", False)]
        critical_beeminder = [g for g in beeminder_goals if g.get("derail_risk") == "CRITICAL"]
        
        # Budget (kingdonb/mecris#345): an expired period is stale, not exhausted,
        # and a missing/failed budget read is unknown, not zero days left.
        # A subscription (Claude Ultra) merges with the plan reading into one
        # "Claude: ..." phrase; a retired budget says so and never nags.
        helix_recommendation = None
        source_type = budget_status.get("source_type") or "api_credit"
        subscription = source_type == "subscription" and not budget_status.get("error")
        retired = source_type == "retired" and not budget_status.get("error")
        helix_grant = source_type == "helix_grant" and not budget_status.get("error")
        budget_days = budget_status.get("days_remaining")
        budget_known = (isinstance(budget_days, (int, float)) and not budget_status.get("error")
                        and source_type == "api_credit")
        budget_expired = bool(budget_status.get("period_expired")) and source_type == "api_credit"
        if subscription:
            budget_phrase = _claude_subscription_phrase(budget_status, claude_plan)
        elif retired:
            budget_phrase = "Budget: retired (no dollar budget)"
        elif helix_grant:
            budget_phrase, helix_recommendation = _helix_budget_text(budget_status)
        elif budget_expired:
            budget_phrase = f"Budget: period ended {budget_status.get('period_end', '?')} (stale)"
        elif budget_known:
            budget_phrase = f"Budget: {budget_days:.1f} days left"
        else:
            budget_phrase = "Budget: unknown"
        summary = f"Active goals: {len(active_goals)}, Pending todos: {len(pending_todos)}, Beeminder goals: {len(beeminder_goals)}, {budget_phrase}"

        budget_pressure = budget_known and not budget_expired
        urgent_items = [f"DERAILING: {g['slug']}" for g in critical_beeminder]
        if budget_pressure and budget_days <= 1: urgent_items.append(f"BUDGET CRITICAL: {budget_days:.1f} days left")
        elif budget_pressure and budget_days <= 2: urgent_items.append(f"BUDGET WARNING: {budget_days:.1f} days left")

        recommendations = []
        if len(pending_todos) > 10: recommendations.append("Consider prioritizing todos - large backlog detected")
        if critical_beeminder: recommendations.append("Address critical Beeminder goals immediately")
        if budget_pressure and budget_days <= 2: recommendations.append("Urgent: Focus on highest-value work due to budget constraints")
        if helix_grant and helix_recommendation:
            recommendations.append(helix_recommendation)
        if budget_expired:
            recommendations.append(f"💳 Budget period ended {budget_status.get('days_since_period_end', '?')} days ago: update it with update_budget (or retire the dollar budget)")
        if subscription:
            plan_name = _plan_display_name(budget_status.get("plan"))
            grant_end = budget_status.get("grant_end") or budget_status.get("period_end", "?")
            if budget_status.get("budget_health") == "ENDING":
                recommendations.append(
                    f"🤖 Claude {plan_name} grant ends {grant_end} "
                    f"({budget_status.get('days_to_grant_end', '?')} days left): decide what replaces it")
            elif budget_status.get("budget_health") == "ENDED":
                urgent_items.append(
                    f"CLAUDE GRANT ENDED: {plan_name} ended {grant_end}; "
                    "record the current plan with update_budget")

        # Majesty Cake: surface aggregate daily goal status early for discoverability (kingdonb/mecris#170)
        try:
            daily_aggregate = await get_daily_aggregate_status(target_user_id)
            if not daily_aggregate.get("error"):
                if daily_aggregate.get("all_clear"):
                    recommendations.insert(0, f"🎂 Majesty Cake! All daily goals complete ({daily_aggregate.get('score', '?/?')})")
                else:
                    score = daily_aggregate.get("score", "?/?")
                    recommendations.append(f"🎯 Daily goals progress: {score} — keep going!")
        except Exception as e:
            logger.error(f"get_narrator_context: daily aggregate status failed: {e}")
            daily_aggregate = {"error": str(e)}

        # Greek Stack Vitality Coaching (kingdonb/mecris#129)
        if greek_backlog_boost:
            recommendations.append(f"🏺 Greek Overload: {greek_backlog_cards} cards pending. Focus on REVIEWS to clear the backlog.")
        elif greek_backlog_cards < 100 and not vacation_mode:
            recommendations.append("🏺 Greek Pipe Thinning: Future reviews are low. Consider PLAYING new cards to build future momentum.")

        # Enhanced walk logic: Only recommend if walk needed AND weather/sun is appropriate
        if daily_walk_status.get("status") == "needed":
            if vacation_mode:
                recommendations.append("🏃 Personal activity: Recommended (Vacation mode active)")
            elif is_appropriate:
                recommendations.append(f"🐾 Priority: {weather_msg} - Physical Activity Needed!")
                urgent_items.append("WALK NEEDED: Activity Log")
            else:
                recommendations.append(f"🐕 Walk status: Needed, but {weather_msg}")

        if anthropic_cost_tracker:
            recommendations.append("📊 Real-time budget tracking is active via Anthropic Admin API")

        # Claude plan availability (kingdonb/mecris#344); a subscription budget
        # already carries it in the merged "Claude: ..." phrase (#345).
        claude_state = claude_plan.get("state")
        if claude_plan.get("summary_line") and not subscription:
            summary += f", {claude_plan['summary_line']}"
        if claude_state == "exhausted":
            urgent_items.append(f"CLAUDE PLAN EXHAUSTED: {claude_plan.get('reason', '')}")
        elif claude_state == "constrained":
            recommendations.append(f"🤖 Claude plan constrained ({claude_plan.get('reason', '')}): save it for high-value work")
        elif claude_state == "unknown" and claude_plan.get("observed_at"):
            recommendations.append("🤖 Claude plan reading is stale: record a fresh one with record_claude_plan_usage")

        if groq_context.get("groq_tracking", {}).get("needs_action"):
            groq_urgent = groq_context["groq_tracking"].get("urgent_reminder")
            if groq_urgent:
                urgent_items.append(f"GROQ: {groq_urgent}")
                recommendations.append(groq_urgent)

        # Akamai cron refused with a bad key today: the cron and the deploy disagree
        # about the key. burned_key probes (verify script) do not count.
        akamai = next((m for m in (daily_aggregate.get("system_pulse") or {}).get("modalities", [])
                       if isinstance(m, dict) and m.get("role") == "AKAMAI FUNCTIONS"), None)
        if akamai and (akamai.get("bad_key_refusals_today") or 0) > 0:
            urgent_items.append(
                f"AKAMAI: {akamai['bad_key_refusals_today']} cron call(s) refused today (bad_key); "
                "the cron key and the deployed key differ"
            )

        presence_info = await _get_presence_summary(target_user_id)
        # The ghost is paused (#359); its heartbeat is noise unless re-enabled.
        if _ghost_enabled() and presence_info.get("ghost_age_seconds") is not None:
            ghost_age_min = presence_info["ghost_age_seconds"] / 60
            if ghost_age_min < 120:
                recommendations.insert(0, f"👻 Ghost Heartbeat: Bot was active {ghost_age_min:.0f}m ago.")
            else:
                recommendations.insert(0, f"👻 Ghost Heartbeat: Bot hasn't been seen for {ghost_age_min/60:.1f}h.")

        # Narrator bookmark enrichment (kingdonb/mecris#208 phase 2 / yebyen/mecris#281)
        related_bookmarks = []
        try:
            related_bookmarks = await asyncio.to_thread(_enrich_bookmarks_for_narrator, beeminder_goals)
        except Exception as e:
            logger.warning(f"get_narrator_context: bookmark enrichment failed: {e}")

        return {
            "summary": summary, "goals_status": {"total": len(active_goals)},
            "urgent_items": urgent_items, "beeminder_alerts": [e.get("message", "") for e in emergencies[:5]],
            "goal_runway": goal_runway, "budget_status": budget_status, "recommendations": recommendations,
            "daily_walk_status": daily_walk_status,
            "latest_cloud_walk": latest_cloud_walk,
            "daily_aggregate_status": daily_aggregate,
            "system_pulse": {
                "running": scheduler.running,
                "is_leader": scheduler.is_leader,
                "state": scheduler.role_state,
                "leader_process_id": scheduler.leader_process_id,
                "process_id": scheduler.process_id,
                "last_status": scheduler.last_status,
                "intent": scheduler.intent,
                "last_error": scheduler.last_error,
            },
            "vacation_mode": vacation_mode,
            "time_window_start": time_window_start,
            "time_window_end": time_window_end,
            "greek_backlog_boost": greek_backlog_boost,
            "greek_backlog_cards": greek_backlog_cards,
            "claude_plan": claude_plan,
            "budget_governor": _neon_budget_governor.get_narrator_summary(),
            "presence": presence_info,
            "presence_status": presence_info.get("status", "unknown"),
            "related_bookmarks": related_bookmarks,
            "last_updated": datetime.now().isoformat()
        }
    except Exception as e:
        logger.error(f"Failed to build narrator context: {e}")
        return {"error": f"Failed to build narrator context: {e}"}

@mcp.tool(description="Get Beeminder goal portfolio status with risk assessment.")
async def get_beeminder_status(user_id: str = None) -> Dict[str, Any]:
    """Get Beeminder goal portfolio status with risk assessment."""
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    try:
        client = get_user_beeminder_client(target_user_id)
        goals = await client.get_all_goals()
        emergencies = await client.get_emergencies()
        return {
            "goals": goals, "emergencies": emergencies,
            "safe_count": len([g for g in goals if g.get("derail_risk") == "SAFE"]),
            "warning_count": len([g for g in goals if g.get("derail_risk") in ["WARNING", "CAUTION"]]),
            "critical_count": len([g for g in goals if g.get("derail_risk") == "CRITICAL"])
        }
    except Exception as e:
        logger.error(f"Failed to fetch Beeminder status: {e}")
        return {"error": f"Failed to fetch Beeminder status: {e}"}

def resolve_target_user(user_id: Optional[str]) -> Optional[str]:
    """Resolve user ID and enforce authentication if required."""
    return credentials_manager.resolve_user_id(user_id)

@mcp.tool(description="Get current usage and budget status with days remaining.")
def get_budget_status(user_id: str = None) -> Dict[str, Any]:
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    return usage_tracker.get_budget_status(target_user_id)

@mcp.tool(description="Get recent usage sessions.")
def get_recent_usage(limit: int = 10, user_id: str = None) -> List[Dict[str, Any]]:
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return [{"error": "Authentication Required"}]
    return usage_tracker.get_recent_sessions(limit, target_user_id)

@mcp.tool(description="Record Claude usage session with token counts.")
def record_usage_session(input_tokens: int, output_tokens: int, model: str = "claude-3-5-haiku-20241022", session_type: str = "interactive", notes: str = "", user_id: str = None) -> Dict[str, Any]:
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    try:
        # Pre-flight budget gate check
        bucket = _model_to_bucket(model)
        gate = _neon_budget_governor.budget_gate(bucket, 0.01)  # minimal estimate for gate
        if gate and gate.get("budget_halted"):
            return gate  # Return blocking response
        
        cost = record_usage(input_tokens, output_tokens, model, session_type, notes, target_user_id)
        _record_governor_spend(model, cost)
        return {"recorded": True, "estimated_cost": cost, "updated_status": usage_tracker.get_budget_status(target_user_id)}
    except Exception as e:
        logger.error(f"Failed to record usage: {e}")
        return {"error": f"Failed to record usage: {e}"}

@mcp.tool(description="Record Claude Code CLI usage specifically.")
def record_claude_code_usage(input_tokens: int, output_tokens: int, model: str = "claude-3- Haiku", notes: str = "", user_id: str = None) -> Dict[str, Any]:
    """Specific tool for Claude Code CLI to report its own usage."""
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    try:
        # Pre-flight budget gate check
        bucket = _model_to_bucket(model)
        gate = _neon_budget_governor.budget_gate(bucket, 0.01)
        if gate and gate.get("budget_halted"):
            return gate
        
        cost = record_usage(input_tokens, output_tokens, model, "claude-code", notes, target_user_id)
        _record_governor_spend(model, cost)
        return {
            "recorded": True, 
            "estimated_cost": cost, 
            "message": f"Recorded ${cost:.4f} usage for Claude Code session.",
            "updated_status": usage_tracker.get_budget_status(target_user_id)
        }
    except Exception as e:
        logger.error(f"Failed to record Claude Code usage: {e}")
        return {"error": str(e)}

def _model_to_bucket(model: str) -> str:
    """Map a model name to a BudgetGovernor bucket."""
    m_lower = model.lower()
    if "gemini" in m_lower:
        return "gemini"
    elif "groq" in m_lower:
        return "groq"
    elif "openrouter" in m_lower:
        return "openrouter"
    elif os.getenv("ANTHROPIC_BASE_URL") and "helix" in os.getenv("ANTHROPIC_BASE_URL").lower():
        return "helix"
    return "anthropic_api"

def _record_governor_spend(model: str, cost: float, request_count: int = 0):
    """Internal helper to route spend to the correct BudgetGovernor bucket.
    For OpenRouter, cost is in dollars and request_count is the number of requests."""
    bucket = "anthropic_api" # Default
    m_lower = model.lower()
    if "gemini" in m_lower:
        bucket = "gemini"
    elif "groq" in m_lower:
        bucket = "groq"
    elif "openrouter" in m_lower:
        bucket = "openrouter"
    elif os.getenv("ANTHROPIC_BASE_URL") and "helix" in os.getenv("ANTHROPIC_BASE_URL").lower():
        bucket = "helix"
    
    try:
        if bucket == "openrouter" and request_count > 0:
            # For OpenRouter, record both dollars and request count
            _neon_budget_governor.record_spend(bucket, cost)
            # Also track request count as a separate spend entry with unit=requests
            _neon_budget_governor.record_spend("openrouter_requests", float(request_count))
        else:
            _neon_budget_governor.record_spend(bucket, cost)
    except Exception as e:
        logger.warning(f"BudgetGovernor: Failed to record spend for {bucket}: {e}")

@mcp.tool(description="Get real usage data from Anthropic Admin API (organization level).")
async def get_real_anthropic_usage(days: int = 1) -> Dict[str, Any]:
    """Fetch actual usage data from Anthropic organization report."""
    guard = _neon_budget_governor.budget_gate("anthropic_api")
    if guard and guard.get("budget_halted"):
        return guard
    if not anthropic_cost_tracker:
        return {"error": "Anthropic Admin API key not configured or tracker failed to initialize."}
    
    try:
        from datetime import datetime, timedelta, UTC
        end_time = datetime.now(UTC)
        start_time = end_time - timedelta(days=days)
        
        usage = anthropic_cost_tracker.get_usage(start_time, end_time)
        
        # Summarize usage
        total_input = 0
        total_output = 0
        for bucket in usage.get('data', []):
            for result in bucket.get('results', []):
                total_input += result.get('uncached_input_tokens', 0)
                total_input += result.get('cache_read_input_tokens', 0)
                if 'cache_creation' in result:
                    total_input += result['cache_creation'].get('ephemeral_1h_input_tokens', 0)
                total_output += result.get('output_tokens', 0)
        
        # Estimate cost based on Sonnet pricing
        est_cost = (total_input * 3.0 / 1_000_000) + (total_output * 15.0 / 1_000_000)
        
        return {
            "start_time": start_time.isoformat(),
            "end_time": end_time.isoformat(),
            "total_input_tokens": total_input,
            "total_output_tokens": total_output,
            "estimated_cost": round(est_cost, 4),
            "raw_data": usage
        }
    except Exception as e:
        logger.error(f"Failed to fetch real Anthropic usage: {e}")
        return {"error": str(e)}

@mcp.tool(description="Check for beemergencies and send SMS alerts if critical.")
async def send_beeminder_alert(user_id: str = None) -> Dict[str, Any]:
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    try:
        client = get_user_beeminder_client(target_user_id)
        emergencies = await client.get_emergencies()
        critical_emergencies = [e for e in emergencies if e.get("urgency") == "IMMEDIATE"]
        if critical_emergencies and usage_tracker.should_send_alert("beeminder", "critical", cooldown_minutes=90):
            alert_message = f"🚨 BEEMERGENCY: {len(critical_emergencies)} goals need immediate attention!"
            send_sms(alert_message)
            usage_tracker.log_alert("beeminder", "critical", alert_message, f"count: {len(critical_emergencies)}")
            return {"alert_sent": True, "count": len(critical_emergencies)}
        return {"alert_sent": False, "reason": "No critical emergencies or on cooldown"}
    except Exception as e:
        logger.error(f"Failed to send beeminder alert: {e}")
        return {"error": f"Failed to send beeminder alert: {e}"}

@mcp.tool(description="Check if daily activity was logged for a specific goal.")
async def get_daily_activity(goal_slug: str = "bike", user_id: str = None) -> Dict[str, Any]:
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    return await get_cached_daily_activity(goal_slug, target_user_id)

@mcp.tool(description="Get current weather and a recommendation for outdoor activity.")
def get_weather_report() -> Dict[str, Any]:
    """Get current weather and a walk suitability check."""
    weather = weather_service.get_weather()
    is_appropriate, message = weather_service.is_walk_appropriate(weather)
    return {
        "weather": weather,
        "is_appropriate": is_appropriate,
        "recommendation": message
    }

@mcp.tool(description="Get the full, raw weather status data from the OneCall API.")
def get_weather_full_report() -> Dict[str, Any]:
    """Get the complete, cached weather status including all OneCall data fields."""
    return weather_service.get_weather()

@mcp.tool(description="Force an immediate scrape of Clozemaster and push to Beeminder.")
async def trigger_language_sync() -> Dict[str, Any]:
    """Manually trigger the Clozemaster to Beeminder sync process.

    Deterministic (scrape + Beeminder push, no LLM), so not gated on the
    anthropic_api bucket (#351).
    """
    result = await language_sync_service.sync_all(dry_run=False)
    if not result.get("success", False):
        return {"error": result.get("error", "Sync failed")}
    return result


@mcp.tool(description="Force an immediate Helix wallet read + change-gated straight-copy push to the helix-ml Beeminder goal (task 588).")
async def sync_helix_balance(force: bool = False, dry_run: bool = False, user_id: str = None) -> Dict[str, Any]:
    """Hand-drive the Helix balance odometer (M3/M4 gate, Android-hook parity).

    Deliberately NO budget_gate guard: the odometer is read+chart of a
    provider-side truth; gating it on the self-reported (era-stale, G3) bucket
    limits would blind the very instrument that audits them. R8: reads come
    from the wallet + Neon log only; the goal is a sink.
    """
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    from scripts.helix_balance_scraper import sync_helix_balance_to_beeminder
    return await sync_helix_balance_to_beeminder(target_user_id, force=force, dry_run=dry_run)


@mcp.tool(description="Read the three Helix budget scalars (live_balance / burned_today / burn_allowance) without pushing anything.")
async def get_helix_balance_status(user_id: str = None) -> Dict[str, Any]:
    """Scalar view of the Helix tank (R7 trio + provenance), Neon history + wallet only."""
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    from scripts.helix_balance_scraper import get_helix_scalars
    return await get_helix_scalars(target_user_id)

@mcp.tool(description="Add a new goal to the local database.")
def add_goal(title: str, description: str = "", priority: str = "medium", due_date: Optional[str] = None, user_id: str = None) -> Dict[str, Any]:
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    return usage_tracker.add_goal(title, description, priority, due_date, target_user_id)

@mcp.tool(description="Mark a goal as completed.")
def complete_goal(goal_id: int, user_id: str = None) -> Dict[str, Any]:
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    return usage_tracker.complete_goal(goal_id, target_user_id)

@mcp.tool(description=(
    "Manually update budget information. Every field is optional. source_type is "
    "'api_credit' (a dollar budget), 'subscription' (a plan grant such as Claude Ultra, "
    "whose window is period_start..period_end), 'retired', or 'helix_grant' (the Helix "
    "monthly spend, tracked against the owner's spend target; the period, total and remaining come "
    "from the wallet and roll over by themselves). plan names the plan "
    "(e.g. 'ultra'); monthly_price_usd is optional. Dates are YYYY-MM-DD."
))
def update_budget(remaining_budget: Optional[float] = None, total_budget: Optional[float] = None,
                  period_end: Optional[str] = None, period_start: Optional[str] = None,
                  source_type: Optional[str] = None, plan: Optional[str] = None,
                  monthly_price_usd: Optional[float] = None, user_id: str = None) -> Dict[str, Any]:
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    extras = {name: value for name, value in (
        ("source_type", source_type), ("plan", plan),
        ("period_start", period_start), ("monthly_price_usd", monthly_price_usd),
    ) if value is not None}
    try:
        return usage_tracker.update_budget(remaining_budget, total_budget, period_end, target_user_id, **extras)
    except Exception as e:
        if "source_type" in str(e) or "monthly_price_usd" in str(e) or 'column "plan"' in str(e):
            return {"error": "budget_tracking lacks the subscription columns: run "
                             "scripts/migrate_v9_subscription_budget.py first"}
        logger.error(f"update_budget failed: {type(e).__name__}")
        return {"error": f"update_budget failed: {type(e).__name__}"}

@mcp.tool(description="Record manual Groq odometer reading with cumulative cost.")
async def record_groq_reading(value: float, notes: str = "", month: Optional[str] = None, user_id: str = None) -> Dict[str, Any]:
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    
    # Record locally in Neon first
    result = record_groq_reading_from_tracker(value, notes, month, target_user_id)
    
    if result.get("recorded"):
        # Sync to Beeminder groqspend goal
        try:
            # 1. Check goal start date restriction
            GROQSPEND_START_DATE = "2026-04-13"
            
            # Use the timestamp from the result
            from services.timezone_service import daystamp, to_eastern
            
            if "timestamp" in result:
                # result["timestamp"] is ISO format from groq_odometer_tracker
                # groq_odometer_tracker uses datetime.now() (naive local/Eastern) or historical_date (naive)
                # Treat naive as Eastern (tracker's local timezone)
                ts_str = result["timestamp"]
                record_dt = to_eastern(datetime.fromisoformat(ts_str))
            else:
                record_dt = datetime.now(timezone.utc)
            
            daystamp_str = daystamp(record_dt)
            
            if daystamp_str < GROQSPEND_START_DATE.replace("-", ""):
                logger.info(f"Skipping Beeminder sync for {daystamp_str}: before goal start date {GROQSPEND_START_DATE}")
                return result

            # 2. Initialize Beeminder client
            bm_client = get_user_beeminder_client(target_user_id)
            goal_slug = "groqspend"
            
            # 3. Handle @TARE reset if detected
            if result.get("reset_detected"):
                tare_comment = f"@TARE reset for {result.get('month', 'new month')} Transition"
                await bm_client.add_datapoint(goal_slug, 0.0, comment=tare_comment, daystamp=daystamp_str)
                logger.info(f"Sent @TARE datapoint to Beeminder for {goal_slug}")

            # 4. Push the actual reading
            reading_comment = notes if notes else f"Manual update: {result.get('month', 'current month')} spend"
            await bm_client.add_datapoint(goal_slug, value, comment=reading_comment, daystamp=daystamp_str)
            logger.info(f"Sent reading {value} to Beeminder goal {goal_slug}")
            
            result["beeminder_sync"] = "success"
        except Exception as e:
            import traceback
            tb = traceback.format_exc()
            logger.error(f"Failed to sync Groq reading to Beeminder:\n{tb}")
            result["beeminder_sync"] = f"failed: {str(e)}\nTraceback: {tb}"
            
    return result

@mcp.tool(description="Get Groq odometer status and usage reminders.")
def get_groq_status(user_id: str = None) -> Dict[str, Any]:
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    from groq_odometer_tracker import get_groq_reminder_status
    return get_groq_reminder_status(target_user_id)

@mcp.tool(description="Get Groq odometer context for narrator integration.")
def get_groq_context(user_id: str = None) -> Dict[str, Any]:
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    return get_groq_context_for_narrator(target_user_id)

_claude_plan_store = claude_plan_usage.ClaudePlanUsageStore()


def _is_local_user(target_user_id: Optional[str]) -> bool:
    """Is this the user whose machine the server runs on? ~/.claude belongs to them only."""
    return bool(target_user_id) and target_user_id == resolve_target_user(None)


def _get_claude_plan_status_sync(target_user_id: str) -> Dict[str, Any]:
    """Status from the newest reading: the stored one, or the Claude Code status
    line snapshot on this machine when that is more recent (kingdonb/mecris#344)."""
    owner = usage_tracker.resolve_user_id(target_user_id)
    reading = _claude_plan_store.latest(owner)
    if _is_local_user(target_user_id):
        reading = claude_statusline.freshest(
            claude_statusline.load_reading(claude_statusline.snapshot_path()), reading)
    return claude_plan_usage.summarize(reading)


async def _store_claude_reading(target_user_id: str, reading: Dict[str, Any]) -> Dict[str, Any]:
    """Store a reading, then push it to the Beeminder graph if one is configured."""
    resolved_user_id = usage_tracker.resolve_user_id(target_user_id)
    try:
        result = await asyncio.to_thread(_claude_plan_store.record, resolved_user_id, reading)
    except Exception as e:
        logger.error(f"Storing Claude plan reading failed: {e}")
        return {"recorded": False, "error": str(e)}
    beeminder = {"pushed": False, "reason": "reading not stored"}
    if result.get("recorded"):
        # The Beeminder graph (kingdonb/mecris#371). The reading is already stored;
        # nothing here may turn that into a failure.
        try:
            goal = os.getenv("CLAUDE_BEEMINDER_GOAL", "").strip() or None
            history = await asyncio.to_thread(_claude_plan_store.history, resolved_user_id) if goal else []
            beeminder = await claude_plan_usage.sync_reading_to_beeminder(
                get_user_beeminder_client(target_user_id) if goal else None, goal, history, result.get("id"))
        except Exception as e:
            logger.error(f"Claude plan Beeminder push failed: {type(e).__name__}")
            beeminder = {"pushed": False, "error": type(e).__name__}
    return {**result, "beeminder": beeminder}


# The status line writes ~/.claude/usage.json on every Claude Code response.
# Readers get it straight from the file; this copies it into Neon (for Spin,
# Android and the Beeminder graph) when it has changed enough to be worth a row.
# It runs once per leader tick, just after the lease renewal (2026-12-20): every
# 300 s, as before, Neon's 5-minute suspend never came.


async def _ingest_local_claude_reading() -> Dict[str, Any]:
    """Store the status line snapshot if claude_statusline.should_record says so. Never raises.

    Every process that starts the scheduler runs the loop (Claude Desktop starts
    several); only the scheduler leader stores, checked on each tick so a
    handover is honoured.
    """
    if not scheduler.is_leader:
        return {"recorded": False, "reason": "not the scheduler leader"}
    try:
        target_user_id = resolve_target_user(None)
        if not target_user_id:
            return {"recorded": False, "reason": "no local user"}
        reading = claude_statusline.load_reading(claude_statusline.snapshot_path())
        if reading is None:
            return {"recorded": False, "reason": "no status line snapshot"}
        owner = usage_tracker.resolve_user_id(target_user_id)
        stored = await asyncio.to_thread(_claude_plan_store.latest, owner)
        if not claude_statusline.should_record(reading, stored):
            return {"recorded": False, "reason": "nothing new"}
        return await _store_claude_reading(target_user_id, reading)
    except Exception as e:
        logger.error(f"Claude status line ingest failed: {type(e).__name__}")
        return {"recorded": False, "error": type(e).__name__}


def _claude_ingest_outcome(result: Dict[str, Any]) -> str:
    if result.get("recorded"):
        return "stored a reading"
    if result.get("error"):
        return "failed"  # the error itself is logged where it happens
    return str(result.get("reason", "not stored"))


async def _claude_snapshot_ingest_loop() -> None:
    # Log each change of outcome, so a process that never stores (a standby, or
    # a leader with no snapshot file) shows up in the log without a line per tick.
    last = None
    while True:
        outcome = _claude_ingest_outcome(await _ingest_local_claude_reading())
        if outcome != last:
            logger.info(f"Claude snapshot ingest: {outcome}")
            last = outcome
        await asyncio.sleep(scheduler.seconds_until_next_tick(datetime.now(timezone.utc)))


def start_claude_snapshot_ingest() -> "asyncio.Task":
    """Start the periodic ingest on the running event loop."""
    return asyncio.create_task(_claude_snapshot_ingest_loop())


@mcp.tool(description=(
    "Record a Claude subscription plan usage reading (kingdonb/mecris#344). Percentages are 0-100; "
    "resets_at values are ISO-8601 with offset (naive = UTC). Omit session_* once the account is verified. "
    "This reads plan limits only; it never touches usage credits. "
    "If CLAUDE_BEEMINDER_GOAL is set, the weekly percentage is also pushed to that Beeminder odometer goal, "
    "with a 0 @TARE datapoint at each weekly reset."
))
async def record_claude_plan_usage(
    weekly_all_pct: float,
    weekly_all_resets_at: str,
    weekly_fable_pct: Optional[float] = None,
    weekly_fable_resets_at: Optional[str] = None,
    session_pct: Optional[float] = None,
    session_resets_at: Optional[str] = None,
    verified: Optional[bool] = None,
    plan: str = "ultra",
    source: str = "manual",
    observed_at: Optional[str] = None,
    notes: str = "",
    user_id: str = None,
) -> Dict[str, Any]:
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    try:
        windows = claude_plan_usage.build_windows(
            weekly_all_pct, weekly_all_resets_at, weekly_fable_pct, weekly_fable_resets_at,
            session_pct, session_resets_at,
        )
        reading = claude_plan_usage.make_reading(windows, plan, verified, source, observed_at, notes)
    except ValueError as e:
        return {"recorded": False, "error": str(e)}
    result = await _store_claude_reading(target_user_id, reading)
    if "error" in result:
        return result
    return {**result, "status": claude_plan_usage.summarize(reading)}


@mcp.tool(description="Is Claude plan usage available right now? Returns available/constrained/exhausted/unknown from the latest reading (stale readings are unknown).")
def get_claude_plan_status(user_id: str = None) -> Dict[str, Any]:
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    try:
        return _get_claude_plan_status_sync(target_user_id)
    except Exception as e:
        logger.error(f"get_claude_plan_status failed: {e}")
        return {"state": "unknown", "error": str(e)}

@mcp.tool(description="Get unified cost status combining Claude budget and Groq usage data.")
async def get_unified_cost_status(user_id: str = None) -> Dict[str, Any]:
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    try:
        from groq_odometer_tracker import _get_tracker
        budget_data = await asyncio.to_thread(usage_tracker.get_budget_status, target_user_id)
        groq_tracker = _get_tracker()
        groq_status = await asyncio.to_thread(groq_tracker.check_reminder_needs, target_user_id)
        groq_usage = await asyncio.to_thread(groq_tracker.get_usage_for_virtual_budget, target_user_id)
        claude = dict(budget_data)
        if claude.get("source_type") == "subscription":
            # A plan grant has no dollars to track; pair it with the latest plan reading (#345).
            try:
                plan_status = await asyncio.to_thread(_get_claude_plan_status_sync, target_user_id)
            except Exception as e:
                logger.error(f"get_unified_cost_status: Claude plan status failed: {type(e).__name__}")
                plan_status = {"state": "unknown"}
            claude["plan_status"] = plan_status
            claude["summary"] = _claude_subscription_phrase(claude, plan_status)
        elif claude.get("source_type") == "retired":
            claude["summary"] = "Budget: retired (no dollar budget)"
        elif claude.get("source_type") == "helix_grant":
            claude["summary"] = _helix_budget_text(claude)[0]
        return {"claude": claude, "groq": {**groq_status, **groq_usage}}
    except Exception as e:
        logger.error(f"Failed to get unified cost status: {e}")
        return {"error": f"Failed to get unified cost status: {e}"}

@mcp.tool(description="Check for needed reminders and send them intelligently.")
async def trigger_reminder_check(user_id: str = None, apply_fuzz: bool = False) -> Dict[str, Any]:
    """Manually trigger the reminder logic. If apply_fuzz is True, delays the actual check/send by a random interval."""
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required. Run `mecris login`."}
    try:
        check_result = await check_reminder_needed(target_user_id)
        if not check_result.get("should_send"):
            return {"triggered": False, "reason": check_result.get("reason")}

        # If we want to fuzz the delivery time and this is the initial background check
        if apply_fuzz:
            import random
            from datetime import datetime, timedelta, timezone
            from apscheduler.triggers.date import DateTrigger
            
            # Fuzz between 3 and 25 minutes to break up exact 2-hour formulas
            fuzz_minutes = random.randint(3, 25)
            run_time = datetime.now(timezone.utc) + timedelta(minutes=fuzz_minutes)
            job_id = f"fuzzed_reminder_{int(run_time.timestamp())}"
            
            # Enqueue a one-off job to actually send the reminder after the fuzz delay
            scheduler.scheduler.add_job(
                trigger_reminder_check,
                trigger=DateTrigger(run_date=run_time),
                args=[target_user_id, False],
                id=job_id
            )
            logger.info(f"Fuzzed reminder scheduled for {fuzz_minutes} minutes from now (Job: {job_id})")
            return {"triggered": False, "reason": f"Fuzzed for {fuzz_minutes} minutes"}

        send_result = await send_reminder_message(check_result, target_user_id)
        return {"triggered": True, "check": check_result, "send": send_result}
    except Exception as e:
        logger.error(f"Reminder trigger failed: {e}")
        return {"error": f"Reminder trigger failed: {e}"}

# Link real function to scheduler
scheduler.trigger_reminder_func = trigger_reminder_check


@mcp.tool(description="Sidekiq-like: Enqueue a message to be sent after a delay (in minutes).")
def enqueue_message(message: str, delay_minutes: int, to_number: Optional[str] = None) -> Dict[str, Any]:
    """Sidekiq-like: Enqueue a message to be sent after a delay."""
    return scheduler.enqueue_delayed_message(message, delay_minutes, to_number)

@mcp.tool(description="View the current background job queue and leader status.")
def get_scheduler_queue() -> Dict[str, Any]:
    """View the shared job queue and coordination status."""
    return {
        "process_id": scheduler.process_id,
        "is_leader": scheduler.is_leader,
        "queue": scheduler.get_queue()
    }

from services.health_checker import (
    HealthChecker as _HealthChecker,
    classify_role as _classify_pulse_role,
    ghost_enabled as _ghost_enabled,
    pick_newest_rows as _pick_newest_pulse_rows,
    whole_minutes as _whole_minutes,
)
_health_checker = _HealthChecker()

@mcp.tool(description="Get unified health status for all registered system processes (Python MCP, Android client, Spin cloud) from the scheduler_election table.")
async def get_system_health(user_id: str = None) -> Dict[str, Any]:
    """Read the scheduler_election table and return active/stale status for every registered process."""
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    result = await asyncio.to_thread(_health_checker.get_system_health, target_user_id)
    if "error" not in result:
        # leader_process_id comes from the leader row (HealthChecker), not from
        # whichever process answered this call (#346).
        result["this_process_id"] = scheduler.process_id
        result["is_leader"] = scheduler.is_leader
    return result

from services.coaching_service import CoachingService

@mcp.tool(description="Get a personalized coaching insight based on momentum and current needs.")
async def get_coaching_insight(user_id: str = None) -> Dict[str, Any]:
    """Analyze current state and provide a momentum-aware coaching pivot."""
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    # Deterministic (services/coaching_service.py makes no LLM call) and on the
    # nag path, so not gated on the anthropic_api bucket (#351).
    try:
        # Dependency Injection for the Service
        async def _get_obsidian_context():
            today = datetime.now().strftime("%Y-%m-%d")
            return await obsidian_client.get_daily_note(today)

        service = CoachingService(
            context_provider=lambda: get_narrator_context(target_user_id),
            goal_provider=get_cached_beeminder_goals,
            obsidian_provider=_get_obsidian_context
        )
        
        insight = await service.generate_insight()
        return insight.to_dict()
            
    except Exception as e:
        logger.error(f"Failed to generate coaching insight: {e}")
        return {"error": str(e)}

@mcp.tool(description="Set the Review Pump intensity multiplier (1.0, 2.0, 4.0, 10.0).")
async def set_review_pump_lever(language: str, multiplier: float, user_id: str = None) -> Dict[str, Any]:
    """Adjust how fast the backlog should be cleared. 1.0=Maintenance, 4.0=Aggressive, 10.0=Blitz."""
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    valid_multipliers = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 10.0]
    if multiplier not in valid_multipliers:
        return {"error": f"Invalid multiplier. Must be one of {valid_multipliers}"}

    success = await asyncio.to_thread(neon_checker.update_pump_multiplier, language, multiplier, target_user_id)
    if success:
        return {"success": True, "message": f"Review Pump for {language} set to {multiplier}x"}
    else:
        return {"error": "Failed to update multiplier in Neon DB"}

@mcp.tool(description="Calculate the language review velocity (Review Pump) required to hit 0 reviews.")
async def get_language_velocity_stats(user_id: str = None) -> Dict[str, Any]:
    """Calculate the velocity required to hit 0 reviews based on current debt, forecasted liabilities, and chosen lever."""
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    try:
        # 1. Get stats from Neon (cached from last scraper run)
        db_stats = await asyncio.to_thread(neon_checker.get_language_stats, target_user_id)
        
        # 2. Trigger async sync if empty OR stale (> 1 hour)
        is_stale = False
        if db_stats:
            # Check most recent update time
            latest_update = max([s.get("last_updated") for s in db_stats.values() if s.get("last_updated")] or [datetime.min.replace(tzinfo=timezone.utc)])
            if (datetime.now(timezone.utc) - latest_update).total_seconds() > 3600:
                is_stale = True

        if not db_stats or is_stale:
            logger.info(f"Language stats {'missing' if not db_stats else 'stale'}. Triggering background sync for {target_user_id}.")
            # Run the scraper in the background - DO NOT AWAIT
            asyncio.create_task(language_sync_service.sync_all(user_id=target_user_id))

        if not db_stats:
            return {"error": "Language data is being synchronized. Please retry in a moment."}

        # 3. Process cached results immediately
        results = {}
        for lang, stats in db_stats.items():
            current_debt = stats.get("current", 0)
            tomorrow_liability = stats.get("tomorrow", 0)
            multiplier = stats.get("multiplier", 1.0)
            
            # Unit Handling:
            # - Greek (ellinika) is tracked in points (goal value ~26k).
            # - Arabic (reviewstack) is tracked in cards (goal value ~2k).
            # - daily_completions from Neon: 
            #   - Python sync now stores actual card count (cards_today) for Arabic if found.
            #   - Fallback is raw points (numPointsToday).
            #   - We divide by 16 only if the value looks like points (e.g. > 500) to normalize.
            
            unit = "points"
            daily_done = stats.get("daily_completions", 0)
            min_target = 0
            
            if lang.lower() == "arabic":
                unit = "cards"
                # If daily_done is very high, it's likely raw points and needs normalization.
                # Actual card counts for a single day are typically < 500.
                if daily_done > 500:
                    daily_done = int(daily_done / ARABIC_POINTS_PER_CARD)
            elif lang.lower() == "greek":
                # Moussaka Hour baseline goal: 100 points
                min_target = 100

            pump_status = None
            if not pump_status:
                pump = ReviewPump(multiplier=multiplier)
                pump_status = pump.get_status(current_debt, tomorrow_liability, daily_done, unit=unit, min_target=min_target)
            
            # Surface additional fields from DB for the endpoint
            pump_status["safebuf"] = stats.get("safebuf", 0)
            pump_status["beeminder_slug"] = stats.get("beeminder_slug")
            pump_status["tomorrow_liability"] = tomorrow_liability
            pump_status["next_7_days"] = stats.get("next_7_days", 0)

            # Task 000617 constructive interference (services/beeminder_road.py):
            # Beeminder's due-today (from the goal's road, stored by the language sync)
            # dominates when larger than the pump's remaining quota; the pump goal is
            # not met while a Beeminder derailing obligation stands.
            beeminder_due = stats.get("beeminder_due_today", 0) or 0
            effective_remaining, effective_met = combine_pump_and_due(
                pump_status.get("target_flow_rate", 0),
                pump_status.get("goal_met", False),
                beeminder_due,
            )
            pump_status["target_flow_rate"] = effective_remaining
            pump_status["goal_met"] = effective_met
            absolute_target = max(0, daily_done + effective_remaining)
            pump_status["absolute_target"] = absolute_target
            pump_status["beeminder_due_today"] = beeminder_due
            if absolute_target > 0:
                pump_status["flow_fill_ratio"] = min(1.0, daily_done / absolute_target)
            elif effective_met:
                pump_status["flow_fill_ratio"] = 1.0
            else:
                pump_status["flow_fill_ratio"] = 0.0
            pump_status["is_play_mode"] = (current_debt > effective_remaining * 7) if effective_remaining > 0 else False
            
            # Unit/Goal Classification:
            # - Arabic: Has a "Reviewstack" goal (explicitly tracked/synced)
            # - Greek: Has a "Canonical" points goal (autodata, no sync needed)
            # - Others (Lithuanian, etc.): Truly unplanned debt
            
            if lang.lower() == "greek":
                pump_status["priority_boost"] = True
                pump_status["lever_name"] = f"Canonical ({pump_status['lever_name']})"
            elif not stats.get("beeminder_slug") and lang.lower() != "arabic":
                # This language is in the pile but has no Beeminder accountability plan yet.
                pump_status["goal_met"] = True # Effectively deprioritize unplanned goals
                pump_status["lever_name"] = "No Goal (Unplanned)"
            
            results[lang] = pump_status

        # 3. Sort results: 
        # - Priority boosted goals (GREEK) first if not met
        # - Then unmet goals
        # - Then by target_flow_rate descending
        sorted_items = sorted(
            results.items(),
            key=lambda x: (
                not (x[1].get("priority_boost") and not x[1]["goal_met"]),
                x[1]["goal_met"], 
                -x[1]["target_flow_rate"]
            )
        )
        
        from collections import OrderedDict
        return OrderedDict(sorted_items)

    except Exception as e:
        logger.error(f"Failed to calculate Review Pump stats: {e}")
        return {"error": str(e)}

async def check_reminder_needed(user_id: str = None) -> Dict[str, Any]:
    return await reminder_service.check_reminder_needed(user_id)

async def get_last_sent_time(msg_type: Optional[str] = None, user_id: str = None) -> Optional[datetime]:
    target_user_id = usage_tracker.resolve_user_id(user_id)
    neon_url = os.getenv("NEON_DB_URL")
    if not neon_url:
        return None
    
    def _fetch():
        import psycopg2
        with psycopg2.connect(neon_url) as conn:
            with conn.cursor() as cur:
                if msg_type:
                    cur.execute(
                        "SELECT sent_at FROM message_log WHERE type = %s AND user_id = %s ORDER BY sent_at DESC LIMIT 1", 
                        (msg_type, target_user_id)
                    )
                else:
                    cur.execute(
                        "SELECT sent_at FROM message_log WHERE user_id = %s ORDER BY sent_at DESC LIMIT 1", 
                        (target_user_id,)
                    )
                row = cur.fetchone()
                return row[0] if row else None
    try:
        return await asyncio.to_thread(_fetch)
    except Exception as e:
        logger.error(f"Failed to fetch last sent time: {e}")
        return None

# ---------------------------------------------------------------------------
# Shared nag damping (contracts/nag_damping_cases.json, #349 #368)
# ---------------------------------------------------------------------------
# The Python twin of Spin's damping and daily-cap gates. One SQL read fetches
# the recent message_log rows; nag_damping_verdict applies the rules. A row
# dated after now is included (and damps), matching Spin's
# sent_at > now() - interval '240 minutes'.
NAG_DAMPING_MINUTES = 240
NAG_DEFAULT_MAX_PER_DAY = 3
NAG_TIMEZONE = "America/New_York"  # hard-coded per the operator ruling; users.timezone is not read
NAG_GUARD_SQL = """
    SELECT type, channel, status, sent_at
    FROM message_log
    WHERE user_id = %s AND sent_at > now() - interval '48 hours'
"""


def _counts_toward_cap(row: Dict[str, Any]) -> bool:
    """Outbound WhatsApp nag: channel whatsapp (NULL reads as whatsapp), status sent/failed/NULL."""
    if row.get("type") == "phone_verification":
        return False
    channel = row.get("channel") or "whatsapp"
    return channel == "whatsapp" and row.get("status") in (None, "sent", "failed")


def _counts_toward_damping(row: Dict[str, Any]) -> bool:
    """Any-channel nag: an outbound WhatsApp nag, or a local phone nag that was shown."""
    if row.get("type") == "phone_verification":
        return False
    if _counts_toward_cap(row):
        return True
    return row.get("channel") == "android_native" and row.get("status") == "shown"


def _nag_cap(value: Any) -> int:
    """max_messages_per_day as Spin's Prefs::from_json reads it.

    Integers, finite floats (floored) and integer strings are read; a
    negative cap is 0; anything else (junk, bools, lists) is the default.
    """
    import math
    if isinstance(value, bool):
        return NAG_DEFAULT_MAX_PER_DAY
    if isinstance(value, int):
        n = value
    elif isinstance(value, float) and math.isfinite(value):
        n = math.floor(value)
    elif isinstance(value, str) and "_" not in value:
        try:
            n = int(value.strip())
        except ValueError:
            return NAG_DEFAULT_MAX_PER_DAY
    else:
        return NAG_DEFAULT_MAX_PER_DAY
    return max(0, n)


def nag_damping_verdict(message_log: List[Dict[str, Any]], now: datetime,
                        prefs: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """{'verdict': 'send'|'skip', 'reason': 'eligible'|'damped'|'daily_cap'}.

    - damped: a counted nag on any channel is under NAG_DAMPING_MINUTES old
      (whole minutes, floor of seconds / 60; a future-dated row counts).
    - daily_cap: WhatsApp nags whose sent_at falls on today's New York date
      reach prefs.max_messages_per_day (default 3). android_native rows and
      phone_verification never count toward the cap.
    """
    from zoneinfo import ZoneInfo
    ny = ZoneInfo(NAG_TIMEZONE)
    prefs = prefs or {}
    cap = _nag_cap(prefs.get("max_messages_per_day"))
    today_ny = now.astimezone(ny).date()

    def _utc(value: datetime) -> datetime:
        # message_log.sent_at is timestamptz; a naive value is read as UTC.
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value

    rows = [{**row, "sent_at": _utc(row["sent_at"])} for row in message_log
            if row.get("sent_at") is not None]

    for row in rows:
        if not _counts_toward_damping(row):
            continue
        if int((now - row["sent_at"]).total_seconds() // 60) < NAG_DAMPING_MINUTES:
            return {"verdict": "skip", "reason": "damped"}

    sent_today = sum(
        1 for row in rows
        if _counts_toward_cap(row) and row["sent_at"].astimezone(ny).date() == today_ny
    )
    if sent_today >= cap:
        return {"verdict": "skip", "reason": "daily_cap"}
    return {"verdict": "send", "reason": "eligible"}


def _nag_guard_rows(neon_url: str, target_user_id: str) -> List[Dict[str, Any]]:
    import psycopg2
    with psycopg2.connect(neon_url) as conn:
        with conn.cursor() as cur:
            cur.execute(NAG_GUARD_SQL, (target_user_id,))
            return [
                {"type": r[0], "channel": r[1], "status": r[2], "sent_at": r[3]}
                for r in cur.fetchall()
            ]


def _delivery_channel_status(delivery_result: Dict[str, Any]) -> tuple:
    """(channel, status) for the message_log row of one delivery attempt.

    Any WhatsApp attempt is a WhatsApp row, sent or failed: a failed attempt
    damps and counts toward the cap (contracts/nag_damping_cases.json), even
    when smart_send_message then fell through to the console fallback. Only
    a console delivery where no WhatsApp send was tried is console/not_sent;
    anything else reads as WhatsApp, so an unknown result still damps.
    """
    tried_whatsapp = any(
        str((a or {}).get("method", "")).startswith("whatsapp")
        for a in delivery_result.get("attempts") or []
    )
    if delivery_result.get("method") == "console" and not tried_whatsapp:
        return "console", "not_sent"
    return "whatsapp", ("sent" if delivery_result.get("sent") else "failed")


async def send_reminder_message(message_data: Dict[str, Any], user_id: str = None) -> Dict[str, Any]:
    """Send one reminder, after the shared damping guard, and log it truthfully.

    - The guard (nag_damping_verdict over NAG_GUARD_SQL) runs before any send.
      trigger_reminder_check can still be called by hand, so this path needs
      the same 4-hour any-channel damping and New York daily cap as Spin. A
      failed message_log read fails closed. A failed prefs read gives {},
      so the default cap of 3 applies, as in Spin.
    - It does not apply Spin's 14:00-17:59 New York window. This path is a
      manual or ReminderService-driven override (ReminderService keeps its
      own windows); damping and the shared daily cap bound it.
    - The result carries 'logged': False when the message_log write failed,
      because an unlogged send is invisible to damping and the cap.
    - sent_at is the database's NOW() (timestamptz, UTC), date is the New York
      date, and channel is explicit. A console fallback with no WhatsApp
      attempt is channel 'console', status 'not_sent', never a WhatsApp
      'sent'. A failed WhatsApp attempt is 'whatsapp'/'failed', so it damps.
    """
    msg_type = message_data.get("type")
    use_template = message_data.get("template_sid") is not None
    target_user_id = usage_tracker.resolve_user_id(user_id)

    neon_url = os.getenv("NEON_DB_URL")
    if not neon_url:
        return {"sent": False, "reason": "NEON_DB_URL not configured"}

    try:
        guard_rows = await asyncio.to_thread(_nag_guard_rows, neon_url, target_user_id)
        prefs = await asyncio.to_thread(neon_checker.get_notification_prefs, target_user_id)
    except Exception as e:
        logger.error(f"Reminder guard read failed; not sending: {type(e).__name__}")
        return {"sent": False, "skipped": True, "reason": "guard_unavailable"}
    verdict = nag_damping_verdict(guard_rows, datetime.now(timezone.utc), prefs or {})
    if verdict["verdict"] != "send":
        logger.info(f"Reminder {msg_type} not sent: {verdict['reason']}")
        return {"sent": False, "skipped": True, "reason": verdict["reason"]}

    message = message_data.get("message") or message_data.get("fallback_message")
    if use_template:
        from twilio_sender import send_whatsapp_template
        template_sid = message_data.get("template_sid")
        variables = message_data.get("variables", {})
        success = send_whatsapp_template(template_sid, variables, user_id=target_user_id)
        delivery_result = {
            "sent": success,
            "method": "whatsapp_template",
            "template_sid": template_sid
        }
    else:
        delivery_result = smart_send_message(message, user_id=target_user_id)

    # Log to Neon, regardless of success or failure
    channel_val, status_val = _delivery_channel_status(delivery_result)
    if status_val == "sent":
        error_val = None
    elif status_val == "not_sent":
        error_val = "Not delivered: console fallback"
    else:
        error_val = "Failed to send (check twilio_sender logs)"

    # Encrypt PII fields (error_msg, content) before storing
    encrypted_content = usage_tracker.encryption.try_encrypt(message)
    error_val = usage_tracker.encryption.try_encrypt(error_val)

    def _write_log():
        import psycopg2
        with psycopg2.connect(neon_url) as conn:
            with conn.cursor() as cur:
                try:
                    cur.execute(
                        "INSERT INTO message_log (date, type, sent_at, user_id, status, error_msg, content, channel) "
                        "VALUES ((NOW() AT TIME ZONE 'America/New_York')::date, %s, NOW(), %s, %s, %s, %s, %s)",
                        (msg_type, target_user_id, status_val, error_val, encrypted_content, channel_val)
                    )
                except psycopg2.errors.UndefinedColumn:
                    # Fallback if schema wasn't migrated (NULL channel and status read as a
                    # WhatsApp send, so the guard fails closed on these rows).
                    conn.rollback()
                    cur.execute(
                        "INSERT INTO message_log (date, type, sent_at, user_id) "
                        "VALUES ((NOW() AT TIME ZONE 'America/New_York')::date, %s, NOW(), %s)",
                        (msg_type, target_user_id)
                    )

    # An unlogged send is invisible to damping and the cap (here and in
    # Spin), so the result says so instead of hiding it.
    try:
        await asyncio.to_thread(_write_log)
        logged = True
    except Exception as e:
        logger.error(f"Failed to log message to Neon: {type(e).__name__}")
        logged = False

    return {**delivery_result, "logged": logged}



async def get_arabic_skip_count(user_id: str = None) -> int:
    """Return the number of Arabic reminders sent in the last 24h (skip count proxy).

    Used as skip_count_provider for ReminderService Phase 3 escalation.
    Returns 0 if NEON_DB_URL is not configured or on any DB error.
    """
    from services.arabic_skip_counter import count_arabic_reminders
    target_user_id = usage_tracker.resolve_user_id(user_id)
    neon_url = os.getenv("NEON_DB_URL", "")
    if not neon_url:
        return 0
    return await asyncio.to_thread(count_arabic_reminders, neon_url, target_user_id)


async def get_walk_history(user_id: str = None) -> list:
    """Return start_time datetimes for walk_inferences in the last 30 days.

    Used as walk_history_provider for ReminderService smart_nag integration.
    Returns [] if NEON_DB_URL is not configured or on any DB error.
    """
    from datetime import timedelta
    target_user_id = usage_tracker.resolve_user_id(user_id)
    neon_url = os.getenv("NEON_DB_URL", "")
    if not neon_url:
        return []

    def _fetch():
        import psycopg2
        cutoff = datetime.now(tz=None) - timedelta(days=30)
        with psycopg2.connect(neon_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT start_time FROM walk_inferences "
                    "WHERE user_id = %s AND start_time >= %s "
                    "ORDER BY start_time ASC",
                    (target_user_id, cutoff),
                )
                rows = cur.fetchall()
                return [row[0] for row in rows]

    try:
        return await asyncio.to_thread(_fetch)
    except Exception as e:
        logger.error(f"get_walk_history failed: {e}")
        return []


reminder_service = ReminderService(get_narrator_context, get_coaching_insight, get_last_sent_time, velocity_provider=get_language_velocity_stats, skip_count_provider=get_arabic_skip_count, walk_history_provider=get_walk_history)

# ---------------------------------------------------------------------------
# Budget Governor — Neon-backed (Phase 1 complete, Phase 2 MCP exposure)
# ---------------------------------------------------------------------------
from services.budget_governor import NeonBudgetGovernor as _NeonBudgetGovernor

# OpenRouter Tracker
# ---------------------------------------------------------------------------
try:
    from openrouter_tracker import OpenRouterTracker as _OpenRouterTracker
    _openrouter_tracker = _OpenRouterTracker()
except Exception as e:
    logger.warning(f"OpenRouterTracker init failed: {e}")
    _openrouter_tracker = None

def _local_claude_plan_status() -> Optional[Dict[str, Any]]:
    """The local user's Claude plan status for the Budget Governor (#396).
    No local user means an unknown plan, which the governor never treats as free."""
    target_user_id = resolve_target_user(None)
    if not target_user_id:
        return {"state": "unknown", "reason": "no local user"}
    return _get_claude_plan_status_sync(target_user_id)


def _local_helix_pace_status() -> Optional[Dict[str, Any]]:
    """The local user's Helix grant status, for the governor's floor-pace guard
    (decided 2026-12-07 on #399). None unless the budget is the Helix grant."""
    target_user_id = resolve_target_user(None)
    if not target_user_id:
        return None
    status = usage_tracker.get_budget_status(target_user_id)
    return status if status.get("source_type") == "helix_grant" else None


_neon_budget_governor = _NeonBudgetGovernor(claude_plan_status=_local_claude_plan_status,
                                            helix_pace_status=_local_helix_pace_status)

@mcp.tool(description="Get per-bucket LLM spend envelope status and routing recommendation (Budget Governor).")
def get_budget_governor_status(user_id: str = None) -> Dict[str, Any]:
    """Returns per-bucket consumption, envelope status, and a routing recommendation.

    Local NeonBudgetGovernor only; the Fermyon WASM copy is retired (#346).
    """
    return _neon_budget_governor.get_status()

@mcp.tool(description="Check if a spend would be allowed under the 5%/5% envelope (Budget Governor).")
def budget_governor_check(bucket: str, cost_estimate: float = 0.01, user_id: str = None) -> Dict[str, Any]:
    """Returns 'allow', 'defer', or 'deny' for the given bucket and estimated cost."""
    return {"envelope": _neon_budget_governor.check_envelope(bucket, cost_estimate), "bucket": bucket}

@mcp.tool(description="Record a spend event in the Budget Governor log (Neon-backed).")
def budget_governor_record(bucket: str, cost: float, model: str = "", request_id: str = "", user_id: str = None) -> Dict[str, Any]:
    """Persist a spend event; returns the envelope status after recording."""
    _neon_budget_governor.record_spend(bucket, cost)
    return {"recorded": True, "bucket": bucket, "cost": cost, "envelope": _neon_budget_governor.check_envelope(bucket, 0.01)}

@mcp.tool(description="Get the recommended bucket for the next task (Helix Inversion: prefer SPEND buckets).")
def budget_governor_recommend(user_id: str = None) -> Dict[str, Any]:
    """Returns the best bucket to route the next request to."""
    return {"recommendation": _neon_budget_governor.recommend_bucket()}

@mcp.tool(description="Enforcement gate: returns a blocking response if the bucket is at hard limit (deny), or a warning if rate-limited (defer).")
def budget_governor_gate(bucket: str, cost_estimate: float = 0.01, user_id: str = None) -> Dict[str, Any]:
    """Pre-flight check for MCP handlers. Returns None if allowed, or a dict with budget_halted/warning if blocked/throttled."""
    result = _neon_budget_governor.budget_gate(bucket, cost_estimate)
    if result is None:
        return {"allowed": True}
    return result

@mcp.tool(description="Record an OpenRouter request (increments request counter for free tier tracking).")
def budget_governor_record_openrouter_request(count: int = 1, model: str = "", user_id: str = None) -> Dict[str, Any]:
    """Record OpenRouter API requests for daily free-tier tracking (resets midnight UTC)."""
    _neon_budget_governor.record_spend("openrouter_requests", float(count))
    envelope = _neon_budget_governor.check_envelope("openrouter_requests", 0.01)
    return {"recorded": True, "bucket": "openrouter_requests", "requests": count, "envelope": envelope}

@mcp.tool(description="Record OpenRouter paid usage in dollars.")
def budget_governor_record_openrouter_dollars(cost: float, model: str = "", user_id: str = None) -> Dict[str, Any]:
    """Record OpenRouter paid API usage in dollars."""
    _neon_budget_governor.record_spend("openrouter", cost)
    envelope = _neon_budget_governor.check_envelope("openrouter", 0.01)
    return {"recorded": True, "bucket": "openrouter", "cost": cost, "envelope": envelope}

@mcp.tool(description="Get OpenRouter status: requests used today, dollar spend, and free tier remaining.")
def budget_governor_openrouter_status(user_id: str = None) -> Dict[str, Any]:
    """Get current OpenRouter usage: free requests used/remaining, paid dollars used/remaining."""
    status = _neon_budget_governor.get_status()
    buckets = status.get("buckets", {})
    or_req = buckets.get("openrouter_requests", {})
    or_dol = buckets.get("openrouter", {})
    req_limit = or_req.get("limit", 1000)
    req_used = or_req.get("spent_total", 0)
    dol_limit = or_dol.get("limit", 10)
    dol_used = or_dol.get("spent_total", 0)
    return {
        "requests": {
            "limit": req_limit,
            "used": req_used,
            "remaining": max(0, req_limit - req_used),
            "envelope": or_req.get("envelope", "allow"),
            "resets_at": "midnight UTC",
        },
        "dollars": {
            "limit": dol_limit,
            "used": dol_used,
            "remaining": max(0, dol_limit - dol_used),
            "envelope": or_dol.get("envelope", "allow"),
        },
        "overall_recommendation": "use_free_tier" if req_used < req_limit * 0.8 else "consider_paid",
    }

def get_modality_status(role: str, mins: float) -> str:
    """Status for a role at an age in minutes, from contracts/pulse_roles.json (#346).

    Roles the registry hides (retired, or unlisted and stale) report 'hidden'.
    """
    verdict = _classify_pulse_role(role, mins)
    return verdict["status"] if verdict["visible"] else "hidden"


# Cron and webhook refusals Spin counted today (New York day). One row per day,
# endpoint and reason; a row's last_at falls on its own day, so filtering on
# last_at avoids depending on the day column's name. burned_key probes from
# scripts/verify_spin_deploy.sh are counted in the total but never alert.
REFUSALS_TODAY_SQL = """
    SELECT COALESCE(SUM("count"), 0)::BIGINT,
           COALESCE(SUM("count") FILTER (WHERE reason = 'bad_key'), 0)::BIGINT
    FROM internal_refusals
    WHERE (last_at AT TIME ZONE 'America/New_York')::date
          = (now() AT TIME ZONE 'America/New_York')::date
"""


def _as_count(value: Any) -> int:
    from decimal import Decimal
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return 0
    return max(int(value), 0)


def _refusals_today(conn, cur) -> tuple:
    """(total, bad_key) refusals today; a missing table or any error counts as 0."""
    try:
        cur.execute(REFUSALS_TODAY_SQL)
        row = cur.fetchone()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return 0, 0
    if not isinstance(row, (tuple, list)) or len(row) < 2:
        return 0, 0
    return _as_count(row[0]), _as_count(row[1])


async def fetch_system_pulse(user_id: str) -> Dict[str, Any]:
    """Fetch heartbeats from scheduler_election and return pulse modalities.

    Roles, display names, limits and visibility come from
    contracts/pulse_roles.json (#346): one modality per role, newest heartbeat
    wins (the user's own row on a tie), retired roles hidden, unlisted roles
    shown only while fresh, GHOST 'paused' unless MECRIS_GHOST_ENABLED is set.
    """
    neon_url = os.getenv("NEON_DB_URL")
    if not neon_url:
        return {"modalities": []}

    target_user_id = usage_tracker.resolve_user_id(user_id)

    def _query():
        import psycopg2
        with psycopg2.connect(neon_url) as conn:
            with conn.cursor() as cur:
                try:
                    cur.execute("""
                        SELECT role, heartbeat,
                               EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP - heartbeat)) / 60 AS minutes_since,
                               last_status, intent, last_error,
                               user_id IS NOT NULL AS own
                        FROM scheduler_election
                        WHERE user_id = %s OR user_id IS NULL
                        ORDER BY heartbeat DESC
                    """, (target_user_id,))
                except Exception:
                    conn.rollback()
                    cur.execute("""
                        SELECT role, heartbeat,
                               EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP - heartbeat)) / 60 AS minutes_since,
                               NULL, NULL, NULL,
                               user_id IS NOT NULL AS own
                        FROM scheduler_election
                        WHERE user_id = %s OR user_id IS NULL
                        ORDER BY heartbeat DESC
                    """, (target_user_id,))
                rows = cur.fetchall()
                refusals = (0, 0)
                if any(r[0] == "akamai_functions" for r in rows):
                    refusals = _refusals_today(conn, cur)
                return rows, refusals

    try:
        rows, (refusals_total, refusals_bad_key) = await asyncio.to_thread(_query)
        candidates = []
        for row in rows:
            role, heartbeat, mins_since, last_status, intent, last_error = row[:6]
            candidates.append({
                "role": role,
                "heartbeat": heartbeat,
                "minutes": None if mins_since is None else float(mins_since),
                "own": bool(row[6]) if len(row) > 6 else False,
                "last_status": last_status,
                "intent": intent,
                "last_error": last_error,
            })

        modalities = []
        for row in _pick_newest_pulse_rows(candidates):
            verdict = _classify_pulse_role(row["role"], row["minutes"])
            if not verdict["visible"]:
                continue
            heartbeat = row["heartbeat"]
            modality = {
                "role": verdict["display"],
                "status": verdict["status"],
                "last_seen": heartbeat.isoformat() if heartbeat else "never",
                "minutes_since": _whole_minutes(row["minutes"]),
                "last_status": row["last_status"],
                "intent": row["intent"],
                "last_error": row["last_error"],
            }
            if row["role"] == "akamai_functions":
                modality["refusals_today"] = refusals_total
                modality["bad_key_refusals_today"] = refusals_bad_key
            modalities.append(modality)
        return {"modalities": modalities}
    except Exception as e:
        logger.error(f"fetch_system_pulse failed: {e}")
        return {"modalities": []}

@mcp.tool(description="Get unified daily goal completion status for the Majesty Cake widget (kingdonb/mecris#170). Returns X/Y goals satisfied and all_clear flag.")
async def get_daily_aggregate_status(user_id: str = None) -> Dict[str, Any]:
    """Returns aggregated daily goal completion: daily walk (>=2000 steps), Arabic review pump, Greek review pump."""
    target_user_id = resolve_target_user(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}
    goals = []

    # Goal 1: Daily Walk (>=2000 steps via Neon or Beeminder)
    try:
        walk_status = await get_cached_daily_activity("bike", target_user_id)
        goals.append({
            "name": "daily_walk",
            "label": "Daily Walk (2000 steps)",
            "satisfied": bool(walk_status.get("has_activity_today", False)),
            "source": walk_status.get("source", "unknown"),
        })
    except Exception as e:
        logger.error(f"get_daily_aggregate_status: walk check failed: {e}")
        goals.append({"name": "daily_walk", "label": "Daily Walk (2000 steps)", "satisfied": False, "error": str(e)})

    # Goals 2 & 3: Arabic and Greek Review Pump (goal_met from velocity stats)
    lang_stats_list = []
    try:
        lang_stats = await get_language_velocity_stats(target_user_id)
        for lang_key, label in [("arabic", "Arabic Review Pump"), ("greek", "Greek Review Pump")]:
            # Convert OrderedDict items to list for the frontend
            stat = next((v for k, v in lang_stats.items() if isinstance(v, dict) and k.lower() == lang_key), None)
            if stat:
                # Add to aggregate goals
                target_flow = stat.get("target_flow_rate")
                goals.append({
                    "name": f"{lang_key}_review",
                    "label": label,
                    "satisfied": bool(stat.get("goal_met", False)) or (target_flow is not None and target_flow <= 0.0),
                    "status": stat.get("status", "unknown"),
                })
            else:
                goals.append({
                    "name": f"{lang_key}_review",
                    "label": label,
                    "satisfied": False,
                    "error": "Missing data",
                })
        
        # Prepare full language list for icons/counts
        for name, data in lang_stats.items():
            lang_stats_list.append({
                "name": name,
                "daily_completions": data.get("current_flow_rate", 0),
                "absolute_target": data.get("absolute_target", 0),
                "goal_met": data.get("goal_met", False)
            })

    except Exception as e:
        logger.error(f"get_daily_aggregate_status: language stats failed: {e}")
        for lang_key, label in [("arabic", "Arabic Review Pump"), ("greek", "Greek Review Pump")]:
            goals.append({"name": f"{lang_key}_review", "label": label, "satisfied": False, "error": str(e)})

    system_pulse = await fetch_system_pulse(target_user_id)

    # Fetch budget and distance for odometers
    budget_status = await asyncio.to_thread(usage_tracker.get_budget_status, target_user_id)
    latest_walk = await asyncio.to_thread(neon_checker.get_latest_walk, target_user_id)
    
    today_distance_miles = 0.0
    today_steps = 0
    if latest_walk:
        # Check if walk is from today
        walk_start = latest_walk.get("start_time")
        if isinstance(walk_start, datetime) and walk_start.date() == date.today():
            meters = float(latest_walk.get("distance_meters") or 0)
            today_distance_miles = meters * 0.000621371
            today_steps = int(latest_walk.get("step_count") or 0)

    satisfied_count = sum(1 for g in goals if g["satisfied"])
    total_count = len(goals)
    return {
        "goals": goals,
        "satisfied_count": satisfied_count,
        "goals_met": satisfied_count,
        "total_count": total_count,
        "total_goals": total_count,
        "all_clear": satisfied_count == total_count,
        "score": f"{satisfied_count}/{total_count}",
        "components": {
            "walk": next((g["satisfied"] for g in goals if g["name"] == "daily_walk"), False),
            "arabic": next((g["satisfied"] for g in goals if g["name"] == "arabic_review"), False),
            "greek": next((g["satisfied"] for g in goals if g["name"] == "greek_review"), False)
        },
        "budget_remaining": budget_status.get("remaining_budget", 0),
        "today_distance_miles": today_distance_miles,
        "today_steps": today_steps,
        "languages": lang_stats_list,
        "system_pulse": system_pulse
    }

@mcp.tool(description="Update user notification preferences (time windows, vacation mode, max_messages_per_day, etc).")
async def set_notification_prefs(
    vacation_mode: Optional[bool] = None,
    time_window_start: Optional[int] = None,
    time_window_end: Optional[int] = None,
    sms_opted_in: Optional[bool] = None,
    max_messages_per_day: Optional[int] = None,
    user_id: str = None
) -> Dict[str, Any]:
    """Update user preferences stored in Neon notification_prefs JSONB.

    max_messages_per_day caps WhatsApp nags per New York day (default 3); the
    Spin gates and the Python send guard both read it.
    """
    target_user_id = usage_tracker.resolve_user_id(user_id)
    if not target_user_id:
        return {"error": "Authentication Required"}

    if max_messages_per_day is not None and not 0 <= max_messages_per_day <= 24:
        return {"status": "error", "message": "max_messages_per_day must be between 0 and 24"}

    prefs = {}
    if vacation_mode is not None: prefs["vacation_mode"] = vacation_mode
    if time_window_start is not None: prefs["time_window_start"] = time_window_start
    if time_window_end is not None: prefs["time_window_end"] = time_window_end
    if sms_opted_in is not None: prefs["sms_opted_in"] = sms_opted_in
    if max_messages_per_day is not None: prefs["max_messages_per_day"] = max_messages_per_day

    if not prefs:
        return {"status": "error", "message": "No preferences provided to update"}

    success = await asyncio.to_thread(neon_checker.update_notification_prefs, target_user_id, prefs)
    if success:
        return {"status": "success", "message": "Preferences updated", "updated_fields": list(prefs.keys())}
    else:
        return {"status": "error", "message": "Failed to update preferences in database"}

@mcp.tool(description="GDPR right-to-erasure: permanently delete all data for a user. Removes token_bank first (no CASCADE), then users row (CASCADE deletes walk_inferences, language_stats, goals, message_log, usage_sessions, autonomous_turns, budget_tracking).")
def delete_user_data(user_id: str = None) -> Dict[str, Any]:
    target_user_id = usage_tracker.resolve_user_id(user_id)
    neon_url = os.getenv("NEON_DB_URL")
    if not neon_url:
        return {"deleted": False, "error": "NEON_DB_URL not configured"}

    def _delete():
        import psycopg2
        with psycopg2.connect(neon_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pocket_id_sub FROM users WHERE pocket_id_sub = %s",
                    (target_user_id,)
                )
                if cur.fetchone() is None:
                    return {"deleted": False, "error": f"User not found: {target_user_id}"}
                cur.execute("DELETE FROM token_bank WHERE user_id = %s", (target_user_id,))
                cur.execute("DELETE FROM users WHERE pocket_id_sub = %s", (target_user_id,))
                return {"deleted": True, "user_id": target_user_id}

    try:
        return _delete()
    except Exception as e:
        logger.error(f"delete_user_data failed: {e}")
        return {"deleted": False, "error": str(e)}


@mcp.tool(description="GDPR data portability: export all data for a user as structured JSON. Returns rows from users, language_stats, budget_tracking, token_bank, walk_inferences, message_log, and claude_plan_usage_readings tables.")
def export_user_data(user_id: str = None) -> Dict[str, Any]:
    target_user_id = usage_tracker.resolve_user_id(user_id)
    neon_url = os.getenv("NEON_DB_URL")
    if not neon_url:
        return {"exported": False, "error": "NEON_DB_URL not configured"}

    def _rows(cur, table: str, col: str) -> list:
        cur.execute(f"SELECT * FROM {table} WHERE {col} = %s", (target_user_id,))
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def _export():
        import psycopg2
        with psycopg2.connect(neon_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM users WHERE pocket_id_sub = %s",
                    (target_user_id,)
                )
                cols = [d[0] for d in cur.description]
                user_rows = [dict(zip(cols, row)) for row in cur.fetchall()]
                if not user_rows:
                    return {"exported": False, "error": f"User not found: {target_user_id}"}
                return {
                    "exported": True,
                    "user_id": target_user_id,
                    "data": {
                        "users": user_rows,
                        "language_stats": _rows(cur, "language_stats", "user_id"),
                        "budget_tracking": _rows(cur, "budget_tracking", "user_id"),
                        "token_bank": _rows(cur, "token_bank", "user_id"),
                        "walk_inferences": _rows(cur, "walk_inferences", "user_id"),
                        "message_log": _rows(cur, "message_log", "user_id"),
                        "claude_plan_usage_readings": _rows(cur, "claude_plan_usage_readings", "user_id"),
                    }
                }

    try:
        _claude_plan_store.init_database()  # ensure the table exists before SELECT
    except Exception as e:
        logger.warning(f"export_user_data: claude_plan_usage init skipped: {e}")

    try:
        return _export()
    except Exception as e:
        logger.error(f"export_user_data failed: {e}")
        return {"exported": False, "error": str(e)}


_rag_retriever = RAGRetriever()


@mcp.tool(
    description=(
        "Search Mecris docs and session logs using BM25 keyword retrieval. "
        "Returns the top-5 most relevant text chunks. "
        "Use for answering questions about past decisions, project architecture, "
        "session history, or configuration. "
        "Instructs the caller to say 'I don't know' if no results are found."
    )
)
def ask_mecris(query: str) -> Dict[str, Any]:
    """Retrieve relevant documentation and session log chunks for a query."""
    if not query.strip():
        return {
            "query": query,
            "result_count": 0,
            "results": [],
            "note": "Empty query — please provide a search term.",
        }
    results = _rag_retriever.retrieve(query, top_k=5)
    answer = _rag_generate(query, results)
    note = (
        "Results are BM25 keyword-ranked. Use retrieved snippets as context for your answer."
        if results
        else "No matching chunks found. If the context does not contain the answer, say 'I don't know'."
    )
    return {
        "query": query,
        "result_count": len(results),
        "answer": answer,
        "results": results,
        "note": note,
    }


@mcp.tool(
    description=(
        "Search the user's local Chrome bookmarks by keyword. "
        "Returns bookmarks whose title, URL, or folder path match the keyword (case-insensitive). "
        "Useful for finding forgotten resources related to a current task or goal. "
        "Reads the Bookmarks JSON file from the default Chrome profile on macOS or Linux; "
        "returns an empty result if the file is not present (e.g. in CI or non-Chrome environments)."
    )
)
def get_bookmarks_by_topic(keyword: str) -> Dict[str, Any]:
    """Search Chrome bookmarks by keyword across title, URL, and folder."""
    return _get_bookmarks_by_topic(keyword)


@mcp.tool(
    description=(
        "Semantic search over Chrome bookmarks using TF-IDF cosine similarity. "
        "Ranks bookmarks by relevance to a natural-language query rather than exact keyword match. "
        "Returns up to top_k results with a relevance score. "
        "Reads the Bookmarks JSON file from the default Chrome profile on macOS or Linux; "
        "returns an empty result if the file is not present (e.g. in CI or non-Chrome environments). "
        "Toward kingdonb/mecris#208."
    )
)
def search_bookmarks(query: str, top_k: int = 3) -> Dict[str, Any]:
    """Semantic search over Chrome bookmarks using TF-IDF cosine similarity."""
    return _search_bookmarks(query, top_k=top_k)


def run_http_bridge():
    """Run the Android/Web HTTP bridge (blocking). Binds loopback unless
    MECRIS_BRIDGE_HOST says otherwise."""
    import uvicorn
    host = bridge_host()
    logger.info(f"Starting Mecris Android Bridge on http://{host}:{BRIDGE_PORT}")
    uvicorn.run(app, host=host, port=BRIDGE_PORT, log_level="error")


if __name__ == "__main__":
    import sys
    import asyncio
    import threading
    import os
    import stat

    def log(msg):
        print(f"[MECRIS MAIN] {msg}", file=sys.stderr, flush=True)

    log(f"Starting, argv={sys.argv}, pid={os.getpid()}")

    use_stdio = "--stdio" in sys.argv
    use_http = "--http" in sys.argv

    # Start HTTP server for Android Bridge by default (or if --http requested)
    def run_http_server():
        try:
            log("HTTP server thread starting")
            run_http_bridge()
            log("HTTP server thread exited (uvicorn returned)")
        except Exception as e:
            log(f"HTTP SERVER ERROR: {e}")
            import traceback
            traceback.print_exc(file=sys.stderr)

    # Always launch HTTP bridge in a background thread to keep it independent of stdio/mcp
    http_thread = threading.Thread(target=run_http_server, daemon=True)
    http_thread.start()
    log("HTTP thread started")

    if use_stdio:
        # When --stdio is explicitly passed, ALWAYS run the stdio server.
        # Pi's StdioClientTransport should provide a pipe, but in case it doesn't,
        # we trust the flag over the stdin check.
        log("Running MCP stdio server (--stdio flag)")
        async def run_stdio_with_scheduler():
            log("Starting scheduler")
            scheduler.start()
            start_claude_snapshot_ingest()
            # Start walk cache listener (pg_notify invalidation)
            try:
                from services.walk_cache_listener import start_walk_cache_listener, set_cache_reference
                set_cache_reference(daily_activity_cache)
                asyncio.create_task(start_walk_cache_listener())
                log("Walk cache listener started")
            except Exception as e:
                log(f"Walk cache listener not started: {e}")
            try:
                log("Running mcp.run_stdio_async")
                await mcp.run_stdio_async()
                log("mcp.run_stdio_async returned")
            finally:
                log("Shutting down scheduler")
                scheduler.shutdown()
        
        try:
            asyncio.run(run_stdio_with_scheduler())
        except Exception as e:
            log(f"STDIO SERVER ERROR: {e}")
            import traceback
            traceback.print_exc(file=sys.stderr)
        finally:
            log("stdio server exited, keeping process alive for HTTP server")
            import time
            while True:
                time.sleep(3600)
    else:
        # Fallback to standard mcp.run() for manual terminal debugging
        # Run everything inside an event loop like the stdio branch
        log("Running MCP stdio server (fallback)")
        async def run_with_scheduler():
            log("Starting scheduler")
            scheduler.start()
            start_claude_snapshot_ingest()
            # Start walk cache listener (pg_notify invalidation)
            try:
                from services.walk_cache_listener import start_walk_cache_listener, set_cache_reference
                set_cache_reference(daily_activity_cache)
                asyncio.create_task(start_walk_cache_listener())
                log("Walk cache listener started")
            except Exception as e:
                log(f"Walk cache listener not started: {e}")
            try:
                log("Running mcp.run")
                await mcp.run()
                log("mcp.run returned")
            finally:
                log("Shutting down scheduler")
                scheduler.shutdown()
        
        try:
            asyncio.run(run_with_scheduler())
        except Exception as e:
            log(f"MCP SERVER ERROR: {e}")
            import traceback
            traceback.print_exc(file=sys.stderr)
        finally:
            log("server exited, keeping process alive for HTTP server")
            import time
            while True:
                time.sleep(3600)
