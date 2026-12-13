//! igfast — the fast half of InstaBaileys.
//!
//! Python keeps the session, the rules and the risk budget. This binary does
//! the heavy part: it walks Instagram's cursor-paged connection lists at full
//! speed, parses the raw JSON without building a single Python object, and
//! writes the result straight to a file.
//!
//! Why a separate binary instead of a Python extension? Because it has to be
//! optional. The bot works exactly the same when this file is missing — it
//! just falls back to the slower pure-Python path. No build step, no compiler,
//! no surprises on a small server.
//!
//! Protocol: one JSON request on stdin (or in a file given as the first
//! argument), one JSON response on stdout. The request looks like this::
//!
//! ```json
//! {
//!   "op": "list_followers",
//!   "user_id": "123456",
//!   "out": "state/scan/followers.jsonl",
//!   "count": 200,
//!   "session": {"sessionid": "...", "app_id": "...", "user_agent": "..."}
//! }
//! ```

use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::fs::{File, OpenOptions};
use std::io::{BufWriter, Read, Write};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};

const API: &str = "https://i.instagram.com/api/v1";

// ----------------------------------------------------------------- request

#[derive(Deserialize, Default, Clone)]
struct Session {
    #[serde(default)]
    sessionid: String,
    #[serde(default)]
    csrftoken: String,
    #[serde(default)]
    app_id: String,
    #[serde(default)]
    user_agent: String,
    #[serde(default)]
    ig_www_claim: String,
    /// The whole cookie jar, already joined by Python.
    #[serde(default)]
    cookie: String,
    /// The reading session: two cookies and five headers.
    ///
    /// A read does not have to prove it is the phone app, and when it
    /// tries, Instagram charges it for the proof. The same page answers
    /// in about 1.2 seconds this way and in 6.5 to 9.5 seconds with the
    /// full fingerprint - and after a while the full fingerprint is
    /// answered with an empty list.
    #[serde(default)]
    read_cookie: String,
    #[serde(default)]
    read_headers: HashMap<String, String>,
    #[serde(default)]
    proxy: String,
    /// The device headers of the live client — the same phone.
    ///
    /// This is the whole difference between the engine looking like the
    /// library and looking like a stranger who stole a cookie: device
    /// id, android id, family device id, timezone, capabilities, the nav
    /// chain, the app version and the rest.
    #[serde(default)]
    headers: HashMap<String, String>,
    /// The Authorization header of the live client.
    #[serde(default)]
    authorization: String,
    /// The device uuid and the android device id, for the action payloads.
    #[serde(default)]
    uuid: String,
    #[serde(default)]
    device_id: String,
    /// Our own user id, for the action payloads.
    #[serde(default)]
    own_user_id: String,
}

#[derive(Deserialize, Default)]
struct Request {
    #[serde(default)]
    op: String,
    #[serde(default)]
    kind: String,
    #[serde(default)]
    session: Session,
    #[serde(default)]
    user_id: String,
    #[serde(default)]
    user_ids: Vec<String>,
    #[serde(default)]
    targets: Vec<String>,
    #[serde(default)]
    out: String,
    #[serde(default)]
    count: usize,
    #[serde(default)]
    concurrency: usize,
    #[serde(default)]
    timeout: u64,
    #[serde(default)]
    max_pages: usize,
    #[serde(default)]
    delay_ms: u64,
    /// A longer pause every so many pages.
    #[serde(default)]
    breather_every: usize,
    /// How long that longer pause is, in milliseconds.
    #[serde(default)]
    breather_ms: u64,
    #[serde(default)]
    follower_file: String,
    #[serde(default)]
    following_file: String,
    #[serde(default)]
    out_nonfollowers: String,
    #[serde(default)]
    out_mutuals: String,
    #[serde(default)]
    out_fans: String,
}

// -------------------------------------------------------------------- user

#[derive(Clone, Default, serde::Serialize)]
struct User {
    pk: String,
    username: String,
    full_name: String,
    is_private: bool,
    is_verified: bool,
    /// Do we follow them?
    following: bool,
    /// Do they follow us?
    followed_by: bool,
}

fn parse_user(v: &Value) -> Option<User> {
    let pk = match v.get("pk") {
        Some(Value::Number(n)) => n.to_string(),
        Some(Value::String(s)) => s.clone(),
        _ => return None,
    };
    let username = v
        .get("username")
        .and_then(|x| x.as_str())
        .unwrap_or_default()
        .to_string();
    let full_name = v
        .get("full_name")
        .and_then(|x| x.as_str())
        .unwrap_or_default()
        .to_string();
    let status = v.get("friendship_status");
    let following = status
        .and_then(|s| s.get("following"))
        .and_then(|x| x.as_bool())
        .unwrap_or(false);
    let followed_by = status
        .and_then(|s| s.get("followed_by"))
        .and_then(|x| x.as_bool())
        .unwrap_or(false);
    Some(User {
        pk,
        username,
        full_name,
        is_private: v
            .get("is_private")
            .and_then(|x| x.as_bool())
            .unwrap_or(false),
        is_verified: v
            .get("is_verified")
            .and_then(|x| x.as_bool())
            .unwrap_or(false),
        following,
        followed_by,
    })
}

// ------------------------------------------------------------------- agent

struct Engine {
    agent: ureq::Agent,
    session: Session,
}

impl Engine {
    fn new(session: &Session, timeout: u64) -> Result<Self, String> {
        let mut builder = ureq::AgentBuilder::new()
            .timeout(Duration::from_secs(timeout.max(1)))
            .redirects(3);
        let proxy = session.proxy.trim();
        if !proxy.is_empty() {
            let p = ureq::Proxy::new(proxy).map_err(|e| format!("bad proxy: {e}"))?;
            builder = builder.proxy(p);
        }
        Ok(Self {
            agent: builder.build(),
            session: session.clone(),
        })
    }

    fn with_headers(&self, mut req: ureq::Request, light: bool) -> ureq::Request {
        let s = &self.session;

        if light {
            // The reading door.
            //
            // The big door is for actions: a follow or an unfollow has to
            // come from the app, with the signature and the phone. A read
            // is not an action, and the big door is expensive - the same
            // page answers in about 1.2 seconds here and in 6.5 to 9.5
            // seconds there, and after a while Instagram answers it with
            // an empty list. So a read goes through the small door, and
            // the small door only says what it can prove.
            for (name, value) in s.read_headers.iter() {
                req = req.set(name.as_str(), value.as_str());
            }
            if !s.user_agent.is_empty() {
                req = req.set("User-Agent", &s.user_agent);
            }
            if !s.app_id.is_empty() {
                req = req.set("X-IG-App-ID", &s.app_id);
            }
            if !s.csrftoken.is_empty() {
                req = req.set("X-CSRFToken", &s.csrftoken);
            }
            let cookie = if !s.read_cookie.is_empty() {
                s.read_cookie.clone()
            } else {
                format!("sessionid={}; csrftoken={}", s.sessionid, s.csrftoken)
            };
            if !cookie.is_empty() {
                req = req.set("Cookie", &cookie);
            }
            return req.set("Accept", "*/*");
        }

        // The device headers of the live client, first. Everything the app
        // would send about itself, so the engine is the same phone and not
        // a second device that happens to share a cookie.
        for (name, value) in s.headers.iter() {
            let lower = name.to_ascii_lowercase();
            if matches!(
                lower.as_str(),
                "host"
                    | "content-type"
                    | "content-length"
                    | "accept-encoding"
                    | "connection"
                    | "authorization"
                    | "x-pigeon-rawclienttime"
            ) {
                continue;
            }
            req = req.set(name.as_str(), value.as_str());
        }

        if !s.user_agent.is_empty() {
            req = req.set("User-Agent", &s.user_agent);
        }
        if !s.app_id.is_empty() {
            req = req.set("X-IG-App-ID", &s.app_id);
        }
        if !s.csrftoken.is_empty() {
            req = req.set("X-CSRFToken", &s.csrftoken);
        }
        if !s.ig_www_claim.is_empty() {
            req = req.set("X-IG-WWW-Claim", &s.ig_www_claim);
        }
        if !s.authorization.is_empty() {
            req = req.set("Authorization", &s.authorization);
        }
        // The client time is fresh on every request. The app never sends
        // the same one twice, and a frozen clock is a machine.
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_secs_f64())
            .unwrap_or(0.0);
        req = req.set("X-Pigeon-Rawclienttime", &format!("{now:.3}"));
        let cookie = if !s.cookie.is_empty() {
            s.cookie.clone()
        } else {
            format!("sessionid={}; csrftoken={}", s.sessionid, s.csrftoken)
        };
        if !cookie.is_empty() {
            req = req.set("Cookie", &cookie);
        }
        req.set("Accept", "*/*")
            .set("Referer", "https://www.instagram.com/")
            .set("Connection", "keep-alive")
    }

    fn get_json(&self, url: &str, light: bool) -> Result<Value, String> {
        let req = self.with_headers(self.agent.get(url), light);
        let text = match req.call() {
            Ok(resp) => resp.into_string().map_err(|e| format!("{e}"))?,
            Err(ureq::Error::Status(code, resp)) => {
                // Instagram says "no" and puts the reason in the body.
                let body = resp.into_string().unwrap_or_default();
                return Err(format!("HTTP {code}: {}", Self::failure(&body)));
            }
            Err(e) => return Err(format!("{e}")),
        };
        let value = serde_json::from_str(&text).map_err(|e| format!("bad json: {e}"))?;
        Self::check(&value)?;
        Ok(value)
    }

    /// The reason Instagram refused, in words.
    fn failure(body: &str) -> String {
        if let Ok(value) = serde_json::from_str::<Value>(body) {
            if let Err(detail) = Self::check(&value) {
                return detail;
            }
        }
        let trimmed: String = body.chars().take(160).collect();
        if trimmed.trim().is_empty() {
            "the request was refused".to_string()
        } else {
            trimmed
        }
    }

    /// A refused answer looks exactly like an empty list unless it is read
    /// properly: Instagram answers with `{"status": "fail"}` more often than
    /// with an error code. `check` turns that into an error instead of a
    /// cheerful zero.
    fn check(value: &Value) -> Result<(), String> {
        if value.get("status").and_then(|s| s.as_str()) == Some("fail") {
            let title = value.get("error_title").and_then(|s| s.as_str()).unwrap_or("");
            let message = value
                .get("message")
                .and_then(|s| s.as_str())
                .unwrap_or("the request was refused");
            return Err(format!("{title} {message}").trim().to_string());
        }
        Ok(())
    }

    fn post_form(&self, url: &str, body: &str) -> Result<Value, String> {
        let req = self.with_headers(self.agent.post(url), false).set(
            "Content-Type",
            "application/x-www-form-urlencoded",
        );
        let resp = req.send_string(body).map_err(|e| format!("{e}"))?;
        let text = resp.into_string().unwrap_or_default();
        Ok(serde_json::from_str(&text).unwrap_or(Value::Null))
    }
}

// --------------------------------------------------------------- listings

fn rank_token(uid: &str) -> String {
    // Instagram wants a per-request token; it is not a secret and it is not
    // validated beyond "looks like <id>_<something>".
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    format!("{uid}_{:x}", nanos)
}

fn encode(value: &str) -> String {
    let mut out = String::with_capacity(value.len());
    for byte in value.bytes() {
        match byte {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(byte as char)
            }
            _ => out.push_str(&format!("%{byte:02X}")),
        }
    }
    out
}

/// Walk one cursor chain to its end. Returns the users and the next cursor.
fn walk(
    engine: &Engine,
    kind: &str,
    uid: &str,
    count: usize,
    max_pages: usize,
    delay_ms: u64,
    breather_every: usize,
    breather_ms: u64,
    sink: &Mutex<Option<BufWriter<File>>>,
    errors: &Mutex<Vec<String>>,
    seen: &Mutex<HashMap<String, User>>,
) -> (usize, usize) {
    let mut cursor: Option<String> = None;
    let mut pages = 0usize;
    let mut written = 0usize;
    let count = count.clamp(1, 500);

    loop {
        if max_pages > 0 && pages >= max_pages {
            break;
        }
        let path = if kind == "following" {
            "following"
        } else {
            "followers"
        };
        let mut url = format!(
            "{API}/friendships/{uid}/{path}/?count={count}&rank_token={}&search_surface=follow_list_page&query=&enable_groups=true",
            encode(&rank_token(uid))
        );
        if let Some(c) = &cursor {
            url.push_str(&format!("&max_id={}", encode(c)));
        }

        let body = match engine.get_json(&url, true) {
            Ok(v) => v,
            Err(err) => {
                errors.lock().unwrap().push(format!("page {pages}: {err}"));
                break;
            }
        };

        let users = body
            .get("users")
            .and_then(|u| u.as_array())
            .cloned()
            .unwrap_or_default();
        if body.get("users").is_none() {
            // A refused answer has no "users" in it. Say so, instead of
            // handing back an empty list that looks like the truth.
            let reason = body
                .get("message")
                .and_then(|m| m.as_str())
                .unwrap_or("the answer had no users in it");
            errors.lock().unwrap().push(format!("page {pages}: {reason}"));
            break;
        }
        if users.is_empty() && pages > 0 {
            break;
        }

        let mut fresh = Vec::with_capacity(users.len());
        for raw in &users {
            if let Some(u) = parse_user(raw) {
                fresh.push(u);
            }
        }

        {
            let mut guard = seen.lock().unwrap();
            for u in fresh.iter() {
                guard.entry(u.pk.clone()).or_insert_with(|| u.clone());
            }
        }
        {
            let mut guard = sink.lock().unwrap();
            if let Some(w) = guard.as_mut() {
                for u in fresh.iter() {
                    if let Ok(line) = serde_json::to_string(u) {
                        let _ = writeln!(w, "{line}");
                        written += 1;
                    }
                }
                let _ = w.flush();
            }
        }

        pages += 1;
        let next = body
            .get("next_max_id")
            .and_then(|v| v.as_str())
            .map(|s| s.to_string())
            .filter(|s| !s.is_empty());
        match next {
            Some(c) if Some(&c) != cursor.as_ref() => cursor = Some(c),
            _ => break,
        }
        if delay_ms > 0 {
            std::thread::sleep(Duration::from_millis(jitter(delay_ms)));
        }
        // Every so many pages, a longer pause.
        //
        // Instagram hands this endpoint back twenty-five names at a
        // time, so a big account is hundreds of pages. Asking for them
        // all in a row is a machine scrolling; a person scrolls, looks
        // at what is on the screen, and scrolls again.
        if breather_every > 0 && pages > 0 && pages % breather_every == 0 {
            std::thread::sleep(Duration::from_millis(jitter(breather_ms.max(1))));
        }
    }
    (written, pages)
}

// -------------------------------------------------------------------- diff

fn read_users(path: &str) -> HashMap<String, User> {
    let mut out = HashMap::new();
    let Ok(text) = std::fs::read_to_string(path) else {
        return out;
    };
    for line in text.lines() {
        let line = line.trim();
        if line.is_empty() {
            continue;
        }
        if let Ok(v) = serde_json::from_str::<Value>(line) {
            if let Some(u) = parse_user(&v) {
                out.insert(u.pk.clone(), u);
            }
        }
    }
    out
}

fn write_users(path: &str, users: &[User]) {
    if path.is_empty() {
        return;
    }
    if let Some(parent) = std::path::Path::new(path).parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    let Ok(file) = File::create(path) else {
        return;
    };
    let mut w = BufWriter::new(file);
    for u in users {
        if let Ok(line) = serde_json::to_string(u) {
            let _ = writeln!(w, "{line}");
        }
    }
    let _ = w.flush();
}

// ------------------------------------------------------------------ actions

fn do_unfollow(engine: &Engine, target: &str) -> Result<(), String> {
    let url = format!("{API}/friendships/destroy/{target}/");
    let body = action_body(engine, target, false);
    engine.post_form(&url, &body).map(|_| ())
}

fn do_follow(engine: &Engine, target: &str) -> Result<(), String> {
    let url = format!("{API}/friendships/create/{target}/");
    let body = action_body(engine, target, true);
    engine.post_form(&url, &body).map(|_| ())
}

/// The body an action carries, in the shape the app sends it.
///
/// The fields are the ones the library sends, the signature is the one
/// the library sends, and the body is wrapped the way the library wraps
/// it: `signed_body=SIGNATURE.<the json>`. An action that arrives in
/// any other shape is an action that did not come from the app.
fn action_body(engine: &Engine, target: &str, follow: bool) -> String {
    let s = &engine.session;
    let mut fields = format!(
        "{{\"user_id\":\"{}\",\"_uid\":\"{}\",\"radio_type\":\"wifi-none\"",
        json_str(target),
        json_str(&s.own_user_id)
    );
    if follow {
        fields.push_str(",\"include_follow_friction_check\":\"1\"");
    }
    fields.push_str(",\"container_module\":\"profile\"");
    if !s.uuid.is_empty() {
        fields.push_str(&format!(",\"_uuid\":\"{}\"", json_str(&s.uuid)));
    }
    if !s.device_id.is_empty() {
        fields.push_str(&format!(",\"device_id\":\"{}\"", json_str(&s.device_id)));
    }
    fields.push('}');
    format!("signed_body=SIGNATURE.{}", encode(&fields))
}

/// Escape a value for a JSON string.
fn json_str(value: &str) -> String {
    let mut out = String::with_capacity(value.len());
    for ch in value.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out
}

/// A pause that is never exactly the same twice.
///
/// A script that waits exactly 40 milliseconds between every request has
/// a fingerprint of its own. The app never pauses for the same length
/// twice, so neither does the engine.
fn jitter(base_ms: u64) -> u64 {
    if base_ms == 0 {
        return 0;
    }
    let mut seed = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.subsec_nanos() as u64)
        .unwrap_or(0x2545F4914F6CDD1D)
        | 1;
    // xorshift64 — a pause does not need a random number generator.
    seed ^= seed << 13;
    seed ^= seed >> 7;
    seed ^= seed << 17;
    let spread = (base_ms / 2).max(1);
    base_ms.saturating_sub(spread) + (seed % (spread * 2 + 1))
}

// -------------------------------------------------------------------- main

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let raw = if args.len() > 1 {
        std::fs::read_to_string(&args[1]).unwrap_or_default()
    } else {
        let mut buf = String::new();
        let _ = std::io::stdin().read_to_string(&mut buf);
        buf
    };
    let request: Request = serde_json::from_str(&raw).unwrap_or_default();
    let response = dispatch(&request);
    println!("{}", serde_json::to_string(&response).unwrap_or_default());
}

fn dispatch(req: &Request) -> Value {
    let started = Instant::now();
    let timeout = if req.timeout > 0 { req.timeout } else { 20 };
    let count = if req.count > 0 { req.count } else { 200 };
    let concurrency = req.concurrency.clamp(1, 64);

    match req.op.as_str() {
        "ping" => json!({"ok": true, "engine": "rust", "version": env!("CARGO_PKG_VERSION")}),

        "capabilities" => json!({
            "ok": true,
            "engine": "rust",
            "version": env!("CARGO_PKG_VERSION"),
            "ops": ["ping", "capabilities", "list_followers", "list_following", "list_many",
                    "diff", "unfollow", "follow", "suggestions", "user_info"],
            "api": API,
        }),

        "list_followers" | "list_following" => {
            let kind = if req.op == "list_following" { "following" } else { "followers" };
            match single_list(req, kind, &req.user_id, count, timeout) {
                Ok(v) => v,
                Err(e) => json!({"ok": false, "error": e}),
            }
        }

        "list_many" => {
            let kind = if req.kind == "following" {
                "following"
            } else {
                "followers"
            };
            match many_lists(req, kind, count, concurrency, timeout) {
                Ok(v) => v,
                Err(e) => json!({"ok": false, "error": e}),
            }
        }

        "diff" => diff(req),

        "unfollow" => {
            let engine = match Engine::new(&req.session, timeout) {
                Ok(e) => e,
                Err(e) => return json!({"ok": false, "error": e}),
            };
            let targets: Vec<String> = req
                .targets
                .iter()
                .filter(|t| !t.trim().is_empty())
                .cloned()
                .collect();
            let done = Vec::new();
            let failed = Vec::new();
            let workers = concurrency.min(targets.len().max(1));
            let queue = AtomicUsize::new(0);
            let done_ref = Mutex::new(done);
            let failed_ref = Mutex::new(failed);
            std::thread::scope(|scope| {
                for _ in 0..workers {
                    scope.spawn(|| loop {
                        let index = queue.fetch_add(1, Ordering::Relaxed);
                        if index >= targets.len() {
                            break;
                        }
                        let target = &targets[index];
                        match do_unfollow(&engine, target) {
                            Ok(()) => done_ref.lock().unwrap().push(target.clone()),
                            Err(e) => failed_ref
                                .lock()
                                .unwrap()
                                .push(format!("{target}: {e}")),
                        }
                        if req.delay_ms > 0 {
                            std::thread::sleep(Duration::from_millis(jitter(req.delay_ms)));
                        }
                    });
                }
            });
            let done = done_ref.lock().unwrap().clone();
            let failed = failed_ref.lock().unwrap().clone();
            json!({
                "ok": failed.is_empty(),
                "engine": "rust",
                "requested": targets.len(),
                "done": done.len(),
                "failed": failed,
                "elapsed_ms": started.elapsed().as_millis() as u64,
            })
        }

        "follow" => {
            let engine = match Engine::new(&req.session, timeout) {
                Ok(e) => e,
                Err(e) => return json!({"ok": false, "error": e}),
            };
            let targets: Vec<String> = req
                .targets
                .iter()
                .filter(|t| !t.trim().is_empty())
                .cloned()
                .collect();
            let done = Vec::new();
            let failed = Vec::new();
            let workers = concurrency.min(targets.len().max(1));
            let queue = AtomicUsize::new(0);
            let done_ref = Mutex::new(done);
            let failed_ref = Mutex::new(failed);
            std::thread::scope(|scope| {
                for _ in 0..workers {
                    scope.spawn(|| loop {
                        let index = queue.fetch_add(1, Ordering::Relaxed);
                        if index >= targets.len() {
                            break;
                        }
                        let target = &targets[index];
                        match do_follow(&engine, target) {
                            Ok(()) => done_ref.lock().unwrap().push(target.clone()),
                            Err(e) => failed_ref
                                .lock()
                                .unwrap()
                                .push(format!("{target}: {e}")),
                        }
                        if req.delay_ms > 0 {
                            std::thread::sleep(Duration::from_millis(jitter(req.delay_ms)));
                        }
                    });
                }
            });
            let done = done_ref.lock().unwrap().clone();
            let failed = failed_ref.lock().unwrap().clone();
            json!({
                "ok": failed.is_empty(),
                "engine": "rust",
                "requested": targets.len(),
                "done": done.len(),
                "failed": failed,
                "elapsed_ms": started.elapsed().as_millis() as u64,
            })
        }

        "suggestions" => {
            let engine = match Engine::new(&req.session, timeout) {
                Ok(e) => e,
                Err(e) => return json!({"ok": false, "error": e}),
            };
            let target = req.user_id.trim();
            if target.is_empty() {
                return json!({"ok": false, "error": "user_id is required"});
            }
            // The exact surface the phone app renders as "Suggested for you".
            let url = format!(
                "{API}/discover/chaining/?module=profile&target_id={}&profile_chaining_check=false&eligible_for_threads_cta=false",
                encode(target)
            );
            match engine.get_json(&url, false) {
                Ok(v) => {
                    let mut users: Vec<User> = Vec::new();
                    if let Some(rows) = v.get("users").and_then(|u| u.as_array()) {
                        for row in rows {
                            if let Some(u) = parse_user(row) {
                                users.push(u);
                            }
                        }
                    }
                    write_users(&req.out, &users);
                    json!({
                        "ok": true,
                        "engine": "rust",
                        "count": users.len(),
                        "out": req.out,
                        "elapsed_ms": started.elapsed().as_millis() as u64,
                    })
                }
                Err(e) => json!({"ok": false, "error": e}),
            }
        }

        "user_info" => {
            let engine = match Engine::new(&req.session, timeout) {
                Ok(e) => e,
                Err(e) => return json!({"ok": false, "error": e}),
            };
            // `friendships/show/` is the endpoint that answers `"do we follow
            // each other"` for one account. (`users/{id}/info/` refuses the
            // unsigned requests this engine makes.)
            let url = format!("{API}/friendships/show/{}/", encode(&req.user_id));
            match engine.get_json(&url, true) {
                Ok(v) => json!({"ok": true, "engine": "rust", "user": v}),
                Err(e) => json!({"ok": false, "error": e}),
            }
        }

        other => json!({"ok": false, "error": format!("unknown op: {other}")}),
    }
}

fn single_list(
    req: &Request,
    kind: &str,
    uid: &str,
    count: usize,
    timeout: u64,
) -> Result<Value, String> {
    if uid.trim().is_empty() {
        return Err("user_id is required".into());
    }
    let engine = Engine::new(&req.session, timeout)?;
    let errors = Mutex::new(Vec::new());
    let seen = Mutex::new(HashMap::new());
    let sink = Mutex::new(None);

    let mut writer: Option<BufWriter<File>> = None;
    if !req.out.is_empty() {
        if let Some(parent) = std::path::Path::new(&req.out).parent() {
            let _ = std::fs::create_dir_all(parent);
        }
        let file = OpenOptions::new()
            .create(true)
            .write(true)
            .truncate(true)
            .open(&req.out)
            .map_err(|e| format!("cannot write {}: {e}", req.out))?;
        writer = Some(BufWriter::new(file));
    }
    let mut guard = sink.lock().unwrap();
    *guard = writer;
    drop(guard);

    let started = Instant::now();
    let (written, pages) = walk(
        &engine,
        kind,
        uid,
        count,
        req.max_pages,
        req.delay_ms,
        req.breather_every,
        req.breather_ms,
        &sink,
        &errors,
        &seen,
    );
    let users = seen.lock().unwrap().len();
    let errors = errors.lock().unwrap().clone();
    let ok = errors.is_empty();
    Ok(json!({
        "ok": ok,
        "engine": "rust",
        "kind": kind,
        "user_id": uid,
        "count": users,
        "pages": pages,
        "written": written,
        "out": req.out,
        "error": errors.first().cloned().unwrap_or_default(),
        "errors": errors,
        "elapsed_ms": started.elapsed().as_millis() as u64,
    }))
}

/// Many accounts at once — this is where the parallelism pays off.
fn many_lists(
    req: &Request,
    kind: &str,
    count: usize,
    concurrency: usize,
    timeout: u64,
) -> Result<Value, String> {
    let ids: Vec<String> = req
        .user_ids
        .iter()
        .filter(|s| !s.trim().is_empty())
        .cloned()
        .collect();
    if ids.is_empty() {
        return Err("user_ids is required".into());
    }
    let engine = Engine::new(&req.session, timeout)?;
    let errors = Mutex::new(Vec::new());
    let seen = Mutex::new(HashMap::new());
    let done = AtomicUsize::new(0);

    let sink = Mutex::new(None);
    let mut writer: Option<BufWriter<File>> = None;
    if !req.out.is_empty() {
        if let Some(parent) = std::path::Path::new(&req.out).parent() {
            let _ = std::fs::create_dir_all(parent);
        }
        let file = OpenOptions::new()
            .create(true)
            .write(true)
            .truncate(true)
            .open(&req.out)
            .map_err(|e| format!("cannot write {}: {e}", req.out))?;
        writer = Some(BufWriter::new(file));
    }
    let mut guard = sink.lock().unwrap();
    *guard = writer;
    drop(guard);

    let started = Instant::now();
    let ids = Arc::new(ids);
    let workers = concurrency.min(ids.len().max(1));
    let queue = Arc::new(Mutex::new(0usize));
    let engine = Arc::new(engine);
    let errors = Arc::new(errors);
    let seen = Arc::new(seen);
    let sink = Arc::new(sink);
    let done = Arc::new(done);
    let pages_done = Arc::new(AtomicUsize::new(0));

    std::thread::scope(|scope| {
        for _ in 0..workers {
            let ids = Arc::clone(&ids);
            let queue = Arc::clone(&queue);
            let engine = Arc::clone(&engine);
            let errors = Arc::clone(&errors);
            let seen = Arc::clone(&seen);
            let sink = Arc::clone(&sink);
            let done = Arc::clone(&done);
            let pages_done = Arc::clone(&pages_done);
            scope.spawn(move || loop {
                let index = {
                    let mut q = queue.lock().unwrap();
                    let i = *q;
                    *q += 1;
                    i
                };
                if index >= ids.len() {
                    break;
                }
                let uid = ids[index].clone();
                let (_, pages) = walk(
                    &engine,
                    kind,
                    &uid,
                    count,
                    req.max_pages,
                    req.delay_ms,
                    req.breather_every,
                    req.breather_ms,
                    &sink,
                    &errors,
                    &seen,
                );
                done.fetch_add(1, Ordering::Relaxed);
                pages_done.fetch_add(pages, Ordering::Relaxed);
            });
        }
    });

    // Every lock is taken once, and the values are read out before the
    // answer is built. Locking the same mutex twice in one statement would
    // deadlock it.
    let found = seen.lock().unwrap().len();
    let error_list = errors.lock().unwrap().clone();
    let ok = error_list.is_empty();
    let first_error = error_list.first().cloned().unwrap_or_default();

    Ok(json!({
        "ok": ok,
        "engine": "rust",
        "count": found,
        "accounts": done.load(Ordering::Relaxed),
        "pages": pages_done.load(Ordering::Relaxed),
        "out": req.out,
        "error": first_error,
        "errors": error_list,
        "elapsed_ms": started.elapsed().as_millis() as u64,
    }))
}

fn diff(req: &Request) -> Value {
    let started = Instant::now();
    let followers = read_users(&req.follower_file);
    let following = read_users(&req.following_file);

    // People we follow who do not follow back.
    let mut nonfollowers: Vec<User> = following
        .values()
        .filter(|u| !followers.contains_key(&u.pk))
        .cloned()
        .collect();
    // People who follow us but that we do not follow back.
    let mut fans: Vec<User> = followers
        .values()
        .filter(|u| !following.contains_key(&u.pk))
        .cloned()
        .collect();
    let mut mutuals: Vec<User> = following
        .values()
        .filter(|u| followers.contains_key(&u.pk))
        .cloned()
        .collect();

    let by_username = |a: &mut Vec<User>| {
        a.sort_by(|x, y| x.username.cmp(&y.username));
    };
    by_username(&mut nonfollowers);
    by_username(&mut fans);
    by_username(&mut mutuals);

    write_users(&req.out_nonfollowers, &nonfollowers);
    write_users(&req.out_mutuals, &mutuals);
    write_users(&req.out_fans, &fans);

    json!({
        "ok": true,
        "engine": "rust",
        "followers": followers.len(),
        "following": following.len(),
        "nonfollowers": nonfollowers.len(),
        "fans": fans.len(),
        "mutuals": mutuals.len(),
        "out_nonfollowers": req.out_nonfollowers,
        "out_mutuals": req.out_mutuals,
        "out_fans": req.out_fans,
        "elapsed_ms": started.elapsed().as_millis() as u64,
    })
}

use std::sync::Arc;
