use serde::{Deserialize, Serialize};
use spin_sdk::{
    http::{Request, Response, Method},
    http_service,
    pg::{Connection, ParameterValue, DbValue},
    variables,
};
use http_body_util::BodyExt;
use sha2::{Sha256, Digest};
use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine as _};
use jwt_simple::prelude::*;
use aes_gcm::{aead::{Aead, KeyInit}, Aes256Gcm, Nonce};
use chrono::TimeZone;
use std::collections::BTreeMap;

mod claude_plan;
mod events;
mod gates;
mod outcome;
mod pace;
mod pulse;
mod scrape;
mod solar;

use gates::Verdict;
use outcome::{ReminderOutcome, SyncOutcome};

/// Present means yes, unless it is spelled out as 0 or false: a typo must not send for real.
fn is_dry_run(query: Option<&str>) -> bool {
    query_param(query, "dry_run").is_some_and(|v| !matches!(v.trim().to_ascii_lowercase().as_str(), "0" | "false"))
}

fn query_param(query: Option<&str>, key: &str) -> Option<String> {
    parse_form(query?).into_iter().find(|(k, _)| k == key).map(|(_, v)| v)
}

/// Who may call the `/internal/*` cron endpoints: only a caller presenting the configured
/// key, in the `x-internal-api-key` header or, for platform cron which can only set path
/// and query, the `key` query parameter. A signed-in user's bearer is not enough (v0.3.0).
/// An unset key authorizes nobody. So does the key that was once published.
async fn internal_request_check(req: &Request) -> Result<(), outcome::Refusal> {
    let cfg = variables::get("internal_api_key").await.unwrap_or_default();
    let header_key = req.headers().get("x-internal-api-key").and_then(|v| v.to_str().ok());
    let query_key = query_param(req.uri().query(), "key");
    outcome::check_internal_key(&cfg, header_key, query_key.as_deref())
}

async fn db_url() -> anyhow::Result<String> {
    match variables::get("db_url").await { Ok(v) if !v.is_empty() => Ok(v), _ => Ok(variables::get("neon_db_url").await?) }
}

/// Count a refused caller: one row per New York day, endpoint and reason, so scanners
/// cannot grow the table. The key-value store limits how many refusals a day reach the
/// database (outcome::REFUSAL_WRITES_PER_DAY). Best-effort: no store, table or database
/// ever changes the answer, and without the store the refusal is only logged.
async fn record_refusal(endpoint: &'static str, reason: outcome::Refusal) {
    println!("internal: refused {} ({})", endpoint, reason.code());
    if !refusal_write_allowed(endpoint, reason).await { return; }
    let Ok(db) = db_url().await else { return };
    let Ok(conn) = Connection::open(&db).await else { return };
    let _ = conn.execute("INSERT INTO internal_refusals (day, endpoint, reason, count, last_at) VALUES ((now() AT TIME ZONE 'America/New_York')::DATE, $1, $2, 1, now()) ON CONFLICT (day, endpoint, reason) DO UPDATE SET count = internal_refusals.count + 1, last_at = EXCLUDED.last_at", &[ParameterValue::Str(endpoint.to_string()), ParameterValue::Str(reason.code().to_string())]).await;
}

/// Takes one of the day's writes for this endpoint and reason, before the database opens.
async fn refusal_write_allowed(endpoint: &str, reason: outcome::Refusal) -> bool {
    let Ok(store) = spin_sdk::key_value::Store::open_default().await else { return false };
    let key = format!("refusals/{}/{}", endpoint, reason.code());
    let Ok(stored) = store.get(&key).await else { return false };
    let stored = stored.and_then(|b| String::from_utf8(b).ok());
    let day = chrono::Utc::now().with_timezone(&gates::NY).format("%Y-%m-%d").to_string();
    match outcome::next_refusal_entry(stored.as_deref(), &day) {
        Some(entry) => store.set(&key, entry.as_bytes()).await.is_ok(),
        None => false,
    }
}

async fn refuse_internal(endpoint: &'static str, reason: outcome::Refusal) -> anyhow::Result<Response<String>> {
    record_refusal(endpoint, reason).await;
    text_response(401, "Unauthorized")
}

fn db_to_i32(v: &DbValue) -> i32 { 
    match v { 
        DbValue::Int16(i) => *i as i32, 
        DbValue::Int32(i) => *i, 
        DbValue::Int64(i) => *i as i32, 
        DbValue::Str(s) => s.parse().unwrap_or(0),
        _ => 0 
    } 
}
fn db_to_f64(v: &DbValue) -> f64 { 
    match v { 
        DbValue::Floating32(f) => *f as f64, 
        DbValue::Floating64(f) => *f, 
        DbValue::Str(s) => s.parse().unwrap_or(0.0),
        _ => 0.0 
    } 
}
fn db_to_str(v: &DbValue) -> String { match v { DbValue::Str(s) => s.clone(), _ => String::new() } }
fn db_to_bool(v: &DbValue) -> bool { match v { DbValue::Boolean(b) => *b, _ => false } }

fn json_response<T: Serialize>(s: u16, d: &T) -> anyhow::Result<Response<String>> { Ok(Response::builder().status(s).header("content-type", "application/json").header("access-control-allow-origin", "*").body(serde_json::to_string(d)?)?) }
fn text_response(s: u16, t: &str) -> anyhow::Result<Response<String>> { Ok(Response::builder().status(s).header("access-control-allow-origin", "*").body(t.to_string())?) }
fn add_cors(mut r: Response<String>) -> Response<String> { r.headers_mut().insert("access-control-allow-origin", spin_sdk::http::HeaderValue::from_static("*")); r }

#[http_service]
async fn handle_sync_service(req: Request) -> anyhow::Result<Response<String>> {
    let mut path = req.uri().path().to_string();
    let method = req.method();
    
    // Fix for full URLs in path
    if path.starts_with("http") {
        if let Some(p) = path.split('/').nth(3) {
            path = format!("/{}", p);
        }
    }

    if method == &Method::OPTIONS { return Ok(Response::builder().status(204).header("access-control-allow-origin", "*").header("access-control-allow-methods", "GET, POST, PATCH, OPTIONS").header("access-control-allow-headers", "authorization, content-type, x-internal-api-key").body(String::new())?); }
    let resp = match (path.as_str(), method) {
        ("/walks", &Method::POST) => handle_walks_post(req).await?,
        ("/budget", &Method::GET) => handle_budget_get(req).await?,
        ("/languages", &Method::GET) => handle_languages_get(req).await?,
        ("/languages/multiplier", &Method::POST) => handle_multiplier_post(req).await?,
        ("/health", &Method::GET) => handle_health_get(req).await?,
        ("/version", &Method::GET) => json_response(200, &version_info(&variables::get("cloud_provider").await.unwrap_or_default()))?,
        ("/heartbeat", &Method::POST) => handle_heartbeat_post(req).await?,
        ("/helix-balance/request", &Method::POST) => handle_helix_balance_request_post(req).await?,
        ("/internal/cloud-sync", &Method::POST) => handle_cloud_sync(req).await?,
        ("/aggregate-status", &Method::GET) => handle_aggregate_status_get(req).await?,
        ("/claude-plan", &Method::GET) => handle_claude_plan_get(req).await?,
        ("/internal/log-message", &Method::POST) => handle_log_message_post(req).await?,
        ("/internal/log-message-event", &Method::POST) => handle_log_message_event_post(req).await?,
        ("/profile", &Method::POST) => handle_profile_post(req).await?,
        ("/profile", &Method::GET) => handle_profile_get(req).await?,
        ("/internal/trigger-reminders", _) => match internal_request_check(&req).await {
            Ok(()) => handle_trigger_reminders(req).await?,
            Err(r) => refuse_internal("trigger-reminders", r).await?,
        },
        ("/internal/failover-sync", _) => match internal_request_check(&req).await {
            Ok(()) => handle_failover_sync(req).await?,
            Err(r) => refuse_internal("failover-sync", r).await?,
        },
        ("/internal/weather-heuristic", &Method::GET) => handle_weather_heuristic_get(req).await?,
        ("/internal/request-phone-verification", &Method::POST) => handle_request_phone_verification_post(req).await?,
        ("/internal/confirm-phone-verification", &Method::POST) => handle_confirm_phone_verification_post(req).await?,
        ("/internal/twilio-webhook", &Method::POST) => handle_twilio_webhook_post(req).await?,
        ("/internal/twilio-status", &Method::POST) => handle_twilio_status_post(req).await?,
        _ => text_response(404, "Not Found")?,
    };
    Ok(add_cors(resp))
}

async fn handle_aggregate_status_get(req: Request) -> anyhow::Result<Response<String>> {
    let uid = match extract_user_id(req.headers().get("authorization")).await { Some(id) => id, None => return Ok(text_response(401, "Unauthorized")?) };
    let full = req.uri().query().map(|q| q.contains("full=true")).unwrap_or(false);
    let db = match variables::get("db_url").await { Ok(v) if !v.is_empty() => v, _ => variables::get("neon_db_url").await? };
    let conn = Connection::open(&db).await?;
    let walk_rs = conn.query("SELECT COUNT(*) FROM walk_inferences WHERE (start_time::TIMESTAMPTZ AT TIME ZONE 'America/New_York')::DATE = (CURRENT_TIMESTAMP AT TIME ZONE 'America/New_York')::DATE AND CAST(step_count AS INTEGER) >= 2000 AND user_id = $1", &[ParameterValue::Str(uid.clone())]).await?.collect().await?;
    let walked = !walk_rs.is_empty() && (db_to_i32(&walk_rs[0][0]) > 0);
    let lang_rows = conn.query("SELECT language_name, current_reviews, tomorrow_reviews, pump_multiplier::FLOAT8, daily_completions, beeminder_due_today FROM language_stats WHERE user_id = $1", &[ParameterValue::Str(uid.clone())]).await?.collect().await?;
    // A past vacation_mode_until is not a vacation: the comparison is made in SQL. A past
    // date is not sent either, because the app words its cards by whether one is there.
    let user_rows = conn.query("SELECT CASE WHEN vacation_mode_until > now() THEN TO_CHAR(vacation_mode_until AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') END, phone_verified FROM users WHERE pocket_id_sub = $1", &[ParameterValue::Str(uid.clone())]).await?.collect().await?;
    let (vaca, phone) = if !user_rows.is_empty() { (match &user_rows[0][0] { DbValue::Str(s) if !s.is_empty() => Some(s.clone()), _ => None }, db_to_bool(&user_rows[0][1])) } else { (None, false) };
    let mut total_goals = 1; let mut goals_met = if walked { 1 } else { 0 };
    let (mut arabic_met, mut greek_met) = (false, false);
    let mut pace_rows: Vec<(String, i32, i32)> = Vec::new();
    for r in &lang_rows {
        let n = db_to_str(&r[0]);
        let (cur, tom, mult, done) = (db_to_i32(&r[1]), db_to_i32(&r[2]), db_to_f64(&r[3]), db_to_i32(&r[4]));
        let due = db_to_i32(&r[5]).max(0);
        // Task 000617: aggregate component verdicts honor the Beeminder due-today too.
        let (_, remaining, met) = effective_targets(cur, tom, mult, done, due);
        if n == "ARABIC" { total_goals += 1; arabic_met = met; if met { goals_met += 1; } }
        else if n == "GREEK" { total_goals += 1; greek_met = met; if met { goals_met += 1; } }
        pace_rows.push((n, remaining, due));
    }
    let walk_detail_rs = conn.query("SELECT distance_meters, step_count FROM walk_inferences WHERE user_id = $1 AND (start_time::TIMESTAMPTZ AT TIME ZONE 'America/New_York')::DATE = (CURRENT_TIMESTAMP AT TIME ZONE 'America/New_York')::DATE ORDER BY start_time DESC LIMIT 1", &[ParameterValue::Str(uid.clone())]).await?.collect().await?;
    let (today_distance_miles, today_steps) = if !walk_detail_rs.is_empty() {
        let dm: f64 = match &walk_detail_rs[0][0] {
            DbValue::Str(s) => s.parse().unwrap_or(0.0),
            DbValue::Floating64(f) => *f,
            _ => 0.0,
        };
        let st: i32 = match &walk_detail_rs[0][1] {
            DbValue::Str(s) => s.parse().unwrap_or(0),
            DbValue::Int32(i) => *i,
            DbValue::Int64(i) => *i as i32,
            _ => 0,
        };
        (dm * 0.000621371, st)
    } else {
        (0.0, 0)
    };

    let budget_rs = conn.query("SELECT remaining_budget FROM budget_tracking WHERE user_id = $1 LIMIT 1", &[ParameterValue::Str(uid.clone())]).await?.collect().await?;
    let budget_remaining = if !budget_rs.is_empty() { db_to_f64(&budget_rs[0][0]) } else { 0.0 };

    let full = if full {
        // Pulse (#346): every row for the user or for no user; pulse.rs picks one per role.
        let p_rows = conn.query("SELECT role, COALESCE(heartbeat::TEXT, ''), FLOOR(EXTRACT(EPOCH FROM now() - heartbeat) / 60)::BIGINT, last_status, (user_id IS NOT NULL) FROM scheduler_election WHERE user_id = $1 OR user_id IS NULL ORDER BY heartbeat DESC NULLS LAST", &[ParameterValue::Str(uid.clone())]).await?.collect().await?;
        let rows: Vec<pulse::Row> = p_rows.iter().map(|r| pulse::Row {
            role: db_to_str(&r[0]),
            own: db_to_bool(&r[4]),
            // A row with no heartbeat at all reads as long gone.
            minutes: gates::db_i64(&r[2]).unwrap_or(PULSE_NO_HEARTBEAT_MINUTES),
            last_seen: db_to_str(&r[1]),
            last_status: match &r[3] { DbValue::Str(s) if !s.is_empty() => Some(s.clone()), _ => None },
        }).collect();
        Some(FullStatus { modalities: pulse::modalities(&rows), claude_plan: claude_plan_for(&conn, &uid).await })
    } else { None };
    json_response(200, &build_aggregate(AggInput {
        walked, arabic_met, greek_met, goals_met, total_goals,
        budget_remaining, today_distance_miles, today_steps,
        vacation_mode_until: vaca, phone_verified: phone,
        // On both paths (#349): the phone's nag workers make the light call.
        pace: pace::pace_for_goals(&pace_rows, chrono::Utc::now()),
        full,
    }))
}

/// Minutes reported for a scheduler_election row whose heartbeat is NULL.
const PULSE_NO_HEARTBEAT_MINUTES: i64 = 9999;

/// The caller's Claude plan state from their newest claude_plan_usage_readings row (#344),
/// or None when there is no row, no table, or the row cannot be read. Never reads the
/// plaintext notes column. `now` is the database clock; the age is computed from it in Rust.
async fn claude_plan_for(conn: &Connection, uid: &str) -> Option<claude_plan::PlanStatus> {
    let iso = "'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"'";
    let sql = format!("SELECT plan, verified, windows::TEXT, source, TO_CHAR(observed_at AT TIME ZONE 'UTC', {iso}), TO_CHAR(now() AT TIME ZONE 'UTC', {iso}) FROM claude_plan_usage_readings WHERE user_id = $1 ORDER BY observed_at DESC LIMIT 1");
    let rows = conn.query(sql, &[ParameterValue::Str(uid.to_string())]).await.ok()?.collect().await.ok()?;
    let r = rows.first()?;
    let ts = |v: &DbValue| chrono::DateTime::parse_from_rfc3339(&db_to_str(v)).ok().map(|t| t.with_timezone(&chrono::Utc));
    let opt_str = |v: &DbValue| match v { DbValue::Str(s) => Some(s.clone()), _ => None };
    let reading = claude_plan::Reading {
        plan: opt_str(&r[0]),
        verified: match &r[1] { DbValue::Boolean(b) => Some(*b), _ => None },
        windows: claude_plan::parse_windows(&db_to_str(&r[2])),
        source: opt_str(&r[3]),
        observed_at: ts(&r[4])?,
    };
    let now = ts(&r[5])?;
    // In Rust, not SQL: observed_at may be from a clock a moment ahead of the database's.
    let age = claude_plan::age_minutes(now, reading.observed_at);
    Some(claude_plan::summarize(Some(&reading), now, Some(age)))
}

/// GET /claude-plan: the same object aggregate-status carries, for the bearer's user. With
/// no reading (or no table) it is the 'unknown, no reading recorded' state, not an error.
async fn handle_claude_plan_get(req: Request) -> anyhow::Result<Response<String>> {
    let uid = match extract_user_id(req.headers().get("authorization")).await { Some(id) => id, None => return Ok(text_response(401, "Unauthorized")?) };
    let conn = Connection::open(&db_url().await?).await?;
    let plan = match claude_plan_for(&conn, &uid).await {
        Some(p) => p,
        None => claude_plan::summarize(None, chrono::Utc::now(), None),
    };
    json_response(200, &plan)
}

fn clearance_days(mult: f64) -> Option<u32> {
    // Match review-pump lever config: multiplier -> clearance days
    // Multipliers are 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 10.0
    match (mult * 10.0).round() as u32 {
        10 => None,      // Maintenance: no debt clearing
        20 => Some(14),  // Steady
        30 => Some(10),  // Brisk
        40 => Some(7),   // Aggressive
        50 => Some(5),   // High Pressure
        60 => Some(3),   // Very High
        70 => Some(2),   // The Blitz
        100 => Some(1),  // System Overdrive
        _ => None,       // Unknown -> Maintenance
    }
}

fn calculate_targets(cur: i32, tom: i32, mult: f64, done: i32) -> (i32, f64, bool) {
    let rate = if mult > 0.0 { mult } else { 1.0 };
    let days = clearance_days(rate);
    
    let target = match days {
        None => tom,  // Maintenance: target = tomorrow_liability only
        Some(d) => tom + (cur / d as i32),
    };
    
    // Goal met logic matching review-pump:
    // - If no debt and no liability: vacuous success
    // - If target > 0 OR (debt > 0 AND multiplier > 1.0): done >= target
    // - Else (Maintenance with zero target): goal met only if no debt
    let goal_met = if cur == 0 && tom == 0 {
        true
    } else if target > 0 || (cur > 0 && rate > 1.0) {
        done >= target
    } else {
        cur == 0
    };
    
    (target, rate, goal_met)
}

// Task 000617 / v0.1.3: Beeminder due-today from the goal JSON's road. Python twin:
// services/beeminder_road.py — keep in lockstep. Timezone is hardcoded
// America/New_York (single-user system; operator ruling 2026-10-01).
fn road_value_today(fullroad: Option<&serde_json::Value>, daystamp: Option<i64>) -> Option<f64> {
    let day = daystamp?;
    let arr = fullroad?.as_array()?;
    let mut rows: Vec<(i64, Option<f64>, Option<f64>)> = Vec::new();
    for row in arr {
        let cells = match row.as_array() { Some(c) => c, None => continue };
        if cells.len() < 2 { continue; }
        let d = match &cells[0] {
            serde_json::Value::Number(n) => {
                if let Some(stamp) = n.as_i64() {
                    if stamp > 100_000_000 {
                        chrono::DateTime::from_timestamp(stamp, 0).map(|utc| {
                            let ny = utc.with_timezone(&chrono_tz::America::New_York);
                            ny.format("%Y%m%d").to_string().parse::<i64>().unwrap_or(stamp)
                        })
                    } else {
                        Some(stamp)
                    }
                } else {
                    None
                }
            }
            serde_json::Value::String(s) => {
                let cleaned = s.replace('-', "");
                if let Ok(stamp) = cleaned.parse::<i64>() {
                    if stamp > 100_000_000 {
                        chrono::DateTime::from_timestamp(stamp, 0).map(|utc| {
                            let ny = utc.with_timezone(&chrono_tz::America::New_York);
                            ny.format("%Y%m%d").to_string().parse::<i64>().unwrap_or(stamp)
                        })
                    } else {
                        Some(stamp)
                    }
                } else {
                    None
                }
            }
            _ => None,
        };
        let d = match d { Some(d) => d, None => continue };
        let v = cells[1].as_f64();
        let rate = cells.get(2).and_then(|c| c.as_f64());
        rows.push((d, v, rate));
    }
    if rows.is_empty() { return None; }
    rows.sort_by_key(|r| r.0);
    if day < rows[0].0 { return rows[0].1; }
    for (d, v, _rate) in &rows {
        if *d == day && v.is_some() { return *v; }
    }
    let to_date = |stamp: i64| chrono::NaiveDate::from_ymd_opt((stamp / 10000) as i32, ((stamp / 100) % 100) as u32, (stamp % 100) as u32);
    // Interpolate between bounding vertices
    for i in 0..rows.len().saturating_sub(1) {
        let (d0, v0, r0) = rows[i];
        let (d1, v1, r1) = rows[i + 1];
        if d0 <= day && day <= d1 {
            if let (Some(date0), Some(date1), Some(today_date)) = (to_date(d0), to_date(d1), to_date(day)) {
                if let (Some(r1), Some(v1)) = (r1, v1) {
                    let days_before_d1 = (date1 - today_date).num_days() as f64;
                    return Some(v1 - r1 * days_before_d1);
                }
                if let (Some(r0), Some(v0)) = (r0, v0) {
                    let days_after_d0 = (today_date - date0).num_days() as f64;
                    return Some(v0 + r0 * days_after_d0);
                }
                if let (Some(v0), Some(v1)) = (v0, v1) {
                    let total_days = (date1 - date0).num_days() as f64;
                    if total_days > 0.0 {
                        let frac = (today_date - date0).num_days() as f64 / total_days;
                        return Some(v0 + (v1 - v0) * frac);
                    }
                }
            }
        }
    }
    // Past the last row: roads continue at their final rate. Daystamps never
    // subtract linearly (20261001 - 20260930 == 71), so use real dates.
    let (last_day, last_val, last_rate) = rows[rows.len() - 1];
    if let (Some(rate), Some(last_val)) = (last_rate, last_val) {
        if let (Some(last_date), Some(today_date)) = (to_date(last_day), to_date(day)) {
            return Some(last_val + rate * (today_date - last_date).num_days() as f64);
        }
    }
    last_val
}

fn beeminder_due_today_value(yaw: Option<f64>, curval: f64, road_today: Option<f64>, safebuf: Option<i32>) -> i32 {
    if let Some(sb) = safebuf {
        if sb >= 1 {
            return 0;
        }
    }
    let (Some(road), Some(yaw)) = (road_today, yaw) else { return 0 };
    let raw = if yaw < 0.0 { curval - road } else { road - curval };
    if raw <= 0.0 { return 0; }
    // Ceil fractional demands: flooring would leave a do-less datapoint above the road.
    (raw - 1e-9).ceil() as i32
}

// Task 000617 constructive interference (Python twin: services/beeminder_road.py
// combine_pump_and_due). Beeminder due is already net of cards done (curval falls
// with each sync), so combine at the REMAINING level; the goal is met only when
// the pump is satisfied AND the Beeminder derailing obligation is dispatched.
// Returns (quota, remaining, goal_met); quota = done + remaining stays stable as
// cards are completed.
fn effective_targets(cur: i32, tom: i32, mult: f64, done: i32, beeminder_due: i32) -> (i32, i32, bool) {
    let (pump_target, _, pump_met) = calculate_targets(cur, tom, mult, done);
    let pump_remaining = (pump_target - done).max(0);
    let due = beeminder_due.max(0);
    let remaining = pump_remaining.max(due);
    (done + remaining, remaining, pump_met && due == 0)
}

/// Whether a profile save carries the number already stored (decrypted), compared by its
/// digits: "+1 (585) 555-0100" and "+15855550100" are the same number. Ciphertexts differ
/// on every write, so only plaintexts can be compared.
fn same_phone_number(stored: Option<&str>, requested: &str) -> bool {
    let digits = |s: &str| s.chars().filter(|c| c.is_ascii_digit()).collect::<String>();
    match stored {
        None => false,
        Some(old) => {
            let (a, b) = (digits(old), digits(requested));
            if a.is_empty() && b.is_empty() { old.trim() == requested.trim() } else { a == b }
        }
    }
}

async fn handle_profile_post(req: Request) -> anyhow::Result<Response<String>> {
    let uid = match extract_user_id(req.headers().get("authorization")).await { Some(id) => id, None => return Ok(text_response(401, "Unauthorized")?) };
    let body = req.into_body().collect().await.map_err(|e| anyhow::anyhow!("Body: {:?}", e))?.to_bytes();
    #[derive(Deserialize)] struct ProfReq { phone_number: Option<String>, beeminder_user: Option<String>, latitude: Option<f64>, longitude: Option<f64>, vacation_mode: Option<bool>, vacation_mode_until: Option<String>, autonomous_sync_enabled: Option<bool>, notification_prefs: Option<serde_json::Value> }
    let pr: ProfReq = serde_json::from_slice(&body)?;
    // Checked before anything is saved, so a date nobody can read never half-saves a profile.
    let vacation_until = match pr.vacation_mode_until.as_deref().map(gates::parse_vacation_until) {
        Some(Err(())) => return status_json(400, "error", "Vacation date not understood; use YYYY-MM-DD"),
        Some(Ok(v)) => Some(v),
        None => None,
    };
    let db = match variables::get("db_url").await { Ok(v) if !v.is_empty() => v, _ => variables::get("neon_db_url").await? };
    let conn = Connection::open(&db).await?;
    if let Some(p) = &pr.phone_number {
        // Android's Save always sends the number. Only a different number un-verifies the
        // phone (and with it the cloud WhatsApp fallback) and drops a pending code.
        let rs = conn.query("SELECT phone_number_encrypted FROM users WHERE pocket_id_sub = $1", &[ParameterValue::Str(uid.clone())]).await?.collect().await?;
        let stored = match rs.first().map(|r| &r[0]) {
            Some(DbValue::Str(s)) if !s.is_empty() => decrypt_token(s).await.ok(),
            Some(DbValue::Str(_)) => Some(String::new()),
            _ => None,
        };
        if !same_phone_number(stored.as_deref(), p) {
            let enc = encrypt_token(p).await?;
            conn.execute("UPDATE users SET phone_number_encrypted = $1, phone_verified = FALSE WHERE pocket_id_sub = $2", &[ParameterValue::Str(enc), ParameterValue::Str(uid.clone())]).await?;
            // A pending code was sent to the old number; it must not verify the new one.
            conn.execute("DELETE FROM phone_verifications WHERE user_id = $1", &[ParameterValue::Str(uid.clone())]).await?;
        }
    }
    // The app sends "" for a box that never loaded. Storing it would break every Beeminder URL.
    if let Some(bu) = pr.beeminder_user.as_ref().filter(|b| !b.trim().is_empty()) { let enc = encrypt_token(bu).await?; conn.execute("UPDATE users SET beeminder_user_encrypted = $1 WHERE pocket_id_sub = $2", &[ParameterValue::Str(enc), ParameterValue::Str(uid.clone())]).await?; }
    if let Some(lat) = pr.latitude { conn.execute("UPDATE users SET location_lat = $1 WHERE pocket_id_sub = $2", &[ParameterValue::Floating64(lat), ParameterValue::Str(uid.clone())]).await?; }
    if let Some(lon) = pr.longitude { conn.execute("UPDATE users SET location_lon = $1 WHERE pocket_id_sub = $2", &[ParameterValue::Floating64(lon), ParameterValue::Str(uid.clone())]).await?; }
    if let Some(until) = vacation_until {
        // Epoch seconds: Spin's driver refuses a text parameter cast to TIMESTAMPTZ.
        let v = until.map(ParameterValue::Int64).unwrap_or(ParameterValue::DbNull);
        conn.execute("UPDATE users SET vacation_mode_until = to_timestamp($1::BIGINT) WHERE pocket_id_sub = $2", &[v, ParameterValue::Str(uid.clone())]).await?;
    } else if let Some(vac) = pr.vacation_mode { if !vac { conn.execute("UPDATE users SET vacation_mode_until = NULL WHERE pocket_id_sub = $1", &[ParameterValue::Str(uid.clone())]).await?; } else { conn.execute("UPDATE users SET vacation_mode_until = now() + interval '1 day' WHERE pocket_id_sub = $1", &[ParameterValue::Str(uid.clone())]).await?; } }
    if let Some(sync) = pr.autonomous_sync_enabled { conn.execute("UPDATE users SET autonomous_sync_enabled = $1 WHERE pocket_id_sub = $2", &[ParameterValue::Boolean(sync), ParameterValue::Str(uid.clone())]).await?; }
    if let Some(pref) = &pr.notification_prefs { conn.execute("UPDATE users SET notification_prefs = $1::JSONB WHERE pocket_id_sub = $2", &[ParameterValue::Str(serde_json::to_string(pref)?), ParameterValue::Str(uid.clone())]).await?; }
    json_response(200, &StatusResponse { status: "success".to_string(), message: "Profile updated".to_string() })
}

async fn handle_profile_get(req: Request) -> anyhow::Result<Response<String>> {
    let uid = match extract_user_id(req.headers().get("authorization")).await { Some(id) => id, None => return Ok(text_response(401, "Unauthorized")?) };
    let db = match variables::get("db_url").await { Ok(v) if !v.is_empty() => v, _ => variables::get("neon_db_url").await? };
    let conn = Connection::open(&db).await?;
    let rs = conn.query("SELECT phone_number_encrypted, beeminder_user_encrypted, location_lat, location_lon, TO_CHAR(vacation_mode_until AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'), autonomous_sync_enabled FROM users WHERE pocket_id_sub = $1", &[ParameterValue::Str(uid.clone())]).await?.collect().await?;
    if rs.is_empty() { return Ok(text_response(404, "User not found")?); }
    #[derive(Serialize)] struct ProfResp { phone_number: Option<String>, beeminder_user: Option<String>, latitude: Option<f64>, longitude: Option<f64>, vacation_mode_until: Option<String>, autonomous_sync_enabled: bool }
    let r = &rs[0];
    let p = match &r[0] { DbValue::Str(s) if !s.is_empty() => decrypt_token(s).await.ok(), _ => None };
    let bu = match &r[1] { DbValue::Str(s) if !s.is_empty() => decrypt_token(s).await.ok(), _ => None };
    json_response(200, &ProfResp { phone_number: p, beeminder_user: bu, latitude: match &r[2] { DbValue::Floating64(f) => Some(*f), _ => None }, longitude: match &r[3] { DbValue::Floating64(f) => Some(*f), _ => None }, vacation_mode_until: match &r[4] { DbValue::Str(s) if !s.is_empty() => Some(s.clone()), _ => None }, autonomous_sync_enabled: match &r[5] { DbValue::Boolean(b) => *b, _ => false } })
}

async fn handle_cloud_sync(req: Request) -> anyhow::Result<Response<String>> {
    let uid = match extract_user_id(req.headers().get("authorization")).await { Some(id) => id, None => return Ok(text_response(401, "Unauthorized")?) };
    let db = match variables::get("db_url").await { Ok(v) if !v.is_empty() => v, _ => variables::get("neon_db_url").await? };
    if run_clozemaster_scraper(&db, &uid).await.is_err() {
        // `detail` is what the web dashboard shows. Never the error text itself.
        let text = "The sync did not finish; the last known numbers were kept";
        return json_response(502, &serde_json::json!({"status": "error", "message": text, "detail": text}));
    }
    json_response(200, &StatusResponse { status: "success".to_string(), message: "Sync complete".to_string() })
}

/// `dry_run` promises that GET /internal/trigger-reminders?dry_run=1 sends and writes
/// nothing. v0.2 had no such field and ignored the query, so verify_spin_deploy.sh sends
/// no keyed request to a service that does not make the promise.
#[derive(Serialize)] struct VersionResp { version: String, cloud_provider: String, dry_run: bool }

/// What is deployed. Public on purpose: it carries nothing secret, and it lets a deploy be
/// confirmed from outside without a user token or platform logs.
fn version_info(cloud_provider: &str) -> VersionResp {
    VersionResp { version: env!("CARGO_PKG_VERSION").to_string(), cloud_provider: cloud_provider.to_string(), dry_run: true }
}

async fn handle_health_get(req: Request) -> anyhow::Result<Response<String>> {
    let uid = match extract_user_id(req.headers().get("authorization")).await { Some(id) => id, None => return Ok(text_response(401, "Unauthorized")?) };
    let db = match variables::get("db_url").await { Ok(v) if !v.is_empty() => v, _ => variables::get("neon_db_url").await? };
    let conn = Connection::open(&db).await?;
    // Writes no pulse row (#346): only a cron run stamps the cloud role, so an offline
    // AKAMAI FUNCTIONS card means the cron stopped, not that nobody opened a dashboard.
    #[derive(Serialize)] struct HealthResp { status: String, home_server_active: bool, leader_pid: String, last_seen: String }
    let mut active = false; let mut pid = "none".to_string(); let mut last = "never".to_string();
    let fresh_sql = format!("SELECT (heartbeat > CURRENT_TIMESTAMP - INTERVAL '{} minutes') as is_fresh, heartbeat::TEXT, process_id FROM scheduler_election WHERE user_id = $1 AND role = 'leader'", pulse::HOME_SERVER_FRESH_MINUTES);
    let rs = conn.query(fresh_sql, &[ParameterValue::Str(uid)]).await?.collect().await?;
    if !rs.is_empty() { active = match &rs[0][0] { DbValue::Boolean(b) => *b, _ => false }; last = match &rs[0][1] { DbValue::Str(s) => s.clone(), _ => "unknown".to_string() }; pid = match &rs[0][2] { DbValue::Str(s) => s.clone(), _ => "unknown".to_string() }; }
    json_response(200, &HealthResp { status: "ok".to_string(), home_server_active: active, leader_pid: pid, last_seen: last })
}

async fn handle_heartbeat_post(req: Request) -> anyhow::Result<Response<String>> {
    let uid = match extract_user_id(req.headers().get("authorization")).await { Some(id) => id, None => return Ok(text_response(401, "Unauthorized")?) };
    let body = req.into_body().collect().await.map_err(|e| anyhow::anyhow!("Body: {:?}", e))?.to_bytes();
    let b: serde_json::Value = serde_json::from_slice(&body)?;
    let pid = b.get("process_id").and_then(|v| v.as_str()).unwrap_or("unknown");
    let role = b.get("role").and_then(|v| v.as_str()).unwrap_or("leader");
    let db = match variables::get("db_url").await { Ok(v) if !v.is_empty() => v, _ => variables::get("neon_db_url").await? };
    let conn = Connection::open(&db).await?;
    conn.execute("INSERT INTO scheduler_election (user_id, role, process_id, heartbeat) VALUES ($1, $2, $3, CURRENT_TIMESTAMP) ON CONFLICT (user_id, role) DO UPDATE SET heartbeat = EXCLUDED.heartbeat, process_id = EXCLUDED.process_id", &[ParameterValue::Str(uid.clone()), ParameterValue::Str(role.to_string()), ParameterValue::Str(pid.to_string())]).await?;
    // #363: the phone reports whether its nags can be seen. Best-effort, so a database
    // without migrate_v10 still answers the heartbeat.
    // #395: what the client's last run did, for the system pulse. Only when the body
    // carries a status, so the dashboard's own heartbeat leaves the worker's alone.
    if let Some((status, error)) = events::heartbeat_status(&b) {
        let err = match error { Some(e) => ParameterValue::Str(e), None => ParameterValue::DbNull };
        let _ = conn.execute("UPDATE scheduler_election SET last_status = $1, last_error = $2 WHERE user_id = $3 AND role = $4", &[ParameterValue::Str(status), err, ParameterValue::Str(uid.clone()), ParameterValue::Str(role.to_string())]).await;
    }
    if let Some(enabled) = events::heartbeat_notifications_enabled(&b) {
        let _ = conn.execute("UPDATE users SET notifications_enabled = $1, notifications_checked_at = now() WHERE pocket_id_sub = $2", &[ParameterValue::Boolean(enabled), ParameterValue::Str(uid)]).await;
    }
    json_response(200, &StatusResponse { status: "success".to_string(), message: "Heartbeat received".to_string() })
}

// Task 588 Android hook: the app asks for a Helix balance sync; the laptop leader
// polls helix_balance_requests and runs the read+chart (the walk-sync pattern).
async fn handle_helix_balance_request_post(req: Request) -> anyhow::Result<Response<String>> {
    let uid = match extract_user_id(req.headers().get("authorization")).await { Some(id) => id, None => return Ok(text_response(401, "Unauthorized")?) };
    let db = match variables::get("db_url").await { Ok(v) if !v.is_empty() => v, _ => variables::get("neon_db_url").await? };
    let conn = Connection::open(&db).await?;
    conn.execute("INSERT INTO helix_balance_requests (user_id, requested_at) VALUES ($1, CURRENT_TIMESTAMP) ON CONFLICT (user_id) DO UPDATE SET requested_at = CURRENT_TIMESTAMP", &[ParameterValue::Str(uid.clone())]).await?;
    // Edge-primary sync (Android+edge = the always-on server); the laptop leader
    // job is the fallback, so a failure here must leave the request queued.
    let (synced, pushed, wallet_error) = sync_helix_balance_inline(&uid, &conn).await;
    if synced {
        let _ = conn.execute("UPDATE helix_balance_requests SET processed_at = CURRENT_TIMESTAMP WHERE user_id = $1", &[ParameterValue::Str(uid.clone())]).await;
    }
    // Newest ok reading for app display + E2E confirmation; TEXT projection avoids timestamp DbValue parsing.
    let rs = conn.query("SELECT COALESCE(balance::TEXT, ''), TO_CHAR(ts AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') FROM helix_balance_log WHERE user_id = $1 AND fetch_status = 'ok' ORDER BY ts DESC LIMIT 1", &[ParameterValue::Str(uid.clone())]).await?.collect().await?;
    let (last_balance, last_ts) = if rs.is_empty() { (None, None) } else {
        let b = match &rs[0][0] { DbValue::Str(s) if !s.is_empty() => Some(s.clone()), _ => None };
        let t = match &rs[0][1] { DbValue::Str(s) => Some(s.clone()), _ => None };
        (b, t)
    };
    // burned_today against the newest reading, from yesterday's last reading (Python twin's rule).
    let (burned_today, inflow) = match last_balance.as_deref().and_then(|b| b.parse::<f64>().ok()) {
        Some(cur) => helix_burned_today(fetch_helix_start_of_day(&uid, &helix_daystamp(), &conn).await, cur),
        None => (None, false),
    };
    #[derive(Serialize)] struct HelixBalanceRequestResp { status: String, requested: bool, last_balance: Option<String>, last_reading_ts: Option<String>, burned_today: Option<f64>, inflow: bool, pushed: bool, synced: bool, wallet_error: Option<String> }
    json_response(200, &HelixBalanceRequestResp { status: "success".to_string(), requested: true, last_balance, last_reading_ts: last_ts, burned_today, inflow, pushed, synced, wallet_error })
}

// ---- Edge-primary Helix balance sync (task 588) ----------------------------
// Mirrors scripts/helix_balance_scraper.py exactly: straight copy, change-gated
// (R3), failures logged and NEVER pushed as $0, requestid scheme shared with the
// Python twin so a racing leader run dedupes at Beeminder (422 = already in).
fn helix_daystamp() -> String {
    match "US/Eastern".parse::<chrono_tz::Tz>() { Ok(tz) => chrono::Utc::now().with_timezone(&tz).format("%Y-%m-%d").to_string(), Err(_) => chrono::Utc::now().format("%Y-%m-%d").to_string() }
}

/// burned_today's baseline: the newest ok reading before today, else today's first.
/// Twin of scripts/helix_balance_scraper.py::_fetch_start_of_day_balance. Taking
/// today's first reading lost the spend between the syncs either side of midnight
/// ($1.30 of a real $2.07 on 2026-12-09).
fn helix_start_of_day(last_before_today: Option<f64>, first_today: Option<f64>) -> Option<f64> {
    last_before_today.or(first_today)
}

/// (burned_today, inflow), rounded to 4 places like compute_scalars: a rise is a
/// top-up landing, flagged and never counted as negative spend.
fn helix_burned_today(start_of_day: Option<f64>, current: f64) -> (Option<f64>, bool) {
    match start_of_day {
        None => (None, false),
        Some(sod) if sod < current => (Some(0.0), true),
        Some(sod) => (Some(((sod - current) * 10000.0).round() / 10000.0), false),
    }
}

async fn fetch_helix_start_of_day(uid: &str, day: &str, conn: &Connection) -> Option<f64> {
    let one = |sql: &'static str| async move {
        let rs = conn.query(sql, &[ParameterValue::Str(uid.to_string()), ParameterValue::Str(day.to_string())]).await.ok()?.collect().await.ok()?;
        rs.first().and_then(|r| match &r[0] { DbValue::Str(s) => s.parse::<f64>().ok(), _ => None })
    };
    let before = one("SELECT balance::TEXT FROM helix_balance_log WHERE user_id = $1 AND fetch_status = 'ok' AND day < $2 ORDER BY ts DESC LIMIT 1").await;
    let first = if before.is_some() { None } else {
        one("SELECT balance::TEXT FROM helix_balance_log WHERE user_id = $1 AND fetch_status = 'ok' AND day = $2 ORDER BY ts ASC LIMIT 1").await
    };
    helix_start_of_day(before, first)
}

async fn fetch_helix_wallet(base: &str, token: &str) -> Result<f64, String> {
    // Mirror scripts/helix_billing.py's proven header set EXACTLY (M1 observation card):
    // Cloudflare in front of app.helix.ml 403/1010'd the bare spin client; the lever UA
    // + Accept + org_id param are what the door-trace pinned as Cloudflare-safe.
    // Every failure mode returns a typed reason (persisted to last_error, R6-adjacent).
    let org = { let o = variables::get("helix_billing_org_id").await.unwrap_or_default(); if o.is_empty() { "mecris".to_string() } else { o } };
    let req = match Request::builder().method(Method::GET).uri(format!("{}/api/v1/wallet?org_id={}", base, org)).header("authorization", format!("Bearer {}", token)).header("accept", "application/json").header("user-agent", "helix-billing-lever/1.0 (Mecris; task-588)").body(String::new()) { Ok(r) => r, Err(e) => return Err(format!("build: {e:?}")) };
    let res = match spin_sdk::http::send(req).await { Ok(r) => r, Err(e) => return Err(format!("send: {e:?}")) };
    let code = res.status().as_u16();
    let bytes = match res.into_body().collect().await { Ok(b) => b.to_bytes(), Err(e) => return Err(format!("body: {e:?}")) };
    let snip: String = String::from_utf8_lossy(&bytes.to_vec()).chars().take(200).collect();
    if !(200..300).contains(&code) { return Err(format!("status {code}: {snip}")); }
    let v: serde_json::Value = match serde_json::from_slice(&bytes.to_vec()) { Ok(v) => v, Err(e) => return Err(format!("json: {e}: {snip}")) };
    match v.get("balance").and_then(|b| b.as_f64()) { Some(b) => Ok(b), None => Err(format!("no balance key: {snip}")) }
}

/// (synced, pushed): synced=false + queued request means the laptop leader
/// fallback owns this user (token not provisioned, edge decrypt failed).
/// (synced, pushed, reason): every failure path persists its reason (last_error)
/// beside the failed row; synced=false keeps the request queued for the leader.
async fn log_helix_failure(uid: &str, conn: &Connection, reason: &str) {
    let day = helix_daystamp();
    let _ = conn.execute("INSERT INTO helix_balance_log (user_id, day, balance, delta, source, fetch_status, inflow, last_error) VALUES ($1, $2, NULL, NULL, 'api', 'failed', false, $3)", &[ParameterValue::Str(uid.to_string()), ParameterValue::Str(day), ParameterValue::Str(reason.to_string())]).await;
}

async fn sync_helix_balance_inline(uid: &str, conn: &Connection) -> (bool, bool, Option<String>) {
    let trs = match conn.query("SELECT helix_api_token_encrypted FROM users WHERE pocket_id_sub = $1", &[ParameterValue::Str(uid.to_string())]).await { Ok(q) => q.collect().await.unwrap_or_default(), Err(e) => { log_helix_failure(uid, conn, &format!("users query: {e:?}")).await; return (false, false, Some(format!("users query: {e:?}"))) } };
    let enc = match trs.first().map(|r| &r[0]) { Some(DbValue::Str(s)) if !s.is_empty() => s.clone(), _ => { log_helix_failure(uid, conn, "no provisioned token (queued for leader)").await; return (false, false, Some("no provisioned token".to_string())) } };
    let token = match decrypt_token(&enc).await { Ok(t) => t, Err(e) => { log_helix_failure(uid, conn, &format!("decrypt: {e:?}")).await; return (false, false, Some(format!("decrypt: {e:?}"))) } };
    let base = { let b = variables::get("helix_api_base_url").await.unwrap_or_default(); if b.is_empty() { "https://app.helix.ml".to_string() } else { b } };
    let day = helix_daystamp();
    let bal: f64 = match fetch_helix_wallet(&base, &token).await {
        Ok(b) => b,
        Err(e) => {
            // Unknown is never $0: log the failure with its reason, push nothing (R2/pulse R6).
            let _ = conn.execute("INSERT INTO helix_balance_log (user_id, day, balance, delta, source, fetch_status, inflow, last_error) VALUES ($1, $2, NULL, NULL, 'api', 'failed', false, $3)", &[ParameterValue::Str(uid.to_string()), ParameterValue::Str(day), ParameterValue::Str(e.clone())]).await;
            return (false, false, Some(e));
        }
    };
    let prs = match conn.query("SELECT balance::TEXT FROM helix_balance_log WHERE user_id = $1 AND fetch_status = 'ok' ORDER BY ts DESC LIMIT 1", &[ParameterValue::Str(uid.to_string())]).await { Ok(q) => q.collect().await.unwrap_or_default(), Err(_) => Vec::new() };
    let prev: Option<f64> = prs.first().and_then(|r| match &r[0] { DbValue::Str(s) => s.parse().ok(), _ => None });
    // R3 gate anchor: newest NON-NULL pushed_value ANYWHERE in history, not the
    // newest ok row — silent laps log ok rows with pushed_value NULL, so
    // anchoring there oscillates push/silent/push (v0.1.0 overnight duplicate
    // datapoints; Python twin fixed in lockstep).
    let lps = match conn.query("SELECT pushed_value::TEXT FROM helix_balance_log WHERE user_id = $1 AND pushed_value IS NOT NULL ORDER BY ts DESC LIMIT 1", &[ParameterValue::Str(uid.to_string())]).await { Ok(q) => q.collect().await.unwrap_or_default(), Err(_) => Vec::new() };
    let last_pushed: Option<f64> = lps.first().and_then(|r| match &r[0] { DbValue::Str(s) => s.parse().ok(), _ => None });
    let delta = prev.map(|p| bal - p);
    let inflow = delta.map(|d| d > 0.0).unwrap_or(false);
    // ParameterValue has no Null variant in spin-sdk 6: two INSERT shapes (delta omitted on first reading).
    let ins = match delta {
        Some(d) => conn.execute("INSERT INTO helix_balance_log (user_id, day, balance, delta, source, fetch_status, inflow) VALUES ($1, $2, $3::FLOAT8::NUMERIC, $4::FLOAT8::NUMERIC, 'api', 'ok', $5)", &[ParameterValue::Str(uid.to_string()), ParameterValue::Str(day.clone()), ParameterValue::Floating64(bal), ParameterValue::Floating64(d), ParameterValue::Boolean(inflow)]).await,
        None => conn.execute("INSERT INTO helix_balance_log (user_id, day, balance, source, fetch_status, inflow) VALUES ($1, $2, $3::FLOAT8::NUMERIC, 'api', 'ok', $4)", &[ParameterValue::Str(uid.to_string()), ParameterValue::Str(day.clone()), ParameterValue::Floating64(bal), ParameterValue::Boolean(inflow)]).await,
    };
    let _ = ins;
    let value = (bal * 100.0).round() / 100.0;
    if last_pushed.map(|lp| (lp - value).abs() < 0.005).unwrap_or(false) { return (true, false, None); } // R3: unchanged = silence
    let hhmm = chrono::Utc::now().format("%H%M").to_string();
    let rid = format!("helix-balance-{}T{}", day, hhmm);
    let comment = format!("Helix balance ${:.2} (source=api)", value);
    match push_to_beeminder_idempotent(uid, "helix-ml", value, &comment, &rid, conn).await {
        Ok(_) => {
            let _ = conn.execute("UPDATE helix_balance_log SET pushed_value = $2::FLOAT8::NUMERIC WHERE user_id = $1 AND ts = (SELECT MAX(ts) FROM helix_balance_log WHERE user_id = $1 AND fetch_status = 'ok')", &[ParameterValue::Str(uid.to_string()), ParameterValue::Floating64(value)]).await;
            (true, true, None)
        }
        Err(e) => {
            let reason = format!("push: {e:?}");
            let _ = conn.execute("UPDATE helix_balance_log SET last_error = $2 WHERE user_id = $1 AND ts = (SELECT MAX(ts) FROM helix_balance_log WHERE user_id = $1 AND fetch_status = 'ok')", &[ParameterValue::Str(uid.to_string()), ParameterValue::Str(reason.clone())]).await;
            (true, false, Some(reason))
        }
    }
}

async fn handle_multiplier_post(req: Request) -> anyhow::Result<Response<String>> {
    let uid = match extract_user_id(req.headers().get("authorization")).await { Some(id) => id, None => return Ok(text_response(401, "Unauthorized")?) };
    let body = req.into_body().collect().await.map_err(|e| anyhow::anyhow!("Body: {:?}", e))?.to_bytes();
    #[derive(Deserialize)] struct MultReq { name: String, multiplier: f64 }
    let data: MultReq = serde_json::from_slice(&body)?;
    let db = match variables::get("db_url").await { Ok(v) if !v.is_empty() => v, _ => variables::get("neon_db_url").await? };
    let conn = Connection::open(&db).await?;
    match conn.execute("UPDATE language_stats SET pump_multiplier = $1::FLOAT8::NUMERIC WHERE user_id = $2 AND language_name = $3", &[ParameterValue::Floating64(data.multiplier), ParameterValue::Str(uid), ParameterValue::Str(data.name.to_uppercase())]).await {
        Ok(_) => Ok(text_response(200, "Multiplier updated")?),
        Err(e) => json_response(500, &StatusResponse { status: "error".to_string(), message: format!("DB: {}", e) })
    }
}

async fn handle_languages_get(req: Request) -> anyhow::Result<Response<String>> {
    let uid = match extract_user_id(req.headers().get("authorization")).await { Some(id) => id, None => return Ok(text_response(401, "Unauthorized")?) };
    let db = match variables::get("db_url").await { Ok(v) if !v.is_empty() => v, _ => variables::get("neon_db_url").await? };
    let conn = Connection::open(&db).await?;
    let rs = conn.query("SELECT language_name, current_reviews, tomorrow_reviews, next_7_days_reviews, daily_rate::FLOAT8, safebuf, derail_risk, pump_multiplier::FLOAT8, beeminder_slug, daily_completions, beeminder_due_today FROM language_stats WHERE user_id = $1 ORDER BY (beeminder_slug != '' AND beeminder_slug IS NOT NULL) DESC, language_name ASC", &[ParameterValue::Str(uid)]).await?.collect().await?;
    #[derive(Serialize)] struct LangStat { name: String, current: i32, tomorrow: i32, next_7_days: i32, daily_rate: f64, safebuf: i32, derail_risk: String, pump_multiplier: Option<f64>, daily_completions: i32, goal_met: bool, absolute_target: i32, has_goal: bool, target_flow_rate: Option<f64>, outstanding_debt: Option<i32>, beeminder_due_today: i32 }
    let mut langs = Vec::new();
    for r in &rs {
        let name = db_to_str(&r[0]);
        let cur = db_to_i32(&r[1]);
        let tom = db_to_i32(&r[2]);
        let n7 = db_to_i32(&r[3]);
        let rate = db_to_f64(&r[4]);
        let sb = db_to_i32(&r[5]);   // safebuf: days of buffer (negative = deficit)
        let risk = db_to_str(&r[6]);
        let mult = if let DbValue::Floating64(f) = r[7] { Some(f) } else { None };
        let slug = db_to_str(&r[8]);
        let done = db_to_i32(&r[9]);
        let beeminder_due = db_to_i32(&r[10]).max(0);
        
        // Task 000617: effective quota/remaining = max(pump remaining, Beeminder due);
        // goal not met while a Beeminder derailing obligation stands. Languages without
        // a Beeminder slug always have due 0, so their pump-only behavior is unchanged.
        let (effective_quota, remaining, goal_met) = effective_targets(cur, tom, mult.unwrap_or(1.0), done, beeminder_due);
        let has_goal = !slug.is_empty();
        
        langs.push(LangStat { name, current: cur, tomorrow: tom, next_7_days: n7, daily_rate: rate, safebuf: sb, derail_risk: risk, pump_multiplier: mult, daily_completions: done, goal_met, absolute_target: effective_quota, has_goal, target_flow_rate: Some(remaining as f64), outstanding_debt: Some(cur), beeminder_due_today: beeminder_due });
    }
    #[derive(Serialize)] struct LangResp { languages: Vec<LangStat> }
    json_response(200, &LangResp { languages: langs })
}

async fn handle_budget_get(req: Request) -> anyhow::Result<Response<String>> {
    let uid = match extract_user_id(req.headers().get("authorization")).await { Some(id) => id, None => return Ok(text_response(401, "Unauthorized")?) };
    let db = match variables::get("db_url").await { Ok(v) if !v.is_empty() => v, _ => variables::get("neon_db_url").await? };
    let conn = Connection::open(&db).await?;
    let rs = conn.query("SELECT remaining_budget FROM budget_tracking WHERE user_id = $1 LIMIT 1", &[ParameterValue::Str(uid)]).await?.collect().await?;
    let budget = if rs.is_empty() { 0.0 } else { db_to_f64(&rs[0][0]) };
    #[derive(Serialize)] struct BudgetResp { remaining_budget: f64 }
    json_response(200, &BudgetResp { remaining_budget: budget })
}

async fn handle_walks_post(req: Request) -> anyhow::Result<Response<String>> {
    let uid = match extract_user_id(req.headers().get("authorization")).await { Some(id) => id, None => return Ok(text_response(401, "Unauthorized")?) };
    let body = req.into_body().collect().await.map_err(|e| anyhow::anyhow!("Body: {:?}", e))?.to_bytes();
    #[derive(Deserialize)] struct WalkSum { start_time: String, end_time: String, step_count: i32, distance_meters: f64, distance_source: String, confidence_score: f64, gps_route_points: i32 }
    let walk: WalkSum = serde_json::from_slice(&body)?;
    let db = match variables::get("db_url").await { Ok(v) if !v.is_empty() => v, _ => variables::get("neon_db_url").await? };
    let conn = Connection::open(&db).await?;
    let _ = conn.execute("INSERT INTO users (pocket_id_sub, beeminder_token_encrypted, beeminder_goal) VALUES ($1, '', 'bike') ON CONFLICT DO NOTHING", &[ParameterValue::Str(uid.clone())]).await;
    let prev = conn.query("SELECT distance_meters FROM walk_inferences WHERE user_id = $1 AND start_time = $2", &[ParameterValue::Str(uid.clone()), ParameterValue::Str(walk.start_time.clone())]).await?.collect().await?;
    let prev_dist: f64 = if !prev.is_empty() { match &prev[0][0] { DbValue::Str(s) => s.parse().unwrap_or(0.0), _ => 0.0 } } else { 0.0 };
    let delta = walk.distance_meters - prev_dist;
    let goal_rs = conn.query("SELECT beeminder_goal FROM users WHERE pocket_id_sub = $1", &[ParameterValue::Str(uid.clone())]).await?.collect().await?;
    // Push first. The stored distance is what the next upload is compared with, so it only
    // moves once Beeminder has the walk: after a failed push the phone's retry still counts.
    let mut push_failed = false;
    if !goal_rs.is_empty() && delta > 200.0 {
        let goal = match &goal_rs[0][0] { DbValue::Str(s) if !s.is_empty() => s.clone(), _ => "bike".to_string() };
        let miles = ((walk.distance_meters / 1609.34) * 1000.0).round() / 1000.0;
        let requestid = format!("{}-{}-{}-{}", uid, goal, walk.start_time, walk.distance_meters);
        push_failed = push_to_beeminder_idempotent(&uid, &goal, miles, "Synced via Spin (Cumulative)", &requestid, &conn).await == Err(PushError::Retry);
    }
    let stored_distance = if push_failed { prev_dist } else { walk.distance_meters };
    conn.execute("INSERT INTO walk_inferences (user_id, start_time, end_time, step_count, distance_meters, distance_source, confidence_score, gps_route_points) VALUES ($1, $2, $3, $4, $5, $6, $7, $8) ON CONFLICT (user_id, start_time) DO UPDATE SET end_time = EXCLUDED.end_time, step_count = EXCLUDED.step_count, distance_meters = EXCLUDED.distance_meters, distance_source = EXCLUDED.distance_source, confidence_score = EXCLUDED.confidence_score, gps_route_points = EXCLUDED.gps_route_points", &[ParameterValue::Str(uid.clone()), ParameterValue::Str(walk.start_time.clone()), ParameterValue::Str(walk.end_time.clone()), ParameterValue::Str(walk.step_count.to_string()), ParameterValue::Str(stored_distance.to_string()), ParameterValue::Str(walk.distance_source.clone()), ParameterValue::Str(walk.confidence_score.to_string()), ParameterValue::Str(walk.gps_route_points.to_string())]).await?;
    if push_failed { return status_json(502, "error", "Beeminder did not take the walk; it will be sent again"); }
    json_response(201, &StatusResponse { status: "success".to_string(), message: "Walk ingested".to_string() })
}

/// One user's dry-run line: what each gate saw and decided. Names the user by
/// familiar_id only, never by phone number or OIDC subject.
#[derive(Serialize)]
struct DryRunUser {
    familiar_id: Option<String>,
    ny_time: String,
    steps: i64,
    minutes_since_last_nag: Option<i64>,
    nags_today: i64,
    phone_heartbeat_minutes: Option<i64>,
    verdict: &'static str,
    reason: &'static str,
    variables: BTreeMap<String, String>,
}

#[derive(Serialize, Default)]
struct TriggerResp {
    sent: u32,
    failed: u32,
    stood_down: u32,
    /// Reason code (gates::Reason, or "error") to number of users.
    reasons: BTreeMap<&'static str, u32>,
    dry_run: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    users: Option<Vec<DryRunUser>>,
}

struct TwilioCfg { sid: String, tok: String, from: String, template: String }

/// Twilio secrets, loaded only once a send is actually due. Errors are fixed PII-free codes.
async fn load_twilio_cfg() -> Result<TwilioCfg, &'static str> {
    let sid = variables::get("twilio_account_sid").await.unwrap_or_default();
    let enc = variables::get("twilio_auth_token_encrypted").await.unwrap_or_default();
    if sid.trim().is_empty() || enc.trim().is_empty() { return Err("twilio_not_configured"); }
    let tok = decrypt_token(&enc).await.map_err(|_| "twilio_not_configured")?;
    let from = variables::get("twilio_whatsapp_from").await.unwrap_or_default();
    let template = variables::get("twilio_status_template_sid").await.unwrap_or_default();
    Ok(TwilioCfg { sid, tok, from, template })
}

/// Every gate input for one user, ages and counts computed in SQL as BIGINT
/// (FLOOR(EXTRACT(EPOCH ...) / 60)::BIGINT, COUNT(*)). Nothing is parsed from timestamp text.
async fn load_gate_inputs(conn: &Connection, uid: &str, now: chrono::DateTime<chrono::Utc>, standdown_minutes: i64) -> anyhow::Result<gates::GateInputs> {
    let ny_today = "(now() AT TIME ZONE 'America/New_York')::DATE";
    let sql = format!(
        "SELECT COALESCE(u.phone_verified, FALSE), COALESCE(u.vacation_mode_until > now(), FALSE), COALESCE(u.notification_prefs::TEXT, '{{}}'), \
         (SELECT COALESCE(MAX(FLOOR(CAST(w.step_count AS NUMERIC))), 0)::BIGINT FROM walk_inferences w WHERE w.user_id = u.pocket_id_sub AND (w.start_time::TIMESTAMPTZ AT TIME ZONE 'America/New_York')::DATE = {ny_today}), \
         (SELECT FLOOR(EXTRACT(EPOCH FROM now() - MAX(s.heartbeat)) / 60)::BIGINT FROM scheduler_election s WHERE s.user_id = u.pocket_id_sub AND s.role = 'android_client'), \
         (SELECT FLOOR(EXTRACT(EPOCH FROM now() - MAX(m.sent_at)) / 60)::BIGINT FROM message_log m WHERE m.user_id = u.pocket_id_sub AND {damping}), \
         (SELECT COUNT(*) FROM message_log m WHERE m.user_id = u.pocket_id_sub AND {cap} AND (m.sent_at AT TIME ZONE 'America/New_York')::DATE = {ny_today}) \
         FROM users u WHERE u.pocket_id_sub = $1",
        damping = gates::DAMPING_ROWS_SQL, cap = gates::CAP_ROWS_SQL);
    let rs = conn.query(sql, &[ParameterValue::Str(uid.to_string())]).await?.collect().await?;
    let r = rs.first().ok_or_else(|| anyhow::anyhow!("user row vanished"))?;
    Ok(gates::GateInputs {
        now,
        prefs: gates::Prefs::from_json(&db_to_str(&r[2])),
        phone_verified: db_to_bool(&r[0]),
        vacation_until_future: db_to_bool(&r[1]),
        steps_today: gates::db_i64(&r[3]).unwrap_or(0),
        phone_heartbeat_minutes: gates::db_i64(&r[4]),
        standdown_minutes,
        minutes_since_last_nag: gates::db_i64(&r[5]),
        nags_today: gates::db_i64(&r[6]).unwrap_or(0),
    })
}

/// One outbound message_log row, sent or failed, never with content. error_msg holds a
/// PII-free code, encrypted like the Python logger. Failed rows count toward the damping
/// and the daily cap, so a failing channel cannot retry-storm (#364). `date` is the
/// America/New_York date, as every other message_log writer stores it (the database
/// clock is GMT, so CURRENT_DATE would be tomorrow every evening).
/// A sent row also keeps Twilio's SID and initial delivery status (#363), so the status
/// callback can find it. Should that INSERT fail (a database without migrate_v10), the
/// row is written without them: a lost row would let the gates send again.
async fn log_outbound(conn: &Connection, uid: &str, ty: &str, result: &Result<events::SendReceipt, String>) {
    let (status, err) = match result {
        Ok(_) => ("sent", ParameterValue::DbNull),
        Err(e) => ("failed", match encrypt_token(&outcome::pii_free_error(e)).await { Ok(enc) => ParameterValue::Str(enc), Err(_) => ParameterValue::DbNull }),
    };
    let base = [ParameterValue::Str(uid.to_string()), ParameterValue::Str(ty.to_string()), ParameterValue::Str(status.to_string()), err];
    if let Ok(events::SendReceipt { sid: Some(sid), status: delivery }) = result {
        let mut params = base.to_vec();
        params.push(ParameterValue::Str(sid.clone()));
        params.push(ParameterValue::Str(delivery.to_string()));
        if conn.execute("INSERT INTO message_log (date, user_id, type, sent_at, status, channel, error_msg, message_sid, delivery_status, status_updated_at) VALUES ((now() AT TIME ZONE 'America/New_York')::DATE, $1, $2, CURRENT_TIMESTAMP, $3, 'whatsapp', $4, $5, $6, now())", params).await.is_ok() { return; }
    }
    let _ = conn.execute("INSERT INTO message_log (date, user_id, type, sent_at, status, channel, error_msg) VALUES ((now() AT TIME ZONE 'America/New_York')::DATE, $1, $2, CURRENT_TIMESTAMP, $3, 'whatsapp', $4)", &base).await;
}

/// The scheduler_election role this deployment reports as. Akamai is the only live cloud,
/// so an unset or unrecognised cloud_provider reports as akamai_functions; the 'unknown'
/// role is no longer written (#346).
fn cloud_role(provider: &str) -> &'static str {
    match provider { "fermyon" => "fermyon_cloud", _ => "akamai_functions" }
}

/// Upsert this user's cloud row after a cron job: heartbeat now, intent 'cron', this job's
/// segment merged into last_status beside the other job's, and a PII-free last_error.
/// Stand-downs go here, never to message_log (whose cooldown readers ignore status).
async fn record_cron_outcome(conn: &Connection, uid: &str, job: &str, text: &str, last_error: Option<&str>, at: &chrono::DateTime<chrono::Utc>) {
    let provider = variables::get("cloud_provider").await.unwrap_or_default();
    let role = cloud_role(&provider);
    let existing = match conn.query("SELECT last_status FROM scheduler_election WHERE user_id = $1 AND role = $2", &[ParameterValue::Str(uid.to_string()), ParameterValue::Str(role.to_string())]).await {
        Ok(q) => q.collect().await.unwrap_or_default(),
        Err(_) => Vec::new(),
    };
    let existing = existing.first().and_then(|r| match &r[0] { DbValue::Str(s) => Some(s.clone()), _ => None });
    let merged = outcome::merge_last_status(existing.as_deref(), &outcome::segment(job, at, text));
    let err = last_error.map(|e| ParameterValue::Str(e.to_string())).unwrap_or(ParameterValue::DbNull);
    let process = if provider.is_empty() { "cron".to_string() } else { provider.clone() };
    let _ = conn.execute("INSERT INTO scheduler_election (user_id, role, process_id, heartbeat, intent, last_status, last_error) VALUES ($1, $2, $3, CURRENT_TIMESTAMP, 'cron', $4, $5) ON CONFLICT (user_id, role) DO UPDATE SET heartbeat = EXCLUDED.heartbeat, process_id = EXCLUDED.process_id, intent = EXCLUDED.intent, last_status = EXCLUDED.last_status, last_error = EXCLUDED.last_error", &[ParameterValue::Str(uid.to_string()), ParameterValue::Str(role.to_string()), ParameterValue::Str(process), ParameterValue::Str(merged), err]).await;
}

/// Cloud walk reminders (cron key only). WhatsApp is the fallback channel: the gates in
/// gates.rs stand down while the phone is alive, damp across channels and cap per New York
/// day. `?dry_run=1` reports each user's inputs and verdict and sends and writes nothing.
async fn handle_trigger_reminders(req: Request) -> anyhow::Result<Response<String>> {
    let dry_run = is_dry_run(req.uri().query());
    let standdown = gates::standdown_minutes_from_var(&variables::get("reminder_standdown_minutes").await.unwrap_or_default());
    let conn = Connection::open(&db_url().await?).await?;
    let now = chrono::Utc::now();
    let rs = conn.query("SELECT pocket_id_sub, familiar_id, phone_number_encrypted FROM users WHERE phone_number_encrypted IS NOT NULL AND phone_number_encrypted <> '' AND autonomous_sync_enabled = true ORDER BY pocket_id_sub", &[]).await?.collect().await?;
    let vars = walk_reminder_variables(&gates::ny_time_label(&now));
    let mut resp = TriggerResp { dry_run, users: dry_run.then(Vec::new), ..Default::default() };
    let mut twilio: Option<Result<TwilioCfg, &'static str>> = None;
    for r in &rs {
        let DbValue::Str(uid) = &r[0] else { continue };
        let inputs = match load_gate_inputs(&conn, uid, now, standdown).await {
            Ok(i) => i,
            Err(_) => {
                resp.failed += 1;
                *resp.reasons.entry("error").or_default() += 1;
                if !dry_run { record_cron_outcome(&conn, uid, "reminders", &outcome::reminder_text(&ReminderOutcome::Error), Some("gate_query_failed"), &now).await; }
                continue;
            }
        };
        let reason = gates::decide(&inputs);
        *resp.reasons.entry(reason.code()).or_default() += 1;
        if let Some(list) = resp.users.as_mut() {
            list.push(DryRunUser {
                familiar_id: match &r[1] { DbValue::Str(s) if !s.is_empty() => Some(s.clone()), _ => None },
                ny_time: gates::ny_clock(&now),
                steps: inputs.steps_today,
                minutes_since_last_nag: inputs.minutes_since_last_nag,
                nags_today: inputs.nags_today,
                phone_heartbeat_minutes: inputs.phone_heartbeat_minutes,
                verdict: reason.verdict().code(),
                reason: reason.code(),
                variables: vars.iter().cloned().collect(),
            });
            if reason.verdict() == Verdict::StandDown { resp.stood_down += 1; }
            continue;
        }
        let gate = ReminderOutcome::Gate { reason, phone_minutes: inputs.phone_heartbeat_minutes, nag_minutes: inputs.minutes_since_last_nag, nags_today: inputs.nags_today, cap: inputs.prefs.max_per_day };
        let (out, err) = match reason.verdict() {
            Verdict::StandDown => { resp.stood_down += 1; (gate, None) }
            Verdict::Skip => (gate, None),
            Verdict::Send => {
                if twilio.is_none() { twilio = Some(load_twilio_cfg().await); }
                let result: Result<events::SendReceipt, String> = match twilio.as_ref() {
                    Some(Ok(cfg)) => match decrypt_token(&db_to_str(&r[2])).await {
                        Ok(ph) => send_twilio_whatsapp_template(&cfg.sid, &cfg.tok, &cfg.from, &ph, &cfg.template, &vars).await.map_err(|e| e.to_string()),
                        Err(_) => Err("phone_decrypt_failed".to_string()),
                    },
                    Some(Err(code)) => Err(code.to_string()),
                    None => Err("twilio_not_configured".to_string()),
                };
                log_outbound(&conn, uid, "walk_reminder", &result).await;
                match result {
                    Ok(_) => { resp.sent += 1; (ReminderOutcome::Sent, None) }
                    Err(e) => { resp.failed += 1; (ReminderOutcome::SendFailed, Some(outcome::pii_free_error(&e))) }
                }
            }
        };
        record_cron_outcome(&conn, uid, "reminders", &outcome::reminder_text(&out), err.as_deref(), &now).await;
    }
    json_response(200, &resp)
}

/// Cloud-owned periodic language sync (cron key only). Scrapes Clozemaster for each
/// consenting user whose language_stats are FAILOVER_FRESH_MINUTES old or older, else
/// stands down as 'fresh N m'. Every user's outcome lands in scheduler_election.
async fn handle_failover_sync(req: Request) -> anyhow::Result<Response<String>> {
    if is_dry_run(req.uri().query()) { return text_response(400, "failover-sync has no dry run"); }
    let db = db_url().await?;
    let conn = Connection::open(&db).await?;
    let now = chrono::Utc::now();
    let rs = conn.query("SELECT u.pocket_id_sub, (SELECT FLOOR(EXTRACT(EPOCH FROM now() - MAX(l.last_updated)) / 60)::BIGINT FROM language_stats l WHERE l.user_id = u.pocket_id_sub) FROM users u WHERE u.autonomous_sync_enabled = true ORDER BY u.pocket_id_sub", &[]).await?.collect().await?;
    #[derive(Serialize)] struct FailoverResp { status: &'static str, scraped: u32, failed: u32, fresh: u32 }
    let mut resp = FailoverResp { status: "success", scraped: 0, failed: 0, fresh: 0 };
    for r in &rs {
        let DbValue::Str(uid) = &r[0] else { continue };
        let (out, err) = match gates::failover_decision(gates::db_i64(&r[1])) {
            gates::FailoverDecision::Fresh(m) => { resp.fresh += 1; (SyncOutcome::Fresh(m), None) }
            gates::FailoverDecision::Scrape => match run_clozemaster_scraper(&db, uid).await {
                Ok(()) => {
                    let _ = conn.execute("UPDATE users SET last_autonomous_sync = now() WHERE pocket_id_sub = $1", &[ParameterValue::Str(uid.clone())]).await;
                    resp.scraped += 1;
                    (SyncOutcome::Scraped, None)
                }
                Err(_) => { resp.failed += 1; (SyncOutcome::ScrapeFailed, Some("scrape_failed")) }
            },
        };
        record_cron_outcome(&conn, uid, "sync", &outcome::sync_text(&out), err, &now).await;
    }
    json_response(200, &resp)
}

async fn handle_request_phone_verification_post(req: Request) -> anyhow::Result<Response<String>> {
    let uid = match extract_user_id(req.headers().get("authorization")).await { Some(id) => id, None => return Ok(text_response(401, "Unauthorized")?) };
    let body = req.into_body().collect().await.map_err(|_| anyhow::anyhow!("body"))?.to_bytes();
    #[derive(Deserialize)] struct Req { phone_number: String }
    let phone = match serde_json::from_slice::<Req>(&body) {
        Ok(r) if !r.phone_number.trim().is_empty() => r.phone_number.trim().to_string(),
        _ => return status_json(400, "error", "phone_number is required"),
    };
    let conn = Connection::open(&db_url().await?).await?;
    // Each request is a WhatsApp send and resets the guess counter: throttle it per caller,
    // from message_log, before anything changes. Ages and counts are BIGINT in SQL; the day
    // is the New York date of sent_at.
    let rs = conn.query("SELECT FLOOR(EXTRACT(EPOCH FROM now() - MAX(m.sent_at)))::BIGINT, \
        COUNT(*) FILTER (WHERE (m.sent_at AT TIME ZONE 'America/New_York')::DATE = (now() AT TIME ZONE 'America/New_York')::DATE)::BIGINT \
        FROM message_log m WHERE m.user_id = $1 AND m.type = 'phone_verification'", &[ParameterValue::Str(uid.clone())]).await?.collect().await?;
    let (last_age, today) = rs.first().map(|r| (gates::db_i64(&r[0]), gates::db_i64(&r[1]).unwrap_or(0))).unwrap_or((None, 0));
    if !gates::verification_allowed(last_age, today) {
        return status_json(429, "error", "Too many verification requests; try again later");
    }
    let enc = match encrypt_token(&phone).await { Ok(e) => e, Err(_) => return status_json(500, "error", "The number could not be stored") };
    let known = conn.query("SELECT 1 FROM users WHERE pocket_id_sub = $1", &[ParameterValue::Str(uid.clone())]).await?.collect().await?;
    if known.is_empty() { return status_json(404, "error", "User not found"); }
    let mut rb = [0u8; 4]; getrandom::fill(&mut rb).map_err(|e| anyhow::anyhow!("getrandom: {}", e))?;
    let code = format!("{:06}", (u32::from_be_bytes(rb) % 1000000));
    let hash = hex::encode(Sha256::digest(code.as_bytes()));
    // Take the slot before sending. A code lives 15 minutes, so one with more than 14 left is
    // under a minute old: requests that arrive together update no row and stop here.
    // The expiry is computed in SQL: Spin's driver refuses a text parameter cast to TIMESTAMPTZ.
    let reserved = conn.execute("INSERT INTO phone_verifications (user_id, code_hash, expires_at) VALUES ($1, $2, now() + interval '15 minutes') ON CONFLICT (user_id) DO UPDATE SET code_hash = EXCLUDED.code_hash, expires_at = EXCLUDED.expires_at, attempts = 0 WHERE phone_verifications.expires_at <= now() + interval '14 minutes'", &[ParameterValue::Str(uid.clone()), ParameterValue::Str(hash)]).await?;
    if reserved == 0 { return status_json(429, "error", "Too many verification requests; try again later"); }
    // Bind the number: store the requested number on the caller's own row, unverified, so
    // confirm verifies exactly the number that received the code.
    conn.execute("UPDATE users SET phone_number_encrypted = $1, phone_verified = FALSE WHERE pocket_id_sub = $2", &[ParameterValue::Str(enc), ParameterValue::Str(uid.clone())]).await?;
    let sent: Result<events::SendReceipt, String> = match load_twilio_cfg().await {
        Ok(cfg) => send_twilio_whatsapp_template(&cfg.sid, &cfg.tok, &cfg.from, &phone, &cfg.template, &verification_variables(&code)).await.map_err(|e| e.to_string()),
        Err(code) => Err(code.to_string()),
    };
    log_outbound(&conn, &uid, "phone_verification", &sent).await;
    match sent {
        Ok(_) => Ok(Response::builder().status(200).header("content-type", "application/json").body(verification_sent_body()?)?),
        Err(_) => status_json(502, "error", "Verification code could not be sent"),
    }
}

/// A {status, message} JSON response: the only shape Android's SyncResponse parses.
fn status_json(code: u16, status: &str, message: &str) -> anyhow::Result<Response<String>> {
    json_response(code, &StatusResponse { status: status.to_string(), message: message.to_string() })
}

/// Body of a successful verification request. Android parses it as SyncResponse.
fn verification_sent_body() -> anyhow::Result<String> { status_body("success", "Verification code sent") }
/// Body of a successful confirmation.
fn phone_verified_body() -> anyhow::Result<String> { status_body("success", "Phone verified") }

fn status_body(status: &str, message: &str) -> anyhow::Result<String> {
    Ok(serde_json::to_string(&StatusResponse { status: status.to_string(), message: message.to_string() })?)
}

async fn handle_confirm_phone_verification_post(req: Request) -> anyhow::Result<Response<String>> {
    let uid = match extract_user_id(req.headers().get("authorization")).await { Some(id) => id, None => return Ok(text_response(401, "Unauthorized")?) };
    let body = req.into_body().collect().await.map_err(|_| anyhow::anyhow!("body"))?.to_bytes();
    #[derive(Deserialize)] struct Conf { code: String }
    let Ok(cr) = serde_json::from_slice::<Conf>(&body) else { return status_json(400, "error", "code is required") };
    let conn = Connection::open(&db_url().await?).await?;
    let rs = conn.query("SELECT code_hash, CAST(EXTRACT(EPOCH FROM expires_at) AS BIGINT), attempts FROM phone_verifications WHERE user_id = $1", &[ParameterValue::Str(uid.clone())]).await?.collect().await?;
    if rs.is_empty() { return status_json(400, "error", "No request"); }
    let db_hash = match &rs[0][0] { DbValue::Str(s) => s, _ => "" };
    let exp = match &rs[0][1] { DbValue::Int64(i) => *i as u64, _ => 0 };
    let att = match &rs[0][2] { DbValue::Int32(i) => *i, _ => 0 };
    if att >= 5 { return status_json(429, "error", "Too many attempts"); }
    if chrono::Utc::now().timestamp() as u64 > exp { return status_json(400, "error", "Expired"); }
    if hex::encode(Sha256::digest(cr.code.as_bytes())) == db_hash {
        // The request stored the number that received this code on the caller's row.
        conn.execute("UPDATE users SET phone_verified = true WHERE pocket_id_sub = $1", &[ParameterValue::Str(uid.clone())]).await?;
        conn.execute("DELETE FROM phone_verifications WHERE user_id = $1", &[ParameterValue::Str(uid.clone())]).await?;
        Ok(Response::builder().status(200).header("content-type", "application/json").body(phone_verified_body()?)?)
    } else {
        conn.execute("UPDATE phone_verifications SET attempts = attempts + 1 WHERE user_id = $1", &[ParameterValue::Str(uid.clone())]).await?;
        status_json(400, "error", "Invalid code")
    }
}

/// Decode an `application/x-www-form-urlencoded` body into key/value pairs.
fn parse_form(body: &str) -> Vec<(String, String)> {
    let dec = |s: &str| urlencoding::decode(&s.replace('+', " ")).map(|c| c.into_owned()).unwrap_or_default();
    body.split('&').filter(|p| !p.is_empty()).map(|p| { let mut i = p.splitn(2, '='); (dec(i.next().unwrap_or("")), dec(i.next().unwrap_or(""))) }).collect()
}

fn form_value<'a>(form: &'a [(String, String)], key: &str) -> Option<&'a str> {
    form.iter().find(|(k, _)| k == key).map(|(_, v)| v.as_str())
}

/// Bytes Twilio signs: the webhook URL followed by every POST parameter,
/// sorted by name, as name immediately followed by value.
fn twilio_signed_payload(url: &str, form: &[(String, String)]) -> String {
    let mut sorted: Vec<&(String, String)> = form.iter().collect();
    sorted.sort();
    let mut data = url.to_string();
    for (k, v) in sorted { data.push_str(k); data.push_str(v); }
    data
}

fn twilio_mac(auth_token: &str, url: &str, form: &[(String, String)]) -> hmac::Hmac<sha1::Sha1> {
    use hmac::Mac;
    let mut mac = <hmac::Hmac<sha1::Sha1> as hmac::KeyInit>::new_from_slice(auth_token.as_bytes()).expect("HMAC accepts any key length");
    mac.update(twilio_signed_payload(url, form).as_bytes());
    mac
}

/// The `X-Twilio-Signature` value Twilio would send: base64(HMAC-SHA1(auth_token, payload)).
#[allow(dead_code)]
fn twilio_signature(auth_token: &str, url: &str, form: &[(String, String)]) -> String {
    use hmac::Mac;
    base64::engine::general_purpose::STANDARD.encode(twilio_mac(auth_token, url, form).finalize().into_bytes())
}

/// True only when `header` is a valid Twilio signature for this URL and body.
/// Fails closed when the auth token or URL is not configured. Constant-time compare.
fn twilio_signature_ok(auth_token: &str, url: &str, body: &str, header: Option<&str>) -> bool {
    use hmac::Mac;
    if auth_token.is_empty() || url.is_empty() { return false; }
    let Some(sig) = header.and_then(|h| base64::engine::general_purpose::STANDARD.decode(h.trim()).ok()) else { return false };
    twilio_mac(auth_token, url, &parse_form(body)).verify_slice(&sig).is_ok()
}

/// A walk acknowledgement is a message whose text (the `Body` field only) has YES as a
/// whole word, in any case: "Yes!" counts, "yesterday" and "eyes" do not.
fn is_walk_ack(form: &[(String, String)]) -> bool {
    form_value(form, "Body").map(|b| b.split(|c: char| !c.is_alphanumeric()).any(|w| w.eq_ignore_ascii_case("yes"))).unwrap_or(false)
}

/// Largest body the Twilio routes read before checking the signature.
const TWILIO_BODY_MAX: usize = 64 * 1024;

/// The body of a request Twilio signed, or the 403 to answer. Twilio signs the exact URL
/// it was given (in its console, or as StatusCallback): the `url_var` Spin variable when
/// set, else the URL Spin saw. Fails closed without an auth token or a URL, and counts
/// every refusal in internal_refusals under `endpoint`.
async fn twilio_verified_body(req: Request, url_var: &str, endpoint: &'static str) -> anyhow::Result<Result<String, Response<String>>> {
    let configured_url = variables::get(url_var).await.unwrap_or_default();
    let url = if configured_url.is_empty() { req.headers().get("spin-full-url").and_then(|v| v.to_str().ok()).unwrap_or("").to_string() } else { configured_url };
    let signature = req.headers().get("x-twilio-signature").and_then(|v| v.to_str().ok()).map(|s| s.to_string());
    let tok = match variables::get("twilio_auth_token_encrypted").await { Ok(enc) if !enc.is_empty() => decrypt_token(&enc).await.unwrap_or_default(), _ => String::new() };
    // Twilio's callbacks are small forms. Anything larger is refused unread and unparsed.
    let body = http_body_util::Limited::new(req.into_body(), TWILIO_BODY_MAX).collect().await.map(|b| b.to_bytes()).unwrap_or_default();
    let body_str = std::str::from_utf8(&body).unwrap_or("");
    if body_str.is_empty() || !twilio_signature_ok(&tok, &url, body_str, signature.as_deref()) {
        println!("{}: rejected request (signature_present={})", endpoint, signature.is_some());
        record_refusal(endpoint, outcome::Refusal::BadSignature).await;
        return Ok(Err(text_response(403, "Forbidden")?));
    }
    Ok(Ok(body_str.to_string()))
}

async fn handle_twilio_webhook_post(req: Request) -> anyhow::Result<Response<String>> {
    let body_str = match twilio_verified_body(req, "twilio_webhook_url", "twilio-webhook").await? { Ok(b) => b, Err(refused) => return Ok(refused) };
    let form = parse_form(&body_str);
    let from_num = form_value(&form, "From").unwrap_or("").to_string();
    let ack = is_walk_ack(&form);
    let channel = inbound_channel(&from_num).to_string();
    // Every signature-verified inbound message leaves a 'received' row without content,
    // so a reply test leaves a trace. A YES from a known number also logs the walk.
    let conn = Connection::open(&db_url().await?).await?;
    let rs = conn.query("SELECT pocket_id_sub, phone_number_encrypted, beeminder_goal FROM users WHERE phone_number_encrypted IS NOT NULL AND phone_number_encrypted <> ''", &[]).await?.collect().await?;
    let mut matched = false;
    for r in &rs {
        let (uid, ph_enc, goal) = (match &r[0] { DbValue::Str(s) => s.clone(), _ => continue }, match &r[1] { DbValue::Str(s) => s.clone(), _ => continue }, match &r[2] { DbValue::Str(s) => s.clone(), _ => "bike".to_string() });
        if let Ok(ph) = decrypt_token(&ph_enc).await {
            let clean = |s: &str| s.chars().filter(|c| c.is_digit(10)).collect::<String>();
            if !ph.is_empty() && clean(&ph) == clean(&from_num) {
                matched = true;
                // 'ack_failed', not 'failed': the reminder gates count 'failed' rows as nags.
                let mut status = "received";
                if ack {
                    // The New York day. The suffix differs from the older '-sms' ids, whose
                    // date was UTC and so could already hold tomorrow's.
                    let requestid = format!("{}-{}-{}-yes", uid, goal, chrono::Utc::now().with_timezone(&gates::NY).format("%Y-%m-%d"));
                    if push_to_beeminder_idempotent(&uid, &goal, 1.0, "Walk logged via SMS", &requestid, &conn).await.is_err() { status = "ack_failed"; }
                }
                let ty = if ack { "walk_ack" } else { "inbound" };
                let _ = conn.execute("INSERT INTO message_log (date, user_id, type, sent_at, status, channel) VALUES ((now() AT TIME ZONE 'America/New_York')::DATE, $1, $2, CURRENT_TIMESTAMP, $4, $3)", &[ParameterValue::Str(uid), ParameterValue::Str(ty.to_string()), ParameterValue::Str(channel.clone()), ParameterValue::Str(status.to_string())]).await;
            }
        }
    }
    if !matched {
        let _ = conn.execute("INSERT INTO message_log (date, user_id, type, sent_at, status, channel) VALUES ((now() AT TIME ZONE 'America/New_York')::DATE, NULL, 'inbound', CURRENT_TIMESTAMP, 'received', $1)", &[ParameterValue::Str(channel)]).await;
    }
    Ok(Response::builder().status(200).header("content-type", "text/xml").body(r#"<?xml version="1.0" encoding="UTF-8"?><Response></Response>"#.to_string())?)
}

/// Twilio's StatusCallback for a WhatsApp send (#363). Signed like the webhook. Moves
/// message_log.delivery_status forward only (events::status_advances), keeps a numeric
/// ErrorCode, and records each status once per message in message_events, even one that
/// arrives late (a 'sent' after 'read'). An unknown SID or an untracked status answers 200
/// and changes nothing, so Twilio stops retrying.
async fn handle_twilio_status_post(req: Request) -> anyhow::Result<Response<String>> {
    let body_str = match twilio_verified_body(req, "twilio_status_callback_url", "twilio-status").await? { Ok(b) => b, Err(refused) => return Ok(refused) };
    let cb = match events::parse_status_callback(&parse_form(&body_str)) { Ok(cb) => cb, Err(e) => return text_response(400, e) };
    let conn = Connection::open(&db_url().await?).await?;
    let rs = conn.query("SELECT id, delivery_status FROM message_log WHERE message_sid = $1", &[ParameterValue::Str(cb.sid.clone())]).await?.collect().await?;
    let Some(row) = rs.first() else { return text_response(200, "") };
    let id = db_to_i32(&row[0]);
    let current = match &row[1] { DbValue::Str(s) => Some(s.clone()), _ => None };
    if let Some(code) = cb.error_code {
        conn.execute("UPDATE message_log SET delivery_error = $2::BIGINT WHERE id = $1", &[ParameterValue::Int32(id), ParameterValue::Int64(code)]).await?;
    }
    let Some(status) = cb.status else { return text_response(200, "") };
    if events::status_advances(current.as_deref(), status) {
        // Compare-and-set: a concurrent callback that moved the status first wins.
        let cur = current.map(ParameterValue::Str).unwrap_or(ParameterValue::DbNull);
        conn.execute("UPDATE message_log SET delivery_status = $2, status_updated_at = now() WHERE id = $1 AND delivery_status IS NOT DISTINCT FROM $3::TEXT", &[ParameterValue::Int32(id), ParameterValue::Str(status.to_string()), cur]).await?;
    }
    conn.execute("INSERT INTO message_events (message_log_id, user_id, event, at) SELECT m.id, m.user_id, $2, now() FROM message_log m WHERE m.id = $1 AND m.user_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM message_events e WHERE e.message_log_id = m.id AND e.event = $2) ON CONFLICT (message_log_id, event, at) DO NOTHING", &[ParameterValue::Int32(id), ParameterValue::Str(status.to_string())]).await?;
    text_response(200, "")
}

/// (tomorrow, next 7 days) for one language. None on any failure: the count is still good
/// without a forecast, so this never stops the sync.
async fn fetch_forecast(lp_id: i64, slug_name: &str, ua: &str, sess: &str, csrf: &str) -> Option<(i32, i32)> {
    let req = Request::builder().method(Method::GET).uri(format!("https://www.clozemaster.com/api/v1/lp/{}/more-stats", lp_id))
        .header("User-Agent", ua)
        .header("Cookie", sess)
        .header("X-CSRF-Token", csrf)
        .header("X-Requested-With", "XMLHttpRequest")
        .header("Accept", "*/*")
        .header("Referer", format!("https://www.clozemaster.com/l/{}", slug_name))
        .header("Time-Zone-Offset-Hours", "-4")
        .header("sec-ch-ua-platform", "\"macOS\"")
        .header("sec-ch-ua", "\"Chromium\";v=\"146\", \"Not-A.Brand\";v=\"24\", \"Google Chrome\";v=\"146\"")
        .header("sec-ch-ua-mobile", "?0")
        .body(String::new()).ok()?;
    let res = spin_sdk::http::send(req).await.ok()?;
    let status = res.status().as_u16();
    let bytes = res.into_body().collect().await.ok()?.to_bytes();
    scrape::forecast(status, std::str::from_utf8(&bytes).ok()?)
}

/// Read Clozemaster, store what was read and push the Arabic count to Beeminder.
/// What could not be read is neither stored nor pushed: the last known value stays. Any
/// such gap, or a failed push, makes the run an error after every language had its turn,
/// so the cron outcome says "scrape failed" and the next run tries again.
async fn run_clozemaster_scraper(db: &str, uid: &str) -> anyhow::Result<()> {
    let conn = Connection::open(db).await?;
    let rs = conn.query("SELECT clozemaster_email_encrypted, clozemaster_password_encrypted, beeminder_token_encrypted FROM users WHERE pocket_id_sub = $1", &[ParameterValue::Str(uid.to_string())]).await?.collect().await?;
    if rs.is_empty() { return Err(anyhow::anyhow!("User not found")); }
    let uses_beeminder = matches!(&rs[0][2], DbValue::Str(s) if !s.is_empty());
    let email = decrypt_token(match &rs[0][0] { DbValue::Str(s) => s, _ => "" }).await?;
    let pass = decrypt_token(match &rs[0][1] { DbValue::Str(s) => s, _ => "" }).await?;
    let ua = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36";
    let res = spin_sdk::http::send(Request::builder().method(Method::GET).uri("https://www.clozemaster.com/login").header("User-Agent", ua).body(String::new())?).await?;
    let sess = res.headers().get("set-cookie").and_then(|v| v.to_str().ok()).unwrap_or("").split(';').next().unwrap_or("").to_string();
    let body = String::from_utf8(res.into_body().collect().await.map_err(|_| anyhow::anyhow!("body"))?.to_bytes().to_vec())?;
    let csrf = regex::Regex::new(r#"name="authenticity_token" value="([^"]*)""#)?.captures(&body).and_then(|cap| cap.get(1)).map(|m| m.as_str()).ok_or_else(|| anyhow::anyhow!("CSRF"))?;
    let login_body = format!("user%5Blogin%5D={}&user%5Bpassword%5D={}&authenticity_token={}&commit=Log+In", urlencoding::encode(&email), urlencoding::encode(&pass), urlencoding::encode(csrf));
    let res = spin_sdk::http::send(Request::builder().method(Method::POST).uri("https://www.clozemaster.com/login").header("content-type", "application/x-www-form-urlencoded").header("User-Agent", ua).header("Cookie", &sess).body(login_body)?).await?;
    let sess = res.headers().get("set-cookie").and_then(|v| v.to_str().ok()).unwrap_or(&sess).split(';').next().unwrap_or(&sess).to_string();
    let mut res = spin_sdk::http::send(Request::builder().method(Method::GET).uri("https://www.clozemaster.com/dashboard").header("User-Agent", ua).header("Cookie", &sess).body(String::new())?).await?;
    if res.status().as_u16() == 302 { if let Some(loc) = res.headers().get("location").and_then(|v| v.to_str().ok()) { let url = if loc.starts_with('/') { format!("https://www.clozemaster.com{}", loc) } else { loc.to_string() }; res = spin_sdk::http::send(Request::builder().method(Method::GET).uri(url).header("User-Agent", ua).header("Cookie", &sess).body(String::new())?).await?; } }
    let body = String::from_utf8(res.into_body().collect().await.map_err(|_| anyhow::anyhow!("body"))?.to_bytes().to_vec())?;
    let props = scrape::dashboard_props(&body)?;
    let fresh_csrf = regex::Regex::new(r#"<meta name="csrf-token" content="([^"]*)""#)?.captures(&body).and_then(|cap| cap.get(1)).map(|m| m.as_str()).unwrap_or(csrf);
    let mut problems: Vec<String> = Vec::new();
    let mut saw_arabic = false;
    if let Some(pairings) = props.get("languagePairings").and_then(|l| l.as_array()) {
        for p in pairings {
            let id = p.get("id").and_then(|v| v.as_i64().or_else(|| v.as_str().and_then(|s| s.parse::<i64>().ok()))).unwrap_or(0);
            let slug_name = p.get("slug").and_then(|v| v.as_str()).unwrap_or("UNKNOWN").to_string();
            saw_arabic |= slug_name == "ara-eng";
            let Some(cur) = scrape::review_count(p) else { problems.push(format!("no count for {}", slug_name)); continue };
            let tot = p.get("score").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
            let tod = p.get("numPointsToday").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
            let (lang, beem) = match slug_name.as_str() { 
                "ara-eng" => ("ARABIC", "reviewstack"), 
                "ell-eng" => ("GREEK", ""), 
                "gle-eng" => ("IRISH", ""),
                "tok-eng" => ("TOKI PONA", ""),
                "lit-eng" => ("LITHUANIAN", ""),
                "swh-eng" => ("SWAHILI", ""),
                _ => (slug_name.as_str(), ""), 
            };
            let forecast = if id > 0 { fetch_forecast(id, &slug_name, ua, &sess, fresh_csrf).await } else { None };
            if forecast.is_none() { println!("clozemaster: no forecast for {}; keeping the last one", slug_name); }
            let (tom, n7) = forecast.unwrap_or((0, 0));
            let rs = conn.query("SELECT current_reviews, (beeminder_last_sync AT TIME ZONE 'UTC')::TEXT FROM language_stats WHERE user_id = $1 AND language_name = $2", &[ParameterValue::Str(uid.to_string()), ParameterValue::Str(lang.to_uppercase())]).await?.collect().await?;
            let (mut prev, mut lsync) = (-1, String::new());
            if !rs.is_empty() { prev = match &rs[0][0] { DbValue::Int32(i) => *i, _ => -1 }; lsync = match &rs[0][1] { DbValue::Str(s) => s.clone(), _ => String::new() }; }
            let mut compl = tod; if lang == "ARABIC" { compl = (tod as f64 / 16.0) as i32; }
            // A changed count clears the push stamp, and only a successful push sets it again:
            // a push that fails or never runs is retried by the next sync.
            conn.execute("INSERT INTO language_stats (user_id, language_name, current_reviews, tomorrow_reviews, next_7_days_reviews, beeminder_slug, daily_completions, last_points, total_points, last_updated) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, CURRENT_TIMESTAMP) \
                ON CONFLICT (user_id, language_name) DO UPDATE SET current_reviews = EXCLUDED.current_reviews, \
                tomorrow_reviews = CASE WHEN $10 THEN EXCLUDED.tomorrow_reviews ELSE language_stats.tomorrow_reviews END, \
                next_7_days_reviews = CASE WHEN $10 THEN EXCLUDED.next_7_days_reviews ELSE language_stats.next_7_days_reviews END, \
                beeminder_last_sync = CASE WHEN language_stats.current_reviews IS DISTINCT FROM EXCLUDED.current_reviews THEN NULL ELSE language_stats.beeminder_last_sync END, \
                beeminder_slug = EXCLUDED.beeminder_slug, daily_completions = EXCLUDED.daily_completions, last_points = EXCLUDED.last_points, total_points = EXCLUDED.total_points, last_updated = CURRENT_TIMESTAMP", &[ParameterValue::Str(uid.to_string()), ParameterValue::Str(lang.to_uppercase()), ParameterValue::Int32(cur), ParameterValue::Int32(tom), ParameterValue::Int32(n7), ParameterValue::Str(beem.to_string()), ParameterValue::Int32(compl), ParameterValue::Int32(tot), ParameterValue::Int32(tot), ParameterValue::Boolean(forecast.is_some())]).await?;
            // Without a stored token there is no Beeminder to update, and that is no failure.
            if !beem.is_empty() && uses_beeminder {
                let now_ny = chrono::Utc::now().with_timezone(&chrono_tz::America::New_York);
                let today_ny = now_ny.format("%Y-%m-%d").to_string();
                let already_synced = if lsync.is_empty() { false } else { match chrono::NaiveDateTime::parse_from_str(lsync.split('.').next().unwrap_or(""), "%Y-%m-%d %H:%M:%S") { Ok(ndt) => chrono::Utc.from_utc_datetime(&ndt).with_timezone(&chrono_tz::America::New_York).format("%Y-%m-%d").to_string() == today_ny, Err(_) => false } };
                if cur != prev || !already_synced {
                    let mut comment = format!("Auto-synced from Clozemaster (Cloud) at {}", now_ny.format("%Y-%m-%d %H:%M"));
                    if forecast.is_some() { comment.push_str(&format!(" | Tomorrow: {} | 7-day: {}", tom, n7)); }
                    let rid = format!("{}-{}-{}-{}", uid, beem, today_ny, cur);
match push_to_beeminder_idempotent(uid, beem, cur as f64, &comment, &rid, &conn).await {
                        Ok(()) => { conn.execute("UPDATE language_stats SET beeminder_last_sync = CURRENT_TIMESTAMP WHERE user_id = $1 AND language_name = $2", &[ParameterValue::Str(uid.to_string()), ParameterValue::Str(lang.to_uppercase())]).await?; }
                        Err(_) => problems.push(format!("push to {} failed", beem)),
                    }
                }
                let snap = fetch_from_beeminder(uid, beem, &conn).await;
                if snap.is_err() { problems.push(format!("could not read {}", beem)); }
                if let Ok(snap) = snap {
                    let (mut sb, mut risk, rate) = (snap.safebuf, snap.risk, snap.rate);
                    let (mut road_today, mut due_today) = (snap.road_today, snap.due_today);
                    if cur == 0 && forecast == Some((0, 0)) { sb = 999; risk = "SAFE".to_string(); road_today = None; due_today = 0; }
                    // ParameterValue has no Null variant in spin-sdk 6: two UPDATE shapes.
                    match road_today {
                        Some(road) => { conn.execute("UPDATE language_stats SET safebuf = $1, derail_risk = $2, daily_rate = $3::FLOAT8::NUMERIC, beeminder_road_today = $4, beeminder_due_today = $5 WHERE user_id = $6 AND language_name = $7", &[ParameterValue::Int32(sb), ParameterValue::Str(risk.clone()), ParameterValue::Floating64(rate), ParameterValue::Int32(road as i32), ParameterValue::Int32(due_today), ParameterValue::Str(uid.to_string()), ParameterValue::Str(lang.to_uppercase())]).await?; }
                        None => { conn.execute("UPDATE language_stats SET safebuf = $1, derail_risk = $2, daily_rate = $3::FLOAT8::NUMERIC, beeminder_road_today = NULL, beeminder_due_today = $4 WHERE user_id = $5 AND language_name = $6", &[ParameterValue::Int32(sb), ParameterValue::Str(risk.clone()), ParameterValue::Floating64(rate), ParameterValue::Int32(due_today), ParameterValue::Str(uid.to_string()), ParameterValue::Str(lang.to_uppercase())]).await?; }
                    }
                }
            }
        }
    }
    if !saw_arabic {
        // Only a gap for a user who had Arabic before; not everyone studies it.
        let had = conn.query("SELECT 1 FROM language_stats WHERE user_id = $1 AND language_name = 'ARABIC'", &[ParameterValue::Str(uid.to_string())]).await?.collect().await?;
        if !had.is_empty() { problems.push("ara-eng is missing".to_string()); }
    }
    if problems.is_empty() { return Ok(()); }
    println!("clozemaster sync: {}", problems.join("; "));
    Err(anyhow::anyhow!("incomplete sync"))
}

/// Task 000617: what we need from the Beeminder goal JSON after a sync — the
/// classic (safebuf, risk, rate) plus the road-derived due-today. Python twin:
/// beeminder_client.BeeminderGoal (beeminder_road_today / beeminder_due_today).
struct BeeGoalSnapshot {
    safebuf: i32,
    risk: String,
    rate: f64,
    road_today: Option<f64>,
    due_today: i32,
}

fn ny_goal_daystamp() -> Option<i64> {
    let now_ny = chrono::Utc::now().with_timezone(&chrono_tz::America::New_York);
    now_ny.format("%Y%m%d").to_string().parse::<i64>().ok()
}

/// The stored Beeminder user name, or "me" (the token's owner) when none is stored. An
/// encrypted blank counts as none.
async fn beeminder_username(v: &DbValue) -> anyhow::Result<String> {
    let name = match v { DbValue::Str(s) if !s.is_empty() => decrypt_token(s).await?, _ => String::new() };
    Ok(if name.trim().is_empty() { "me".to_string() } else { name })
}

async fn fetch_from_beeminder(uid: &str, slug: &str, conn: &Connection) -> anyhow::Result<BeeGoalSnapshot> {
    let rs = conn.query("SELECT beeminder_token_encrypted, beeminder_user_encrypted FROM users WHERE pocket_id_sub = $1", &[ParameterValue::Str(uid.to_string())]).await?.collect().await?;
    if rs.is_empty() { return Err(anyhow::anyhow!("User")); }
    let tok = decrypt_token(match &rs[0][0] { DbValue::Str(s) => s, _ => "" }).await?;
    let user = beeminder_username(&rs[0][1]).await?;
    let res = spin_sdk::http::send(Request::builder().method(Method::GET).uri(format!("https://www.beeminder.com/api/v1/users/{}/goals/{}.json?auth_token={}", user, slug, tok)).body(String::new())?).await?;
    let status = res.status().as_u16();
    let body = String::from_utf8(res.into_body().collect().await.map_err(|_| anyhow::anyhow!("body"))?.to_bytes().to_vec())?;
    let data = scrape::goal_json(status, &body).ok_or_else(|| anyhow::anyhow!("goal read failed: {}", status))?;
    let sb = data.get("safebuf").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
    let rate = data.get("rate").and_then(|v| v.as_f64()).unwrap_or(0.0);
    let risk = if sb <= 0 { "CRITICAL" } else if sb == 1 { "WARNING" } else if sb <= 3 { "CAUTION" } else { "SAFE" };
    // Task 000617: due-today from the goal's own road. The safebuf>=1 canary
    let yaw = data.get("yaw").and_then(|v| v.as_f64());
    let curval = data.get("curval").and_then(|v| v.as_f64()).unwrap_or(0.0);
    let safebump = data.get("safebump").and_then(|v| v.as_f64());
    let mut road_today = None;
    if sb == 0 {
        road_today = safebump;
    }
    if road_today.is_none() {
        road_today = road_value_today(data.get("fullroad"), ny_goal_daystamp());
    }
    if road_today.is_none() {
        road_today = safebump;
    }
    let due_today = beeminder_due_today_value(yaw, curval, road_today, Some(sb));
    if let Some(road) = road_today {
        if sb >= 1 && due_today > 0 {
            eprintln!("beeminder road canary {}: safebuf={} but due_today={} (curval={} road={} yaw={:?}) — road parse or yaw sign suspect", slug, sb, due_today, curval, road, yaw);
        }
        if let Some(delta) = data.get("delta").and_then(|v| v.as_f64()) {
            eprintln!("beeminder road cross-check {}: curval={} road_today={} api_delta={} computed_due={}", slug, curval, road, delta, due_today);
        }
    }
    Ok(BeeGoalSnapshot { safebuf: sb, risk: risk.to_string(), rate, road_today, due_today })
}

/// Why a datapoint did not reach Beeminder. Carries no address, token or answer text.
#[derive(Debug, Clone, Copy, PartialEq)]
enum PushError {
    /// Beeminder or the database could not be reached, or is busy: worth another try.
    Retry,
    /// No usable token, or Beeminder said no: the same push would fail again.
    Final,
}

/// None when the datapoint is stored. 422 is a repeated requestid: already there.
fn push_result(status: u16) -> Option<PushError> {
    match status {
        200..=299 | 422 => None,
        408 | 429 | 500..=599 => Some(PushError::Retry),
        _ => Some(PushError::Final),
    }
}

async fn push_to_beeminder_idempotent(uid: &str, slug: &str, val: f64, comment: &str, rid: &str, conn: &Connection) -> Result<(), PushError> {
    let retry = |_| PushError::Retry;
    let rs = conn.query("SELECT beeminder_token_encrypted, beeminder_user_encrypted FROM users WHERE pocket_id_sub = $1", &[ParameterValue::Str(uid.to_string())]).await.map_err(retry)?.collect().await.map_err(retry)?;
    let row = rs.first().ok_or(PushError::Final)?;
    let tok = decrypt_token(match &row[0] { DbValue::Str(s) => s, _ => "" }).await.map_err(|_| PushError::Final)?;
    let user = beeminder_username(&row[1]).await.map_err(|_| PushError::Final)?;
    let body = format!("auth_token={}&value={}&comment={}&requestid={}", tok, val, urlencoding::encode(comment), urlencoding::encode(rid));
    let req = Request::builder().method(Method::POST).uri(format!("https://www.beeminder.com/api/v1/users/{}/goals/{}/datapoints.json", user, slug)).header("content-type", "application/x-www-form-urlencoded").body(body).map_err(|_| PushError::Final)?;
    let status = spin_sdk::http::send(req).await.map_err(|_| PushError::Retry)?.status().as_u16();
    match push_result(status) {
        None => Ok(()),
        Some(e) => { println!("beeminder: push to {} answered {}", slug, status); Err(e) }
    }
}

#[allow(dead_code)]
async fn push_to_beeminder(uid: &str, slug: &str, val: f64, comment: &str, conn: &Connection) -> anyhow::Result<()> {
    let rs = conn.query("SELECT beeminder_token_encrypted, beeminder_user_encrypted FROM users WHERE pocket_id_sub = $1", &[ParameterValue::Str(uid.to_string())]).await?.collect().await?;
    if rs.is_empty() { return Err(anyhow::anyhow!("User")); }
    let tok = decrypt_token(match &rs[0][0] { DbValue::Str(s) => s, _ => "" }).await?;
    let user = beeminder_username(&rs[0][1]).await?;
    let body = format!("auth_token={}&value={}&comment={}", tok, val, urlencoding::encode(comment));
    let res = spin_sdk::http::send(Request::builder().method(Method::POST).uri(format!("https://www.beeminder.com/api/v1/users/{}/goals/{}/datapoints.json", user, slug)).header("content-type", "application/x-www-form-urlencoded").body(body)?).await?;
    if !(200..300).contains(&res.status().as_u16()) { return Err(anyhow::anyhow!("Push: {}", res.status())); }
    Ok(())
}

/// PII-free summary of a failed Twilio API call (kingdonb/mecris#167).
/// Twilio's error `message` can embed the destination number (e.g. 21211), so only
/// the HTTP status and the integer `code` field are kept; the body text never is.
fn twilio_failure_summary(http_status: u16, body: &str) -> String {
    let mut summary = format!("twilio_http_{}", http_status);
    if let Some(code) = serde_json::from_str::<serde_json::Value>(body).ok().and_then(|v| v.get("code").and_then(|c| c.as_u64())) {
        summary.push_str(&format!(" code={}", code));
    }
    summary
}

fn whatsapp_addr(number: &str) -> String {
    let n = number.trim();
    if n.starts_with("whatsapp:") { n.to_string() } else { format!("whatsapp:{}", n) }
}

fn template_variables_json(vars: &[(String, String)]) -> String {
    let map: serde_json::Map<String, serde_json::Value> = vars.iter().map(|(k, v)| (k.clone(), serde_json::Value::String(v.clone()))).collect();
    serde_json::Value::Object(map).to_string()
}

/// Form body for a Twilio Content (WhatsApp template) send. There is no freeform `Body`.
fn twilio_template_form(from: &str, to: &str, content_sid: &str, vars: &[(String, String)]) -> String {
    format!("From={}&To={}&ContentSid={}&ContentVariables={}",
        urlencoding::encode(&whatsapp_addr(from)), urlencoding::encode(&whatsapp_addr(to)),
        urlencoding::encode(content_sid), urlencoding::encode(&template_variables_json(vars)))
}

fn slots(values: [&str; 5]) -> Vec<(String, String)> {
    values.iter().enumerate().map(|(i, v)| ((i + 1).to_string(), v.to_string())).collect()
}

// Both fill mecris_status_v2 ("{{1}} is currently {{2}}. {{3}} is {{4}}. Review {{5}}."),
// with the same values the Python arm sends (services/reminder_service.py, mcp_server.py).
fn walk_reminder_variables(local_time: &str) -> Vec<(String, String)> { slots(["Daily Walk", "NOT FOUND", "Boris & Fiona", "EXPECTANT", local_time]) }
fn verification_variables(code: &str) -> Vec<(String, String)> { slots(["Identity", "PENDING", "Code", code, "Account"]) }

/// Why a WhatsApp template cannot be sent with this configuration, if it cannot.
fn whatsapp_config_error(from: &str, content_sid: &str) -> Option<&'static str> {
    if from.trim().is_empty() { Some("whatsapp_sender_not_configured") }
    else if content_sid.trim().is_empty() { Some("whatsapp_template_not_configured") }
    else { None }
}

fn inbound_channel(from: &str) -> &'static str { if from.starts_with("whatsapp:") { "whatsapp" } else { "sms" } }

/// Send an approved WhatsApp template. SMS is disabled for this account, so there is no
/// SMS fallback: a missing sender or template is an error, returned before any HTTP call.
/// Errors carry only a fixed reason or twilio_failure_summary output (no PII).
/// On success, the receipt holds Twilio's message SID and initial status (#363); with
/// twilio_status_callback_url set, Twilio reports later statuses to /internal/twilio-status.
async fn send_twilio_whatsapp_template(sid: &str, tok: &str, from: &str, to: &str, content_sid: &str, vars: &[(String, String)]) -> anyhow::Result<events::SendReceipt> {
    if let Some(reason) = whatsapp_config_error(from, content_sid) { return Err(anyhow::anyhow!(reason)); }
    let auth = base64::engine::general_purpose::STANDARD.encode(format!("{}:{}", sid, tok));
    let callback = variables::get("twilio_status_callback_url").await.unwrap_or_default();
    let body = events::with_status_callback(twilio_template_form(from, to, content_sid, vars), &callback);
    let res = spin_sdk::http::send(Request::builder().method(Method::POST).uri(format!("https://api.twilio.com/2010-04-01/Accounts/{}/Messages.json", sid)).header("Authorization", &format!("Basic {}", auth)).header("Content-Type", "application/x-www-form-urlencoded").body(body)?).await?;
    let status = res.status().as_u16();
    let bytes = res.into_body().collect().await.map(|b| b.to_bytes()).unwrap_or_default();
    if !(200..300).contains(&status) {
        return Err(anyhow::anyhow!(twilio_failure_summary(status, &String::from_utf8_lossy(&bytes))));
    }
    Ok(events::parse_send_receipt(&String::from_utf8_lossy(&bytes)))
}

async fn decrypt_token(enc_hex: &str) -> anyhow::Result<String> {
    let key_str = variables::get("master_encryption_key").await?;
    let key_bytes = hex::decode(key_str.trim())?;
    let cipher = Aes256Gcm::new_from_slice(&key_bytes)?;
    let enc_bytes = hex::decode(enc_hex.trim())?;
    if enc_bytes.len() < 12 { return Err(anyhow::anyhow!("Short")); }
    let (nonce, ct) = enc_bytes.split_at(12);
    let nonce_arr: [u8; 12] = nonce.try_into().map_err(|_| anyhow::anyhow!("Nonce len"))?;
    let dec = cipher.decrypt(&Nonce::from(nonce_arr), ct).map_err(|_| anyhow::anyhow!("Dec fail"))?;
    Ok(String::from_utf8(dec)?)
}

async fn encrypt_token(plain: &str) -> anyhow::Result<String> {
    let key_str = variables::get("master_encryption_key").await?;
    let key_bytes = hex::decode(key_str.trim())?;
    let cipher = Aes256Gcm::new_from_slice(&key_bytes)?;
    let mut nonce = [0u8; 12]; getrandom::fill(&mut nonce).map_err(|_| anyhow::anyhow!("rand"))?;
    let ct = cipher.encrypt(&Nonce::from(nonce), plain.as_bytes()).map_err(|_| anyhow::anyhow!("Enc fail"))?;
    let mut comb = nonce.to_vec(); comb.extend_from_slice(&ct);
    Ok(hex::encode(comb))
}

async fn extract_user_id(auth: Option<&spin_sdk::http::HeaderValue>) -> Option<String> {
    let val = std::str::from_utf8(auth?.as_ref()).ok()?;
    if let Ok(bypass) = variables::get("auth_bypass").await {
        if bypass == "true" {
            let token = val.strip_prefix("Bearer ").unwrap_or(val);
            if token.starts_with("TestUser ") {
                return Some(token[9..].to_string());
            }
        }
    }
    if !val.starts_with("Bearer ") { return None; }
    let tok = &val[7..]; let manual = variables::get("oidc_jwks_json").await.ok()?;
    let jwks: Jwks = serde_json::from_str(&manual).ok()?;
    let parts: Vec<&str> = tok.split('.').collect();
    if parts.len() != 3 { return None; }
    let header: serde_json::Value = serde_json::from_slice(&URL_SAFE_NO_PAD.decode(parts[0]).ok()?).ok()?;
    let kid = header["kid"].as_str()?; let jwk = jwks.keys.iter().find(|k| k.kid == kid)?;
    let options = VerificationOptions { accept_future: true, ..Default::default() };
    if jwk.kty == "EC" && jwk.alg == "ES384" {
        let n = URL_SAFE_NO_PAD.decode(&jwk.n).ok()?; let e = URL_SAFE_NO_PAD.decode(&jwk.e).ok()?;
        let mut pk_b = vec![0x04]; pk_b.extend_from_slice(&n); pk_b.extend_from_slice(&e);
        let pk = ES384PublicKey::from_bytes(&pk_b).ok()?;
        let claims = pk.verify_token::<serde_json::Value>(tok, Some(options)).ok()?;
        claims.subject.or_else(|| claims.custom["sub"].as_str().map(|s| s.to_string()))
    } else if jwk.kty == "RSA" && jwk.alg == "RS256" {
        let n = match URL_SAFE_NO_PAD.decode(&jwk.n) { Ok(b) => b, Err(_) => base64::engine::general_purpose::STANDARD.decode(&jwk.n).ok()? };
        let e = match URL_SAFE_NO_PAD.decode(&jwk.e) { Ok(b) => b, Err(_) => base64::engine::general_purpose::STANDARD.decode(&jwk.e).ok()? };
        let pk = RS256PublicKey::from_components(&n, &e).ok()?;
        let claims = pk.verify_token::<serde_json::Value>(tok, Some(options)).ok()?;
        claims.subject.or_else(|| claims.custom["sub"].as_str().map(|s| s.to_string()))
    } else { None }
}

/// GET /internal/weather-heuristic?lat=..&lon=.. (#188). Public, like before: it reads no
/// user data. Missing or invalid coordinates fall back to the phone's New York default.
async fn handle_weather_heuristic_get(req: Request) -> anyhow::Result<Response<String>> {
    let q = req.uri().query();
    let (lat, lon) = solar::coords_or_default(query_param(q, "lat").as_deref(), query_param(q, "lon").as_deref());
    json_response(200, &weather_report(chrono::Utc::now(), lat, lon))
}

/// Nag types the phone may log (#213).
const LOG_MESSAGE_TYPES: [&str; 3] = ["walk_reminder", "arabic_pressure", "greek_reminder"];
/// A phone-reported sent_at older than this is not trusted; the row is stamped now.
const LOG_MESSAGE_MAX_AGE_SECS: i64 = 24 * 60 * 60;

/// A validated POST /internal/log-message body: the nag type, and how many seconds ago
/// it was shown (0 = now). Channel, status and content are never taken from the body.
#[derive(Debug, PartialEq)]
struct LogMessage { ty: &'static str, age_secs: i64 }

fn validate_log_message(body: &[u8], now: chrono::DateTime<chrono::Utc>) -> Result<LogMessage, &'static str> {
    let v: serde_json::Value = serde_json::from_slice(body).map_err(|_| "body must be a JSON object")?;
    let obj = v.as_object().ok_or("body must be a JSON object")?;
    let ty = obj.get("type").and_then(|t| t.as_str()).ok_or("type is required")?;
    let ty = LOG_MESSAGE_TYPES.iter().copied().find(|t| *t == ty).ok_or("type is not a phone nag")?;
    let age_secs = obj.get("sent_at").and_then(|s| s.as_str())
        .and_then(|s| chrono::DateTime::parse_from_rfc3339(s.trim()).ok())
        .map(|t| (now - t.with_timezone(&chrono::Utc)).num_seconds())
        .filter(|age| (0..=LOG_MESSAGE_MAX_AGE_SECS).contains(age))
        .unwrap_or(0);
    Ok(LogMessage { ty, age_secs })
}

/// A local phone nag was shown (#213): one message_log row on channel android_native with
/// status 'shown' and no content, for the bearer's user. These rows count toward the
/// reminder gates' 4-hour damping, never toward the WhatsApp daily cap (gates.rs).
async fn handle_log_message_post(req: Request) -> anyhow::Result<Response<String>> {
    let uid = match extract_user_id(req.headers().get("authorization")).await { Some(id) => id, None => return Ok(text_response(401, "Unauthorized")?) };
    let body = req.into_body().collect().await.map_err(|_| anyhow::anyhow!("body"))?.to_bytes();
    let msg = match validate_log_message(&body, chrono::Utc::now()) { Ok(m) => m, Err(e) => return status_json(400, "error", e) };
    let client_ref = match events::log_message_client_ref(&body) { Ok(r) => r, Err(e) => return status_json(400, "error", e) };
    let conn = Connection::open(&db_url().await?).await?;
    // The time is computed in SQL from a whole-second age: Spin's driver refuses a text
    // parameter cast to TIMESTAMPTZ. `date` is the New York date of sent_at.
    let at = "(now() - ($2::BIGINT * interval '1 second'))";
    let mut params = vec![ParameterValue::Str(uid.clone()), ParameterValue::Int64(msg.age_secs), ParameterValue::Str(msg.ty.to_string())];
    // Without a client_ref (old clients) the INSERT is the one from before #363.
    let sql = match &client_ref {
        None => format!("INSERT INTO message_log (date, user_id, type, sent_at, status, channel) SELECT ({at} AT TIME ZONE 'America/New_York')::DATE, u.pocket_id_sub, $3, {at}, 'shown', 'android_native' FROM users u WHERE u.pocket_id_sub = $1"),
        Some(r) => {
            params.push(ParameterValue::Str(r.clone()));
            format!("INSERT INTO message_log (date, user_id, type, sent_at, status, channel, client_ref) SELECT ({at} AT TIME ZONE 'America/New_York')::DATE, u.pocket_id_sub, $3, {at}, 'shown', 'android_native', $4 FROM users u WHERE u.pocket_id_sub = $1 ON CONFLICT (user_id, client_ref) WHERE client_ref IS NOT NULL DO NOTHING")
        }
    };
    let n = conn.execute(sql, params).await?;
    if n == 0 {
        // A retried upload of a nag already logged is a success, not a new row.
        if let Some(r) = client_ref {
            let seen = conn.query("SELECT 1 FROM message_log WHERE user_id = $1 AND client_ref = $2", &[ParameterValue::Str(uid), ParameterValue::Str(r)]).await?.collect().await?;
            if !seen.is_empty() { return status_json(200, "success", "Already logged"); }
        }
        return status_json(404, "error", "User not found");
    }
    status_json(201, "success", "Nag logged")
}

/// What the person did with a shown nag (#363): one message_events row per (nag, event,
/// time). The nag is found by the bearer's user and client_ref on channel android_native;
/// the body never names a user. An `at` kept by events::validate_phone_event is stored to
/// the millisecond (epoch milliseconds, since Spin's driver refuses a text parameter cast
/// to TIMESTAMPTZ), so a retried upload lands on the same UNIQUE row and answers 200.
async fn handle_log_message_event_post(req: Request) -> anyhow::Result<Response<String>> {
    let uid = match extract_user_id(req.headers().get("authorization")).await { Some(id) => id, None => return Ok(text_response(401, "Unauthorized")?) };
    let body = req.into_body().collect().await.map_err(|_| anyhow::anyhow!("body"))?.to_bytes();
    let ev = match events::validate_phone_event(&body, chrono::Utc::now()) { Ok(e) => e, Err(e) => return status_json(400, "error", e) };
    let conn = Connection::open(&db_url().await?).await?;
    let nag = "FROM message_log m WHERE m.user_id = $1 AND m.client_ref = $2 AND m.channel = 'android_native'";
    let mut params = vec![ParameterValue::Str(uid.clone()), ParameterValue::Str(ev.client_ref.clone()), ParameterValue::Str(ev.event.to_string())];
    let at = match ev.at_ms {
        Some(ms) => { params.push(ParameterValue::Int64(ms)); "to_timestamp($4::BIGINT / 1000.0)" }
        None => "now()",
    };
    let sql = format!("INSERT INTO message_events (message_log_id, user_id, event, at) SELECT m.id, m.user_id, $3, {at} {nag} ON CONFLICT (message_log_id, event, at) DO NOTHING");
    if conn.execute(sql, params).await? > 0 { return status_json(201, "success", "Event logged"); }
    let found = conn.query(format!("SELECT 1 {nag}"), &[ParameterValue::Str(uid), ParameterValue::Str(ev.client_ref)]).await?.collect().await?;
    if found.is_empty() { status_json(404, "error", "Unknown nag") } else { status_json(200, "success", "Already logged") }
}

#[derive(Serialize)]
struct WeatherResp { is_walk_appropriate: bool, conditions: String, description: String, temperature: Option<f64>, sunrise: i64, sunset: i64, is_dark: bool, now_epoch: i64, data_ts: i64, recommendation: String }

/// What /internal/weather-heuristic reports at `now` for lat/lon: real sun times and
/// darkness; weather itself is not checked yet, so conditions are 'unknown' (#188).
fn weather_report(now: chrono::DateTime<chrono::Utc>, lat: f64, lon: f64) -> WeatherResp {
    let sun = solar::solar_day(now, lat, lon);
    let recommendation = if sun.is_dark { "It is dark out: no walk now." } else { "Daylight: a walk is fine. Weather is not checked." };
    WeatherResp {
        is_walk_appropriate: true,
        conditions: "unknown".to_string(),
        description: "weather not checked".to_string(),
        temperature: None,
        sunrise: sun.sunrise,
        sunset: sun.sunset,
        is_dark: sun.is_dark,
        now_epoch: now.timestamp(),
        data_ts: now.timestamp(),
        recommendation: recommendation.to_string(),
    }
}

#[derive(Serialize)] struct Comp { walk: bool, arabic: bool, greek: bool }
#[derive(Serialize)] struct Pulse { modalities: Vec<pulse::Modality> }
#[derive(Serialize)] struct AggResp {
    score: String,
    goals_met: i32,
    total_goals: i32,
    satisfied_count: i32,
    total_count: i32,
    all_clear: bool,
    components: Comp,
    budget_remaining: f64,
    today_distance_miles: f64,
    today_steps: i32,
    vacation_mode_until: Option<String>,
    phone_verified: bool,
    modalities: Option<Vec<pulse::Modality>>,
    system_pulse: Option<Pulse>,
    claude_plan: Option<claude_plan::PlanStatus>,
    pace: Vec<pace::Pace>,
}

/// The ?full=true extras.
struct FullStatus { modalities: Vec<pulse::Modality>, claude_plan: Option<claude_plan::PlanStatus> }

struct AggInput {
    walked: bool,
    arabic_met: bool,
    greek_met: bool,
    goals_met: i32,
    total_goals: i32,
    budget_remaining: f64,
    today_distance_miles: f64,
    today_steps: i32,
    vacation_mode_until: Option<String>,
    phone_verified: bool,
    /// Review pace (#349), on the light call and the full one.
    pace: Vec<pace::Pace>,
    full: Option<FullStatus>,
}

fn build_aggregate(i: AggInput) -> AggResp {
    let (modalities, system_pulse, claude_plan) = match i.full {
        Some(f) => (Some(f.modalities.clone()), Some(Pulse { modalities: f.modalities }), f.claude_plan),
        None => (None, None, None),
    };
    AggResp {
        score: format!("{}/{}", i.goals_met, i.total_goals),
        goals_met: i.goals_met,
        total_goals: i.total_goals,
        satisfied_count: i.goals_met,
        total_count: i.total_goals,
        all_clear: i.goals_met >= i.total_goals,
        components: Comp { walk: i.walked, arabic: i.arabic_met, greek: i.greek_met },
        budget_remaining: i.budget_remaining,
        today_distance_miles: i.today_distance_miles,
        today_steps: i.today_steps,
        vacation_mode_until: i.vacation_mode_until,
        phone_verified: i.phone_verified,
        modalities,
        system_pulse,
        claude_plan,
        pace: i.pace,
    }
}

#[derive(Serialize)] struct StatusResponse { status: String, message: String }
#[derive(Deserialize, Serialize, Debug)] struct Jwks { keys: Vec<JwKey> }
#[derive(Deserialize, Serialize, Debug)] struct JwKey { kid: String, kty: String, alg: String, n: String, e: String }

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    // --- kingdonb/mecris#369: the API reports what is deployed ---
    fn manifest_version(toml: &str) -> String {
        toml.lines().find_map(|l| l.trim().strip_prefix("version = \"").and_then(|r| r.strip_suffix('"')).map(|v| v.to_string())).expect("version line")
    }

    #[test]
    fn test_version_info_reports_package_version_and_provider() {
        let v = serde_json::to_value(version_info("akamai")).unwrap();
        assert_eq!(v, json!({"version": env!("CARGO_PKG_VERSION"), "cloud_provider": "akamai", "dry_run": true}));
    }

    #[test]
    fn test_cron_outcomes_never_write_the_unknown_role() {
        assert_eq!(cloud_role("akamai"), "akamai_functions");
        assert_eq!(cloud_role("fermyon"), "fermyon_cloud");
        for unrecognised in ["", "unknown_cloud", "local", "something_else"] {
            assert_eq!(cloud_role(unrecognised), "akamai_functions", "{unrecognised:?}");
        }
    }

    #[test]
    fn test_same_phone_number_compares_digits_of_plaintexts() {
        assert!(same_phone_number(Some("+15855550100"), "+15855550100"));
        assert!(same_phone_number(Some("+1 (585) 555-0100"), " +15855550100 "), "formatting is not a new number");
        assert!(!same_phone_number(Some("+15855550100"), "+15855550101"), "a different number");
        assert!(!same_phone_number(None, "+15855550100"), "no stored number (or one that does not decrypt)");
        assert!(!same_phone_number(Some(""), "+15855550100"));
        assert!(!same_phone_number(Some("+15855550100"), ""), "clearing the number is a change");
        assert!(same_phone_number(Some(""), ""), "still no number");
    }

    #[test]
    fn test_cargo_and_spin_manifest_versions_agree() {
        // /version reports the Cargo version; releases are named by the Spin manifest.
        assert_eq!(manifest_version(include_str!("../Cargo.toml")), manifest_version(include_str!("../spin.toml")));
    }

    // --- kingdonb/mecris#368: Spin sends WhatsApp templates, never SMS ---
    const STATUS_TEMPLATE: &str = "HX00000000000000000000000000000000";

    #[test]
    fn test_whatsapp_addr_adds_prefix_once() {
        assert_eq!(whatsapp_addr("+15005550006"), "whatsapp:+15005550006");
        assert_eq!(whatsapp_addr("whatsapp:+15005550006"), "whatsapp:+15005550006");
        assert_eq!(whatsapp_addr(" +15005550006 "), "whatsapp:+15005550006");
    }

    #[test]
    fn test_template_form_carries_content_sid_and_json_variables() {
        let vars = verification_variables("123456");
        let body = twilio_template_form("whatsapp:+15005550001", "+15005550006", STATUS_TEMPLATE, &vars);
        let form = parse_form(&body);
        assert_eq!(form_value(&form, "From"), Some("whatsapp:+15005550001"));
        assert_eq!(form_value(&form, "To"), Some("whatsapp:+15005550006"));
        assert_eq!(form_value(&form, "ContentSid"), Some(STATUS_TEMPLATE));
        assert_eq!(form_value(&form, "Body"), None, "a template send has no freeform body");
        let sent: serde_json::Value = serde_json::from_str(form_value(&form, "ContentVariables").unwrap()).unwrap();
        assert_eq!(sent, json!({"1": "Identity", "2": "PENDING", "3": "Code", "4": "123456", "5": "Account"}));
    }

    #[test]
    fn test_walk_reminder_variables_match_python_reminder_service() {
        // services/reminder_service.py fills mecris_status_v2 the same way.
        let vars = walk_reminder_variables("03:15 PM");
        let as_json = template_variables_json(&vars);
        let sent: serde_json::Value = serde_json::from_str(&as_json).unwrap();
        assert_eq!(sent, json!({"1": "Daily Walk", "2": "NOT FOUND", "3": "Boris & Fiona", "4": "EXPECTANT", "5": "03:15 PM"}));
    }

    #[test]
    fn test_whatsapp_config_error_names_what_is_missing() {
        assert_eq!(whatsapp_config_error("whatsapp:+15005550001", STATUS_TEMPLATE), None);
        assert_eq!(whatsapp_config_error("", STATUS_TEMPLATE), Some("whatsapp_sender_not_configured"));
        assert_eq!(whatsapp_config_error("  ", STATUS_TEMPLATE), Some("whatsapp_sender_not_configured"));
        assert_eq!(whatsapp_config_error("whatsapp:+15005550001", ""), Some("whatsapp_template_not_configured"));
    }

    #[test]
    fn test_inbound_channel_follows_the_sender_address() {
        assert_eq!(inbound_channel("whatsapp:+15005550006"), "whatsapp");
        assert_eq!(inbound_channel("+15005550006"), "sms");
    }

    #[test]
    fn test_no_sms_send_path_remains() {
        // SMS is disabled for this account; a plain-body send can only fail.
        let src = include_str!("lib.rs");
        let needle = ["fn send_twilio", "_sms"].concat();
        assert!(!src.contains(&needle), "send_twilio_sms must be removed, not kept as a fallback");
    }

    #[test]
    fn test_message_log_rows_carry_the_new_york_date() {
        // Python and log-message write message_log.date as the America/New_York date; the
        // database clock is GMT, so CURRENT_DATE is tomorrow from 19:00/20:00 New York time.
        let src = include_str!("lib.rs");
        let insert = ["INSERT INTO ", "message_log"].concat();
        let lines: Vec<&str> = src.lines().filter(|l| l.contains(&insert)).collect();
        assert!(lines.len() >= 3, "outbound, walk_ack/inbound and unknown-sender rows: {}", lines.len());
        for l in lines {
            assert!(!l.contains("CURRENT_DATE"), "GMT date in a message_log row: {}", l.trim());
            // log-message dates the row by when the nag was shown, not when it was posted.
            assert!(l.contains("VALUES ((now() AT TIME ZONE 'America/New_York')::DATE,") || l.contains("SELECT ({at} AT TIME ZONE 'America/New_York')::DATE,"), "no New York date: {}", l.trim());
        }
    }

    // --- #363 phase 1: see what happens ---
    fn fn_body<'a>(src: &'a str, sig: &str) -> &'a str {
        let start = src.find(sig).unwrap_or_else(|| panic!("{sig} exists"));
        let body = &src[start..];
        let end = ["\nasync fn ", "\nfn ", "\n#[cfg(test)]"].iter().filter_map(|m| body[1..].find(m)).min().map(|i| i + 1).unwrap_or(body.len());
        &body[..end]
    }

    #[test]
    fn test_phase1_routes_are_wired() {
        let src = include_str!("lib.rs");
        assert!(src.contains("(\"/internal/log-message-event\", &Method::POST) => handle_log_message_event_post(req)"));
        assert!(src.contains("(\"/internal/twilio-status\", &Method::POST) => handle_twilio_status_post(req)"));
    }

    #[test]
    fn test_twilio_routes_share_one_fail_closed_signature_check() {
        let src = include_str!("lib.rs");
        let check = fn_body(src, "async fn twilio_verified_body(");
        assert!(check.contains("twilio_signature_ok("), "the shared check verifies the signature");
        assert!(check.contains("record_refusal(endpoint, outcome::Refusal::BadSignature)"), "and counts refusals");
        assert!(check.contains("text_response(403"), "and answers 403");
        assert!(fn_body(src, "async fn handle_twilio_webhook_post(").contains("twilio_verified_body(req, \"twilio_webhook_url\", \"twilio-webhook\")"));
        assert!(fn_body(src, "async fn handle_twilio_status_post(").contains("twilio_verified_body(req, \"twilio_status_callback_url\", \"twilio-status\")"));
    }

    #[test]
    fn test_outbound_rows_store_the_sid() {
        let src = include_str!("lib.rs");
        let log = fn_body(src, "async fn log_outbound(");
        assert!(log.contains("message_sid, delivery_status, status_updated_at"), "the outbound INSERT stores the SID and initial status");
        let send = fn_body(src, "async fn send_twilio_whatsapp_template(");
        assert!(send.contains("events::parse_send_receipt("), "the send reads Twilio's answer");
        assert!(send.contains("events::with_status_callback("), "and adds StatusCallback when configured");
    }

    #[test]
    fn test_heartbeat_stores_notifications_enabled() {
        let src = include_str!("lib.rs");
        let hb = fn_body(src, "async fn handle_heartbeat_post(");
        assert!(hb.contains("events::heartbeat_notifications_enabled("));
        assert!(hb.contains("notifications_checked_at = now()"));
    }

    #[test]
    fn test_heartbeat_stores_last_status() {
        let src = include_str!("lib.rs");
        let hb = fn_body(src, "async fn handle_heartbeat_post(");
        assert!(hb.contains("events::heartbeat_status(&b)"), "#395: the heartbeat reads last_status");
        assert!(hb.contains("SET last_status = $1, last_error = $2 WHERE user_id = $3 AND role = $4"));
    }

    // --- Internal endpoints: fail closed, no published key, callers that can actually authenticate ---
    /// The router's decision for a caller. `signed_in_user` is kept to show it no longer matters:
    /// internal_request_check never looks at the bearer.
    fn internal_caller_ok(cfg: &str, header_key: Option<&str>, query_key: Option<&str>, _signed_in_user: bool) -> bool {
        outcome::check_internal_key(cfg, header_key, query_key).is_ok()
    }

    #[test]
    fn test_internal_caller_unconfigured_key_fails_closed() {
        assert!(!internal_caller_ok("", None, None, false));
        assert!(!internal_caller_ok("", Some(""), Some(""), false));
        assert!(!internal_caller_ok("", Some("anything"), None, false));
    }

    #[test]
    fn test_internal_caller_published_key_is_burned() {
        // "test-internal-key" was committed to a public repo; it must never authorize again.
        assert!(!internal_caller_ok("test-internal-key", Some("test-internal-key"), None, false));
        assert!(!internal_caller_ok("test-internal-key", None, Some("test-internal-key"), false));
    }

    #[test]
    fn test_internal_caller_header_key() {
        assert!(internal_caller_ok("s3cret-value", Some("s3cret-value"), None, false));
        assert!(!internal_caller_ok("s3cret-value", Some("s3cret-valuX"), None, false));
        assert!(!internal_caller_ok("s3cret-value", Some("s3cret"), None, false));
        assert!(!internal_caller_ok("s3cret-value", None, None, false));
    }

    #[test]
    fn test_internal_caller_query_key_for_platform_cron() {
        // Akamai cron can only set path and query, never headers.
        assert!(internal_caller_ok("s3cret-value", None, Some("s3cret-value"), false));
        assert!(!internal_caller_ok("s3cret-value", None, Some("wrong"), false));
    }

    #[test]
    fn test_internal_caller_signed_in_user_without_key_is_refused() {
        // v0.3.0: the cron endpoints take the cron key only. The phone no longer calls
        // them, and a signed-in user's bearer must not start the all-users loop.
        assert!(!internal_caller_ok("", None, None, true));
        assert!(!internal_caller_ok("s3cret-value", None, None, true));
        assert!(!internal_caller_ok("s3cret-value", Some("wrong"), None, true));
        assert!(internal_caller_ok("s3cret-value", Some("s3cret-value"), None, true));
    }

    #[test]
    fn test_query_param_extracts_and_decodes() {
        assert_eq!(query_param(Some("key=abc%2B1&x=2"), "key").as_deref(), Some("abc+1"));
        assert_eq!(query_param(Some("x=2"), "key"), None);
        assert_eq!(query_param(None, "key"), None);
    }

    // --- Twilio webhook requests must carry a valid X-Twilio-Signature ---
    // Vector from Twilio's "Validating Signatures from Twilio" documentation.
    const TW_DOC_URL: &str = "https://mycompany.com/myapp.php?foo=1&bar=2";
    const TW_DOC_BODY: &str = "Digits=1234&To=%2B18005551212&From=%2B12349013030&Caller=%2B12349013030&CallSid=CA1234567890ABCDE";
    const TW_DOC_SIG: &str = "0/KCTR6DLpKmkAf8muzZqo1nDgQ=";
    const TW_HOOK_URL: &str = "https://example.test/internal/twilio-webhook";
    const TW_HOOK_BODY: &str = "To=whatsapp%3A%2B15005550001&Body=Yes+please&From=whatsapp%3A%2B15005550006";
    const TW_HOOK_SIG: &str = "hLQ9nMt/o7XZdRoX5kXYLSDNLfU=";

    #[test]
    fn test_parse_form_decodes_plus_and_percent() {
        let f = parse_form(TW_HOOK_BODY);
        assert_eq!(form_value(&f, "Body"), Some("Yes please"));
        assert_eq!(form_value(&f, "From"), Some("whatsapp:+15005550006"));
        assert_eq!(form_value(&f, "Missing"), None);
    }

    #[test]
    fn test_twilio_signature_matches_documented_vector() {
        assert_eq!(twilio_signature("12345", TW_DOC_URL, &parse_form(TW_DOC_BODY)), TW_DOC_SIG);
    }

    #[test]
    fn test_twilio_signature_ok_accepts_valid_request() {
        assert!(twilio_signature_ok("12345", TW_DOC_URL, TW_DOC_BODY, Some(TW_DOC_SIG)));
        assert!(twilio_signature_ok("test-token", TW_HOOK_URL, TW_HOOK_BODY, Some(TW_HOOK_SIG)));
    }

    #[test]
    fn test_twilio_signature_ok_rejects_missing_or_malformed_header() {
        assert!(!twilio_signature_ok("test-token", TW_HOOK_URL, TW_HOOK_BODY, None));
        assert!(!twilio_signature_ok("test-token", TW_HOOK_URL, TW_HOOK_BODY, Some("")));
        assert!(!twilio_signature_ok("test-token", TW_HOOK_URL, TW_HOOK_BODY, Some("not base64!")));
    }

    #[test]
    fn test_twilio_signature_ok_rejects_tampering() {
        let forged_from = TW_HOOK_BODY.replace("15005550006", "15005550007");
        assert!(!twilio_signature_ok("test-token", TW_HOOK_URL, &forged_from, Some(TW_HOOK_SIG)));
        assert!(!twilio_signature_ok("other-token", TW_HOOK_URL, TW_HOOK_BODY, Some(TW_HOOK_SIG)));
        assert!(!twilio_signature_ok("test-token", "https://evil.test/internal/twilio-webhook", TW_HOOK_BODY, Some(TW_HOOK_SIG)));
    }

    #[test]
    fn test_twilio_signature_ok_fails_closed_without_token_or_url() {
        // An unconfigured deployment must reject, not accept, webhook posts.
        let empty_key_sig = twilio_signature("", TW_HOOK_URL, &parse_form(TW_HOOK_BODY));
        assert!(!twilio_signature_ok("", TW_HOOK_URL, TW_HOOK_BODY, Some(&empty_key_sig)));
        assert!(!twilio_signature_ok("test-token", "", TW_HOOK_BODY, Some(TW_HOOK_SIG)));
    }

    #[test]
    fn test_walk_ack_reads_only_the_body_field() {
        assert!(is_walk_ack(&parse_form(TW_HOOK_BODY)));
        assert!(is_walk_ack(&parse_form("Body=yes")));
        assert!(!is_walk_ack(&parse_form("Body=no&ProfileName=Yesenia")));
        assert!(!is_walk_ack(&parse_form("From=%2B15005550006")));
    }

    #[test]
    fn test_walk_ack_needs_yes_as_a_whole_word() {
        // A match pushes +1 to the walk goal, so 'yesterday' must not count (#369).
        assert!(is_walk_ack(&parse_form("Body=yes")));
        assert!(is_walk_ack(&parse_form("Body=Yes%21")));
        assert!(is_walk_ack(&parse_form("Body=ok+YES+done")));
        assert!(!is_walk_ack(&parse_form("Body=yesterday")));
        assert!(!is_walk_ack(&parse_form("Body=eyes")));
        assert!(!is_walk_ack(&parse_form("Body=YESSS")));
        assert!(!is_walk_ack(&parse_form("Body=ok")));
    }

    // --- #358 slice: Android parses every verification response as a SyncResponse object ---
    const STATUS_CONTRACT: &str = include_str!("../../../contracts/spin_status_response.json");

    #[test]
    fn test_verification_sent_body_matches_the_status_contract() {
        let want: serde_json::Value = serde_json::from_str(STATUS_CONTRACT).unwrap();
        let got: serde_json::Value = serde_json::from_str(&verification_sent_body().unwrap()).unwrap();
        assert_eq!(got, want);
    }

    #[test]
    fn test_phone_verified_body_is_a_status_object() {
        let got: serde_json::Value = serde_json::from_str(&phone_verified_body().unwrap()).unwrap();
        assert_eq!(got, json!({"status": "success", "message": "Phone verified"}));
    }

    // --- kingdonb/mecris#167: Twilio failures are summarized without PII ---
    const TWILIO_21211: &str = r#"{"code": 21211, "message": "The 'To' number +15551234567 is not a valid phone number.", "more_info": "https://www.twilio.com/docs/errors/21211", "status": 400}"#;

    #[test]
    fn test_twilio_failure_summary_keeps_status_and_code() {
        assert_eq!(twilio_failure_summary(400, TWILIO_21211), "twilio_http_400 code=21211");
    }

    #[test]
    fn test_twilio_failure_summary_never_contains_phone() {
        assert!(!twilio_failure_summary(400, TWILIO_21211).contains("5551234567"));
        assert!(!twilio_failure_summary(502, "upstream said +15551234567").contains("5551234567"));
    }

    #[test]
    fn test_twilio_failure_summary_non_json_body_is_status_only() {
        assert_eq!(twilio_failure_summary(502, "<html>Bad Gateway</html>"), "twilio_http_502");
    }

    #[test]
    fn test_twilio_failure_summary_string_code_is_dropped() {
        assert_eq!(twilio_failure_summary(400, r#"{"code": "21211 +15551234567"}"#), "twilio_http_400");
    }

    #[test]
    fn push_answers_sort_into_stored_retry_and_final() {
        for ok in [200, 201, 422] { assert_eq!(push_result(ok), None, "{ok}"); }
        for again in [408, 429, 500, 502, 503] { assert_eq!(push_result(again), Some(PushError::Retry), "{again}"); }
        for no in [301, 400, 401, 404] { assert_eq!(push_result(no), Some(PushError::Final), "{no}"); }
    }

    #[test]
    fn only_a_spelled_out_no_is_a_live_run() {
        for q in ["dry_run=1", "dry_run=true", "dry_run=True", "dry_run=yes", "dry_run", "key=x&dry_run="] { assert!(is_dry_run(Some(q)), "{q}"); }
        for q in ["dry_run=0", "dry_run=False", "key=x", ""] { assert!(!is_dry_run(Some(q)), "{q}"); }
        assert!(!is_dry_run(None));
    }

    // --- kingdonb/mecris#337: html-escape 0.3 still decodes the Clozemaster dashboard props ---
    #[test]
    fn test_clozemaster_react_props_sample_decodes() {
        let html = r#"<div id="app" data-react-props="{&quot;languagePairings&quot;:[{&quot;id&quot;:123,&quot;slug&quot;:&quot;ara-eng&quot;,&quot;numReadyForReview&quot;:42,&quot;score&quot;:1000,&quot;numPointsToday&quot;:32},{&quot;id&quot;:&quot;456&quot;,&quot;slug&quot;:&quot;ell-eng&quot;,&quot;numReadyForReview&quot;:0}],&quot;title&quot;:&quot;Fluent &amp; Friends &#39;24 &lt;3&quot;}"></div><meta name="csrf-token" content="abc">"#;
        let props = scrape::dashboard_props(html).expect("props decode");
        let pairings = props["languagePairings"].as_array().unwrap();
        assert_eq!(pairings.len(), 2);
        assert_eq!(pairings[0]["slug"], "ara-eng");
        assert_eq!(pairings[0]["numReadyForReview"], 42);
        assert_eq!(pairings[1]["id"], "456");
        assert_eq!(props["title"], "Fluent & Friends '24 <3");
        assert!(scrape::dashboard_props("<html>no props here</html>").is_err());
    }

    // ---- Task 000617: Beeminder due-today (Python twin: services/beeminder_road.py) ----

    fn fullroad_fixture() -> serde_json::Value {
        json!([
            [20260928, 100.0, -2.0],
            [20260929, 98.0, -2.0],
            [20260930, 96.0, -2.0],
            [20261001, 94.0, -2.0],
            [20261002, 92.0, -2.0]
        ])
    }

    #[test]
    fn test_road_exact_day_match() {
        assert_eq!(road_value_today(Some(&fullroad_fixture()), Some(20261001)), Some(94.0));
    }

    #[test]
    fn test_road_missing_day_falls_back_to_last_row_rate_across_month_boundary() {
        // Road spans only through Sep 30; Oct 1 extrapolates 96 - 2*1 = 94.
        // Daystamps never subtract linearly (20261001 - 20260930 == 71) — the
        // helper must convert to real dates.
        let partial = json!([[20260928, 100.0, -2.0], [20260929, 98.0, -2.0], [20260930, 96.0, -2.0]]);
        assert_eq!(road_value_today(Some(&partial), Some(20261001)), Some(94.0));
    }

    #[test]
    fn test_road_before_first_row_returns_first_value() {
        assert_eq!(road_value_today(Some(&fullroad_fixture()), Some(20260901)), Some(100.0));
    }

    #[test]
    fn test_road_without_last_row_rate_extends_flat() {
        let flat = json!([[20260928, 100.0, -2.0], [20260929, 98.0]]);
        assert_eq!(road_value_today(Some(&flat), Some(20261001)), Some(98.0));
    }

    #[test]
    fn test_road_missing_or_malformed_returns_none() {
        assert_eq!(road_value_today(None, Some(20261001)), None);
        assert_eq!(road_value_today(Some(&json!([])), Some(20261001)), None);
        assert_eq!(road_value_today(Some(&json!([[20261001]])), Some(20261001)), None);
        assert_eq!(road_value_today(Some(&json!([["garbage", "x"]])), Some(20261001)), None);
    }

    #[test]
    fn test_road_accepts_string_and_dashed_daystamps() {
        assert_eq!(road_value_today(Some(&json!([["2026-10-01", 86.0, -4.0]])), Some(20261001)), Some(86.0));
        assert_eq!(road_value_today(Some(&json!([["20261001", 86.0, -4.0]])), Some(20261001)), Some(86.0));
    }

    #[test]
    fn test_road_none_daystamp_returns_none() {
        assert_eq!(road_value_today(Some(&fullroad_fixture()), None), None);
    }

    #[test]
    fn test_road_epoch_timestamps_and_interpolation() {
        // 1789747200 is 2026-09-18 12:00 EDT (val=397, rate=0)
        // 1791129600 is 2026-10-04 12:00 EDT (val=0, rate=-23.92)
        let epoch_road = json!([
            [1789747200, 397.0, 0.0],
            [1791129600, 0.0, -23.92]
        ]);
        // On 2026-10-01 (3 days before 2026-10-04): 0 - (-23.92 * 3) = 71.76
        let val = road_value_today(Some(&epoch_road), Some(20261001)).unwrap();
        assert_eq!((val * 100.0).round() / 100.0, 71.76);
    }

    #[test]
    fn test_due_incident_fixture_do_less() {
        // The 2026-10-01 reviewstack state: cur=257, road limit today=86, yaw=-1.
        assert_eq!(beeminder_due_today_value(Some(-1.0), 257.0, Some(86.0), None), 171);
    }

    #[test]
    fn test_due_reviewstack_live_incident_due_is_160() {
        // Reviewstack live incident: curval=246, safebump=86.04, safebuf=0, yaw=-1 -> due=160
        assert_eq!(beeminder_due_today_value(Some(-1.0), 246.0, Some(86.04), Some(0)), 160);
    }

    #[test]
    fn test_due_safebuf_ge_one_enforces_zero_due() {
        assert_eq!(beeminder_due_today_value(Some(-1.0), 246.0, Some(86.04), Some(1)), 0);
        assert_eq!(beeminder_due_today_value(Some(1.0), 50.0, Some(100.0), Some(2)), 0);
    }

    #[test]
    fn test_due_do_less_already_on_good_side_owes_zero() {
        assert_eq!(beeminder_due_today_value(Some(-1.0), 80.0, Some(86.0), None), 0);
        assert_eq!(beeminder_due_today_value(Some(-1.0), 86.0, Some(86.0), None), 0);
    }

    #[test]
    fn test_due_do_more_sign_convention() {
        assert_eq!(beeminder_due_today_value(Some(1.0), 50.0, Some(60.0), None), 10);
        assert_eq!(beeminder_due_today_value(Some(1.0), 65.0, Some(60.0), None), 0);
    }

    #[test]
    fn test_due_fractional_demand_ceils_upward() {
        // Road at 86.37: flooring would leave the do-less datapoint above the road.
        assert_eq!(beeminder_due_today_value(Some(-1.0), 257.0, Some(86.37), None), 171);
    }

    #[test]
    fn test_due_missing_yaw_or_road_fabricates_nothing() {
        assert_eq!(beeminder_due_today_value(None, 257.0, Some(86.0), None), 0);
        assert_eq!(beeminder_due_today_value(Some(-1.0), 257.0, None, None), 0);
    }

    #[test]
    fn test_effective_targets_incident_regression() {
        // 2026-10-01: cur=257, tom=0, 2x lever (14d), done=0, Beeminder due=171
        // -> remaining 171 (not the pump's 18), quota 171, goal NOT met.
        let (quota, remaining, met) = effective_targets(257, 0, 2.0, 0, 171);
        assert_eq!(remaining, 171);
        assert_eq!(quota, 171);
        assert!(!met);
    }

    #[test]
    fn test_effective_targets_pump_quota_dominates_when_larger() {
        // Quota 40 (e.g. Maintenance floor) > due 5 -> max(), not replacement.
        let (quota, remaining, met) = effective_targets(0, 40, 1.0, 0, 5);
        assert_eq!(remaining, 40);
        assert_eq!(quota, 40);
        assert!(!met);
    }

    #[test]
    fn test_effective_targets_no_due_preserves_pump_semantics() {
        // Languages without a Beeminder slug always have due 0: behavior unchanged.
        let (quota, remaining, met) = effective_targets(257, 0, 2.0, 0, 0);
        assert_eq!(remaining, 18); // 257 / 14 = 18
        assert_eq!(quota, 18);
        assert!(!met);
        // Pump met + due 0 -> met (constructive interference satisfied both).
        let (_, _, met_done) = effective_targets(257, 0, 2.0, 18, 0);
        assert!(met_done);
        // Pump met but Beeminder still due -> not met.
        let (_, _, met_beem) = effective_targets(257, 0, 2.0, 18, 171);
        assert!(!met_beem);
        assert_eq!(effective_targets(257, 0, 2.0, 18, 171).1, 171);
    }

    #[test]
    fn test_effective_targets_quota_stable_as_cards_complete() {
        // Start of day: quota 171. After 50 cards + sync (cur 207, due 121): still 171.
        let (quota0, _, _) = effective_targets(257, 0, 2.0, 0, 171);
        let (quota50, _, _) = effective_targets(207, 0, 2.0, 50, 121);
        assert_eq!(quota0, 171);
        assert_eq!(quota50, 171);
    }

    #[test]
    fn test_effective_targets_maintenance_no_goal_unchanged() {
        // Maintenance (1x) with debt but zero liability: pump says not met until the
        // debt clears; due=0 keeps that verdict (conservative case unchanged).
        let (_, _, met_debt) = effective_targets(28, 0, 1.0, 5, 0);
        assert!(!met_debt);
        let (_, _, met_clear) = effective_targets(0, 0, 1.0, 0, 0);
        assert!(met_clear); // vacuous success
    }

    // --- #213: POST /internal/log-message ---
    fn utc(s: &str) -> chrono::DateTime<chrono::Utc> { chrono::DateTime::parse_from_rfc3339(s).unwrap().with_timezone(&chrono::Utc) }

    #[test]
    fn test_log_message_accepts_the_three_nag_types() {
        let now = utc("2026-11-14T20:00:00Z");
        for ty in ["walk_reminder", "arabic_pressure", "greek_reminder"] {
            let body = json!({"type": ty, "channel": "android_native"}).to_string();
            assert_eq!(validate_log_message(body.as_bytes(), now), Ok(LogMessage { ty, age_secs: 0 }), "{ty}");
        }
    }

    #[test]
    fn test_log_message_refuses_other_types_and_bad_bodies() {
        let now = utc("2026-11-14T20:00:00Z");
        for body in [
            json!({"type": "phone_verification", "channel": "android_native"}).to_string(),
            json!({"type": "walk_ack"}).to_string(),
            json!({"type": "WALK_REMINDER"}).to_string(),
            json!({"type": 3}).to_string(),
            json!({"channel": "android_native"}).to_string(),
            json!(["walk_reminder"]).to_string(),
            "type=walk_reminder".to_string(),
            String::new(),
        ] {
            assert!(validate_log_message(body.as_bytes(), now).is_err(), "{body}");
        }
    }

    #[test]
    fn test_log_message_clamps_sent_at_to_the_last_24_hours() {
        let now = utc("2026-11-14T20:00:00Z");
        let age = |sent_at: serde_json::Value| validate_log_message(json!({"type": "walk_reminder", "channel": "android_native", "sent_at": sent_at}).to_string().as_bytes(), now).map(|m| m.age_secs);
        assert_eq!(age(json!("2026-11-14T19:58:30Z")), Ok(90));
        assert_eq!(age(json!("2026-11-14T19:58:30.123456Z")), Ok(89), "whole seconds, rounded down");
        assert_eq!(age(json!("2026-11-14T14:58:30-05:00")), Ok(90), "offsets are honoured");
        assert_eq!(age(json!("2026-11-13T20:00:00Z")), Ok(86_400), "exactly 24 h old is kept");
        assert_eq!(age(json!("2026-11-13T19:59:59Z")), Ok(0), "older than 24 h is stamped now");
        assert_eq!(age(json!("2026-11-14T20:00:01Z")), Ok(0), "the future is stamped now");
        assert_eq!(age(json!("yesterday")), Ok(0));
        assert_eq!(age(json!(1731614400)), Ok(0));
        assert_eq!(age(serde_json::Value::Null), Ok(0));
    }

    #[test]
    fn test_log_message_ignores_channel_and_content() {
        // The channel is fixed to android_native and nothing from the body is stored but the type.
        let now = utc("2026-11-14T20:00:00Z");
        let body = json!({"type": "greek_reminder", "channel": "whatsapp", "status": "sent", "content": "hello"}).to_string();
        assert_eq!(validate_log_message(body.as_bytes(), now), Ok(LogMessage { ty: "greek_reminder", age_secs: 0 }));
    }

    // --- #188: real darkness, honest weather ---
    #[test]
    fn test_weather_report_is_honest_about_weather_and_real_about_the_sun() {
        let now = utc("2026-11-14T22:30:00Z"); // 17:30 EST
        let w = serde_json::to_value(weather_report(now, solar::DEFAULT_LAT, solar::DEFAULT_LON)).unwrap();
        // Every field Android's WeatherHeuristicResponseDto reads, plus recommendation.
        for k in ["is_walk_appropriate", "conditions", "description", "temperature", "sunrise", "sunset", "is_dark", "now_epoch", "data_ts", "recommendation"] {
            assert!(w.get(k).is_some(), "missing {k}");
        }
        assert_eq!(w["conditions"], "unknown");
        assert_eq!(w["is_walk_appropriate"], true);
        assert_eq!(w["temperature"], serde_json::Value::Null, "no made-up temperature");
        assert_eq!(w["is_dark"], true);
        assert_eq!(w["now_epoch"], now.timestamp());
        assert_eq!(w["data_ts"], now.timestamp());
        let (rise, set) = solar::sun_times(chrono::NaiveDate::from_ymd_opt(2026, 11, 14).unwrap(), solar::DEFAULT_LAT, solar::DEFAULT_LON).unwrap();
        assert_eq!((w["sunrise"].as_i64().unwrap(), w["sunset"].as_i64().unwrap()), (rise, set));
        assert!(!w["recommendation"].as_str().unwrap().is_empty());

        let noon = utc("2026-11-14T17:00:00Z");
        let w = weather_report(noon, solar::DEFAULT_LAT, solar::DEFAULT_LON);
        assert!(!w.is_dark);
        assert_ne!(w.recommendation, weather_report(now, solar::DEFAULT_LAT, solar::DEFAULT_LON).recommendation, "dark and light read differently");
    }

    // --- #344 / #346: aggregate-status?full=true, the v0.3.0 shape ---
    const AGG_CONTRACT: &str = include_str!("../../../contracts/spin_aggregate_status_full.json");

    fn contract_input(full: bool) -> AggInput {
        let m = |role: &str, status: &str, last_seen: &str, mins: u64, last_status: Option<&str>| pulse::Modality { role: role.into(), status: status.into(), last_seen: last_seen.into(), minutes_since: mins, last_status: last_status.map(String::from) };
        let now = utc("2026-11-14T20:00:00Z");
        let reading = claude_plan::Reading {
            plan: Some("ultra".into()), verified: Some(false), source: Some("manual".into()), observed_at: utc("2026-11-14T19:00:00Z"),
            windows: claude_plan::parse_windows(r#"[{"kind":"weekly_all","pct_used":62.4,"resets_at":"2026-11-16T09:00:00+00:00"},{"kind":"session","pct_used":20.0,"resets_at":"2026-11-14T23:00:00+00:00"}]"#),
        };
        AggInput {
            walked: true, arabic_met: false, greek_met: false, goals_met: 1, total_goals: 3,
            budget_remaining: 0.0, today_distance_miles: 1.42, today_steps: 4210,
            vacation_mode_until: None, phone_verified: false,
            pace: pace::pace_for_goals(&[("ARABIC".into(), 42, 35), ("GREEK".into(), 0, 0)], now),
            full: full.then(|| FullStatus {
                modalities: vec![
                    m("ANDROID CLIENT", "healthy", "2026-11-14 19:18:02.41+00", 42, None),
                    m("AKAMAI FUNCTIONS", "healthy", "2026-11-14 19:00:01.07+00", 60, Some("ok")),
                    m("MCP SERVER", "offline", "2026-11-14 12:02:44.9+00", 477, None),
                    m("GHOST", "paused", "2026-10-30 03:12:10+00", 22367, None),
                ],
                claude_plan: Some(claude_plan::summarize(Some(&reading), now, Some(60))),
            }),
        }
    }

    #[test]
    fn test_aggregate_full_matches_the_contract() {
        let want: serde_json::Value = serde_json::from_str(AGG_CONTRACT).unwrap();
        let got = serde_json::to_value(build_aggregate(contract_input(true))).unwrap();
        assert_eq!(got, want);
    }

    #[test]
    fn test_aggregate_full_with_no_claude_reading_is_null_not_an_error() {
        let mut input = contract_input(true);
        input.full.as_mut().unwrap().claude_plan = None;
        let got = serde_json::to_value(build_aggregate(input)).unwrap();
        assert_eq!(got["claude_plan"], serde_json::Value::Null);
        assert!(got["pace"].is_array());
    }

    #[test]
    fn test_aggregate_full_carries_a_status_line_reading_unchanged() {
        // #383: a claude_code_cli reading, minutes old, UTC resets, fractional pct, no weekly_fable.
        let now = utc("2026-11-14T20:00:00Z");
        let reading = claude_plan::Reading {
            plan: Some("ultra".into()), verified: Some(false), source: Some("claude_code_cli".into()), observed_at: utc("2026-11-14T19:53:00.5Z"),
            windows: claude_plan::parse_windows(r#"[{"kind":"weekly_all","pct_used":23.5,"resets_at":"2026-11-16T09:00:00+00:00"},{"kind":"session","pct_used":30.0,"resets_at":"2026-11-14T19:50:00-05:00"}]"#),
        };
        let mut input = contract_input(true);
        input.full.as_mut().unwrap().claude_plan = Some(claude_plan::summarize(Some(&reading), now, Some(6)));
        let got = serde_json::to_value(build_aggregate(input)).unwrap();
        let cp = &got["claude_plan"];
        assert_eq!(cp["source"], "claude_code_cli");
        assert_eq!(cp["age_minutes"], 6);
        assert_eq!(cp["state"], "available");
        assert_eq!(cp["summary_line"], "Claude: available (24% weekly, resets Mon 4:00 AM)");
        assert_eq!(cp["windows"][0]["pct_used"].as_f64(), Some(23.5));
        assert_eq!(cp["windows"][1]["resets_at"], "2026-11-14T19:50:00-05:00", "resets_at is passed through as stored");
        assert_eq!(cp["windows"][1]["fresh"], true, "19:50 New York is 00:50 UTC, after now");
    }

    // --- #349: the phone's nag workers make the light call, so pace is on both paths ---
    #[test]
    fn test_aggregate_light_still_carries_pace() {
        let got = serde_json::to_value(build_aggregate(contract_input(false))).unwrap();
        let want: serde_json::Value = serde_json::from_str(AGG_CONTRACT).unwrap();
        assert_eq!(got["pace"], want["pace"], "pace without ?full=true");
        for full_only in ["claude_plan", "modalities", "system_pulse"] {
            assert_eq!(got[full_only], serde_json::Value::Null, "{full_only} stays full-only");
        }
    }

    // --- 2026-12-20: the MCP leader beats every 30 min so Neon can scale to zero ---
    #[test]
    fn test_health_home_server_window_follows_the_pulse_contract() {
        let src = include_str!("lib.rs");
        let start = src.find("async fn handle_health_get(").expect("handle_health_get exists");
        let body = &src[start..];
        let body = &body[..body[1..].find("\nasync fn ").map(|i| i + 1).unwrap_or(body.len())];
        assert!(!body.contains("90 seconds"), "home_server_active must not use the old 90-second window");
        assert!(body.contains("pulse::HOME_SERVER_FRESH_MINUTES"), "home_server_active reads the contract's leader limit");
    }

    // --- #346: only a cron run stamps the cloud role, so 'offline' means the cron stopped ---
    #[test]
    fn test_health_check_writes_no_cloud_heartbeat() {
        let src = include_str!("lib.rs");
        let start = src.find("async fn handle_health_get(").expect("handle_health_get exists");
        let body = &src[start..];
        let body = &body[..body[1..].find("\nasync fn ").map(|i| i + 1).unwrap_or(body.len())];
        assert!(!body.contains("register_cloud_heartbeat"), "GET /health must not bump the cloud heartbeat");
        assert!(!body.contains("INSERT INTO scheduler_election"), "GET /health must not write scheduler_election");
        assert!(!body.contains("UPDATE scheduler_election"), "GET /health must not write scheduler_election");
    }

    /// A vacation pauses the walk reminder; it does not mark goals done (owner decision
    /// 2026-12-25, .speckit/features/human-centric-notifications/specify.md).
    #[test]
    fn test_vacation_does_not_mark_goals_done() {
        let mut input = contract_input(false);
        input.vacation_mode_until = Some("2099-11-20T12:00:00Z".into());
        let got = serde_json::to_value(build_aggregate(input)).unwrap();
        assert_eq!(got["all_clear"], false);
        assert_eq!(got["vacation_mode_until"], "2099-11-20T12:00:00Z", "the date is still reported");
    }

    // --- burned_today baseline: yesterday's last reading (Python twin in lockstep) ---
    #[test]
    fn test_helix_start_of_day_prefers_last_reading_before_today() {
        // Live log 2026-12-09: 583.8259 at 23:43 ET, today's first 582.5235 at 00:21 ET.
        assert_eq!(helix_start_of_day(Some(583.8259), Some(582.5235)), Some(583.8259));
        assert_eq!(helix_start_of_day(None, Some(582.5235)), Some(582.5235));
        assert_eq!(helix_start_of_day(None, None), None);
    }

    #[test]
    fn test_helix_burned_today_counts_the_midnight_gap() {
        // $0.77 read with today's first reading as baseline; the real spend was $2.07.
        assert_eq!(helix_burned_today(Some(583.8259), 581.7532), (Some(2.0727), false));
        // A rise is a top-up: flagged, never negative spend.
        assert_eq!(helix_burned_today(Some(500.0), 600.0), (Some(0.0), true));
        assert_eq!(helix_burned_today(None, 581.7532), (None, false));
    }

    #[test]
    fn test_helix_request_reports_burned_today_from_yesterdays_baseline() {
        let src = include_str!("lib.rs");
        let q = fn_body(src, "async fn fetch_helix_start_of_day(");
        let before = q.find("day < $2").expect("reads the last reading before today");
        let first = q.find("day = $2").expect("falls back to today's first reading");
        assert!(before < first, "yesterday's last reading is the baseline, today's first only the fallback");
        let h = fn_body(src, "async fn handle_helix_balance_request_post(");
        assert!(h.contains("burned_today"), "the edge response carries burned_today");
    }
}
