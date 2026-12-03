//! Single-process multi-session headless Roblox runner & Luau swarm (`pear_swarm.exe`).
//!
//! Shares ONE Windows process, ONE `mimalloc` heap, `ROVE_LIGHTWEIGHT=1`
//! (drops visual/audio assets), `--no-physics` by default, and per-tab Luau
//! heap caps across all active tabs.

#[cfg(feature = "allocator-mimalloc")]
#[global_allocator]
static GLOBAL_ALLOCATOR: mimalloc::MiMalloc = mimalloc::MiMalloc;

use headless_luau::account_auth::AccountSession;
use headless_luau::animation_assets;
use headless_luau::join_coordinator::{lookup_target, request_until_ready, CancellationToken, JoinOutcome};
use headless_luau::live_runtime::RuntimeConfig;
use headless_luau::live_session;
use headless_luau::runtime_owner::{successful, Runtime};
use rove_client_core::memory::current_process_rss_bytes;
use serde_json::{json, Value};
use std::{
    env,
    fs::File,
    io::{BufRead, BufReader, Read},
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, AtomicUsize, Ordering},
        Arc,
    },
    thread,
    time::{Duration, Instant},
};

const USAGE: &str = "\
pear_swarm — Single-Process Multi-Tab Headless Roblox & Luau Runner (Windows x64)

Usage:
  pear_swarm --accounts-file FILE [--max-tabs 10] [--place-id 920587237] [--job-id UUID]
             [--script FILE] [--lua-memory-mib 32] [--session-seconds 3600]
             [--stagger-ms 750] [--physics] [--auto-reconnect] [--dry-auth]
  pear_swarm --benchmark-local N --snapshot FILE --script FILE [--lua-memory-mib 32] [--hold-ms 1500]
";

#[derive(Debug, Clone)]
struct SwarmConfig {
    accounts_file: Option<PathBuf>,
    max_tabs: usize,
    place_id: u64,
    job_id: Option<String>,
    script: Option<PathBuf>,
    lua_memory_mib: u32,
    session_seconds: u64,
    stagger_ms: u64,
    physics: bool,
    auto_reconnect: bool,
    dry_auth: bool,
    benchmark_local: Option<usize>,
    snapshot: Option<PathBuf>,
    hold_ms: u64,
}

fn parse_args() -> Result<SwarmConfig, String> {
    let args: Vec<String> = env::args().skip(1).collect();
    if args.is_empty() || args.iter().any(|a| a == "-h" || a == "--help") {
        return Err(USAGE.to_owned());
    }
    let mut cfg = SwarmConfig {
        accounts_file: None,
        max_tabs: 10,
        place_id: 920587237, // Adopt Me default
        job_id: None,
        script: None,
        lua_memory_mib: 32,
        session_seconds: 3600,
        stagger_ms: 750,
        physics: false,
        auto_reconnect: false,
        dry_auth: false,
        benchmark_local: None,
        snapshot: None,
        hold_ms: 1500,
    };

    let mut i = 0;
    while i < args.len() {
        let flag = args[i].as_str();
        i += 1;
        match flag {
            "--physics" => cfg.physics = true,
            "--no-physics" => cfg.physics = false,
            "--auto-reconnect" => cfg.auto_reconnect = true,
            "--dry-auth" => cfg.dry_auth = true,
            "--accounts-file" => {
                let v = args.get(i).ok_or("missing value for --accounts-file")?;
                i += 1;
                cfg.accounts_file = Some(PathBuf::from(v));
            }
            "--max-tabs" => {
                let v = args.get(i).ok_or("missing value for --max-tabs")?;
                i += 1;
                cfg.max_tabs = v.parse::<usize>().map_err(|_| "invalid --max-tabs")?.max(1);
            }
            "--place-id" => {
                let v = args.get(i).ok_or("missing value for --place-id")?;
                i += 1;
                cfg.place_id = v.parse::<u64>().map_err(|_| "invalid --place-id")?;
            }
            "--job-id" => {
                let v = args.get(i).ok_or("missing value for --job-id")?;
                i += 1;
                cfg.job_id = Some(v.clone());
            }
            "--script" => {
                let v = args.get(i).ok_or("missing value for --script")?;
                i += 1;
                cfg.script = Some(PathBuf::from(v));
            }
            "--lua-memory-mib" => {
                let v = args.get(i).ok_or("missing value for --lua-memory-mib")?;
                i += 1;
                let mem = v.parse::<u32>().map_err(|_| "invalid --lua-memory-mib")?;
                if !(8..=1536).contains(&mem) {
                    return Err("--lua-memory-mib must be 8..1536".into());
                }
                cfg.lua_memory_mib = mem;
            }
            "--session-seconds" => {
                let v = args.get(i).ok_or("missing value for --session-seconds")?;
                i += 1;
                let s = v.parse::<u64>().map_err(|_| "invalid --session-seconds")?;
                if !(1..=3600).contains(&s) {
                    return Err("--session-seconds must be 1..3600".into());
                }
                cfg.session_seconds = s;
            }
            "--stagger-ms" => {
                let v = args.get(i).ok_or("missing value for --stagger-ms")?;
                i += 1;
                cfg.stagger_ms = v.parse::<u64>().map_err(|_| "invalid --stagger-ms")?;
            }
            "--benchmark-local" => {
                let v = args.get(i).ok_or("missing value for --benchmark-local")?;
                i += 1;
                let n = v.parse::<usize>().map_err(|_| "invalid --benchmark-local")?.max(1);
                cfg.benchmark_local = Some(n);
            }
            "--snapshot" => {
                let v = args.get(i).ok_or("missing value for --snapshot")?;
                i += 1;
                cfg.snapshot = Some(PathBuf::from(v));
            }
            "--hold-ms" => {
                let v = args.get(i).ok_or("missing value for --hold-ms")?;
                i += 1;
                cfg.hold_ms = v.parse::<u64>().map_err(|_| "invalid --hold-ms")?;
            }
            other => return Err(format!("unknown option: {other}")),
        }
    }
    Ok(cfg)
}

/// Extract Roblox cookie from either raw cookie or `user:pass:_|WARNING:...` format.
fn extract_cookie(raw_line: &str) -> Option<String> {
    let line = raw_line.trim();
    if line.is_empty() || line.starts_with('#') {
        return None;
    }
    if let Some(pos) = line.find("_|WARNING:") {
        Some(line[pos..].trim().to_owned())
    } else {
        Some(line.to_owned())
    }
}

fn load_cookies(path: &Path, max_tabs: usize) -> Result<Vec<String>, String> {
    let file = File::open(path).map_err(|e| format!("cannot open accounts file: {e}"))?;
    let reader = BufReader::new(file);
    let mut cookies = Vec::new();
    for line_res in reader.lines() {
        let line = line_res.map_err(|e| format!("failed reading accounts file: {e}"))?;
        if let Some(cookie) = extract_cookie(&line) {
            cookies.push(cookie);
            if cookies.len() >= max_tabs {
                break;
            }
        }
    }
    if cookies.is_empty() {
        return Err("no accounts found in accounts file".into());
    }
    Ok(cookies)
}

fn read_text_file(path: &Path, limit: usize) -> Result<String, String> {
    let file = File::open(path).map_err(|e| format!("cannot open {}: {e}", path.display()))?;
    let mut bytes = Vec::new();
    file.take((limit + 1) as u64)
        .read_to_end(&mut bytes)
        .map_err(|e| format!("read error: {e}"))?;
    if bytes.len() > limit {
        return Err(format!("file exceeds {limit} bytes"));
    }
    String::from_utf8(bytes).map_err(|_| "file must be UTF-8".into())
}

fn run_benchmark_local(cfg: &SwarmConfig, count: usize) -> Result<(), String> {
    let snap_path = cfg
        .snapshot
        .as_ref()
        .ok_or("--benchmark-local requires --snapshot FILE")?;
    let script_path = cfg
        .script
        .as_ref()
        .ok_or("--benchmark-local requires --script FILE")?;
    let snap_raw = read_text_file(snap_path, 8 * 1024 * 1024)?;
    let snapshot: Value =
        serde_json::from_str(&snap_raw).map_err(|e| format!("invalid snapshot JSON: {e}"))?;
    let source = read_text_file(script_path, 16 * 1024 * 1024)?;

    let rss_base = current_process_rss_bytes().unwrap_or(0) as f64 / (1024.0 * 1024.0);
    let ready = Arc::new(AtomicUsize::new(0));
    let failed = Arc::new(AtomicUsize::new(0));
    let stop = Arc::new(AtomicBool::new(false));
    let started = Instant::now();

    let mut handles = Vec::with_capacity(count);
    for _idx in 0..count {
        let snap = snapshot.clone();
        let src = source.clone();
        let mem = cfg.lua_memory_mib;
        let ready_c = Arc::clone(&ready);
        let failed_c = Arc::clone(&failed);
        let stop_c = Arc::clone(&stop);
        handles.push(thread::spawn(move || {
            let mut rt = match Runtime::with_services(
                snap,
                mem,
                None,
                animation_assets::default_backend(),
                None,
            ) {
                Ok(r) => r,
                Err(_) => {
                    failed_c.fetch_add(1, Ordering::Relaxed);
                    return;
                }
            };
            let mut cmd = json!({"op":"execute", "timeout_ms":1000});
            cmd["source"] = Value::String(src);
            if let Ok(resp) = rt.call(cmd) {
                if successful(&resp).is_ok() {
                    let _ = rt.poll();
                    ready_c.fetch_add(1, Ordering::Relaxed);
                    while !stop_c.load(Ordering::Relaxed) {
                        thread::sleep(Duration::from_millis(50));
                    }
                    return;
                }
            }
            failed_c.fetch_add(1, Ordering::Relaxed);
        }));
    }

    let deadline = Instant::now() + Duration::from_secs(30);
    while ready.load(Ordering::Relaxed) + failed.load(Ordering::Relaxed) < count
        && Instant::now() < deadline
    {
        thread::sleep(Duration::from_millis(20));
    }
    thread::sleep(Duration::from_millis(cfg.hold_ms));
    let rss_loaded = current_process_rss_bytes().unwrap_or(0) as f64 / (1024.0 * 1024.0);
    let ok_n = ready.load(Ordering::Relaxed);
    let err_n = failed.load(Ordering::Relaxed);
    stop.store(true, Ordering::Relaxed);
    for h in handles {
        let _ = h.join();
    }

    let marginal = if ok_n > 0 {
        (rss_loaded - rss_base).max(0.0) / (ok_n as f64)
    } else {
        0.0
    };
    println!(
        "{}",
        json!({
            "ok": err_n == 0 && ok_n == count,
            "mode": "single_process_benchmark",
            "tabs_requested": count,
            "tabs_running": ok_n,
            "tabs_failed": err_n,
            "lua_memory_mib_cap": cfg.lua_memory_mib,
            "base_rss_mb": (rss_base * 100.0).round() / 100.0,
            "loaded_rss_mb": (rss_loaded * 100.0).round() / 100.0,
            "marginal_mb_per_tab": (marginal * 100.0).round() / 100.0,
            "elapsed_ms": started.elapsed().as_millis() as u64,
        })
    );
    Ok(())
}

fn run_tab_live(tab_idx: usize, cookie: String, cfg: SwarmConfig) -> Result<(), String> {
    let mut account = AccountSession::from_cookie(&cookie).map_err(|e| e.to_string())?;
    let identity = account.validate().map_err(|e| e.to_string())?;
    let user_id = identity.user_id();
    println!("[tab #{tab_idx}] auth ok (user_id={user_id})");
    if cfg.dry_auth {
        return Ok(());
    }

    let (mut session, _id) = account.into_parts();
    loop {
        let runtime_config = cfg
            .script
            .as_ref()
            .map(|path| RuntimeConfig::from_file(path, cfg.lua_memory_mib))
            .transpose()?;

        let target = lookup_target(&mut session, Some(cfg.place_id), cfg.job_id.as_deref(), user_id)
            .map_err(|e| e.to_string())?;
        let cancel = CancellationToken::new();
        let outcome = request_until_ready(&mut session, &target, None, user_id, &cancel, |_| {})
            .map_err(|e| e.to_string())?;

        match outcome {
            JoinOutcome::Ready { allocation, .. } => {
                println!("[tab #{tab_idx}] allocation ready -> connecting (lightweight=1, physics={})", cfg.physics);
                let res = live_session::run_with_options(
                    &allocation,
                    cfg.session_seconds,
                    runtime_config,
                    cfg.physics,
                )?;
                println!("[tab #{tab_idx}] session ended: stage={}", res["stage"]);
            }
            other => {
                println!("[tab #{tab_idx}] join not ready: {:?}", other);
            }
        }
        if !cfg.auto_reconnect {
            break;
        }
        thread::sleep(Duration::from_secs(2));
    }
    Ok(())
}

fn run_swarm(cfg: SwarmConfig) -> Result<(), String> {
    let accounts_path = cfg
        .accounts_file
        .as_ref()
        .ok_or("--accounts-file FILE is required")?;
    let cookies = load_cookies(accounts_path, cfg.max_tabs)?;
    let total = cookies.len();
    println!(
        "[swarm] starting single-process swarm: tabs={total} place_id={} lua_cap={}MiB lightweight=1 physics={}",
        cfg.place_id, cfg.lua_memory_mib, cfg.physics
    );

    let active = Arc::new(AtomicUsize::new(0));
    let ok_count = Arc::new(AtomicUsize::new(0));
    let skipped_count = Arc::new(AtomicUsize::new(0));
    let mut handles = Vec::with_capacity(total);

    for (idx, cookie) in cookies.into_iter().enumerate() {
        let tab_idx = idx + 1;
        let cfg_c = cfg.clone();
        let active_c = Arc::clone(&active);
        let ok_c = Arc::clone(&ok_count);
        let skip_c = Arc::clone(&skipped_count);

        active_c.fetch_add(1, Ordering::Relaxed);
        handles.push(thread::spawn(move || {
            match run_tab_live(tab_idx, cookie, cfg_c) {
                Ok(()) => {
                    ok_c.fetch_add(1, Ordering::Relaxed);
                }
                Err(err) => {
                    println!("[tab #{tab_idx}] skipped: {err}");
                    skip_c.fetch_add(1, Ordering::Relaxed);
                }
            }
            active_c.fetch_sub(1, Ordering::Relaxed);
        }));

        if !cfg.dry_auth && cfg.stagger_ms > 0 && tab_idx < total {
            thread::sleep(Duration::from_millis(cfg.stagger_ms));
        }
    }

    while active.load(Ordering::Relaxed) > 0 {
        let rss_mb = current_process_rss_bytes().unwrap_or(0) as f64 / (1024.0 * 1024.0);
        println!(
            "[swarm] active={} ok={} skipped={} rss={:.2} MB",
            active.load(Ordering::Relaxed),
            ok_count.load(Ordering::Relaxed),
            skipped_count.load(Ordering::Relaxed),
            rss_mb
        );
        thread::sleep(Duration::from_secs(if cfg.dry_auth { 1 } else { 5 }));
    }

    for h in handles {
        let _ = h.join();
    }
    let rss_mb = current_process_rss_bytes().unwrap_or(0) as f64 / (1024.0 * 1024.0);
    println!(
        "[swarm] done: total={} ok={} skipped={} final_rss={:.2} MB",
        total,
        ok_count.load(Ordering::Relaxed),
        skipped_count.load(Ordering::Relaxed),
        rss_mb
    );
    Ok(())
}

fn main() {
    // Enforce minimal-RAM lightweight mode before any WorldStore or VM is created.
    if env::var_os("ROVE_LIGHTWEIGHT").is_none() {
        env::set_var("ROVE_LIGHTWEIGHT", "1");
    }
    if env::var_os("ROVE_PROPERTY_CACHE_MIB").is_none() {
        env::set_var("ROVE_PROPERTY_CACHE_MIB", "1");
    }

    let cfg = match parse_args() {
        Ok(c) => c,
        Err(msg) => {
            if msg == USAGE {
                println!("{msg}");
                std::process::exit(0);
            }
            eprintln!("error: {msg}\n\n{USAGE}");
            std::process::exit(2);
        }
    };

    let res = if let Some(count) = cfg.benchmark_local {
        run_benchmark_local(&cfg, count)
    } else {
        run_swarm(cfg)
    };

    if let Err(err) = res {
        eprintln!("fatal: {err}");
        std::process::exit(1);
    }
}
