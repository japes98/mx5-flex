//! MX5-flex desktop shell.
//!
//! This program draws nothing and decides nothing about firmware. It starts the engine
//! (`hrpatch <flow> --json`), forwards each JSON line the engine prints to the window as an
//! `engine` event, and writes the window's answers back to the engine's stdin. All wording, all
//! prompts and every safety decision (including whether "FLASH" was typed) stay in the engine.
//!
//! The one rule the shell enforces itself: once the engine says the write to the MX5 has begun
//! (`{"event":"critical","on":true}`), the shell will not kill it, will not let the window close and
//! will not quit (`may_leave`).

mod platform;

use std::io::{BufRead, BufReader, Write};
use std::path::PathBuf;
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};
use tauri::{AppHandle, Emitter, Manager, RunEvent, State, WindowEvent};

const FLOWS: [&str; 5] = ["install", "restore", "diagnose", "diagnose-trial", "usb-test"];

#[derive(Default)]
struct Engine {
    child: Mutex<Option<Child>>,
    stdin: Mutex<Option<ChildStdin>>,
    critical: Arc<AtomicBool>,
    running: Arc<AtomicBool>,
}

/// How to launch the engine: the frozen one bundled in the app, or — in development — the
/// repository's own `python3 -m hrpatch` (override with MX5FLEX_PYTHON / MX5FLEX_REPO).
fn engine_command(app: &AppHandle) -> Result<Command, String> {
    let res = app.path().resource_dir().map_err(|e| e.to_string())?;
    let frozen = res.join("engine").join(platform::engine_file_name());
    let mut cmd = if frozen.is_file() {
        Command::new(frozen)
    } else {
        let repo = std::env::var("MX5FLEX_REPO")
            .map(PathBuf::from)
            .unwrap_or_else(|_| PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("..").join(".."));
        let py = std::env::var("MX5FLEX_PYTHON")
            .unwrap_or_else(|_| if cfg!(windows) { "python".into() } else { "python3".into() });
        let mut c = Command::new(py);
        c.args(["-m", "hrpatch"]).current_dir(repo);
        c
    };
    let tools = res.join("tools");
    if tools.is_dir() {
        cmd.env("HRPATCH_TOOLS_DIR", tools);
    }
    // The app talks to the MX5 through libusb, as HeadRush's own updater does. Set
    // MX5FLEX_FASTBOOT=exe to use Google's fastboot program instead (it must then be on PATH or
    // in the tools folder).
    let backend = std::env::var("MX5FLEX_FASTBOOT").unwrap_or_else(|_| "libusb".into());
    cmd.env("HRPATCH_FASTBOOT", backend)
        .env("PYTHONUNBUFFERED", "1")
        .env("PYTHONIOENCODING", "utf-8")
        .env("PYTHONUTF8", "1");
    platform::hide_console(&mut cmd);
    Ok(cmd)
}

/// The engine's scratch folders inside the build folder (hrpatch/app.py: `_start`, `_finish`).
const SCRATCH: [&str; 2] = ["tmp", "work"];

fn clear_scratch(build_dir: &std::path::Path) {
    for name in SCRATCH {
        let _ = std::fs::remove_dir_all(build_dir.join(name));
    }
}

fn work_dir(app: &AppHandle) -> Result<PathBuf, String> {
    let dir = app.path().app_data_dir().map_err(|e| e.to_string())?.join("build");
    std::fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
    Ok(dir)
}

#[tauri::command]
fn start_flow(
    app: AppHandle,
    engine: State<'_, Engine>,
    flow: String,
    backup_dir: Option<String>,
) -> Result<(), String> {
    if !FLOWS.contains(&flow.as_str()) {
        return Err(format!("unknown flow {flow}"));
    }
    if engine.running.swap(true, Ordering::SeqCst) {
        return Err("already running".into());
    }
    engine.critical.store(false, Ordering::SeqCst);

    let mut cmd = engine_command(&app).inspect_err(|_| engine.running.store(false, Ordering::SeqCst))?;
    cmd.arg(&flow).arg("--json").arg("--build-dir").arg(work_dir(&app)?);
    if let Some(dir) = backup_dir.filter(|d| !d.is_empty()) {
        cmd.arg("--backup-dir").arg(dir);
    }
    cmd.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped());

    let mut child = cmd.spawn().map_err(|e| {
        engine.running.store(false, Ordering::SeqCst);
        format!("could not start the engine: {e}")
    })?;
    let stdout = child.stdout.take().ok_or("no stdout")?;
    let stderr = child.stderr.take().ok_or("no stderr")?;
    *engine.stdin.lock().unwrap() = child.stdin.take();
    *engine.child.lock().unwrap() = Some(child);

    // stderr: never part of the protocol; surface it as log lines.
    let app_err = app.clone();
    std::thread::spawn(move || {
        for line in BufReader::new(stderr).lines().map_while(Result::ok) {
            let _ = app_err.emit("engine", json!({"v": 1, "event": "log", "text": line}));
        }
    });

    let critical = engine.critical.clone();
    let running = engine.running.clone();
    std::thread::spawn(move || {
        for line in BufReader::new(stdout).lines().map_while(Result::ok) {
            let Ok(ev) = serde_json::from_str::<Value>(&line) else {
                let _ = app.emit("engine", json!({"v": 1, "event": "log", "text": line}));
                continue;
            };
            if ev["event"] == "critical" {
                critical.store(ev["on"].as_bool().unwrap_or(false), Ordering::SeqCst);
            }
            let _ = app.emit("engine", ev);
        }
        // stdout closed: the engine has finished. Collect its exit code and tell the window.
        let state = app.state::<Engine>();
        let code = state
            .child
            .lock()
            .unwrap()
            .take()
            .and_then(|mut c| c.wait().ok())
            .and_then(|s| s.code());
        *state.stdin.lock().unwrap() = None;
        // The engine removes its own scratch folders when it ends by itself. When Stop or Quit
        // ended it mid-build it could not, so do it here: nothing may stay behind but the
        // finished firmware, one cached base image and the logs.
        if let Ok(dir) = work_dir(&app) {
            clear_scratch(&dir);
        }
        critical.store(false, Ordering::SeqCst);
        running.store(false, Ordering::SeqCst);
        let _ = app.emit("engine", json!({"v": 1, "event": "exit", "code": code}));
    });
    Ok(())
}

fn send(engine: &Engine, msg: Value) -> Result<(), String> {
    let mut guard = engine.stdin.lock().unwrap();
    let stdin = guard.as_mut().ok_or("the engine is not running")?;
    writeln!(stdin, "{msg}").and_then(|_| stdin.flush()).map_err(|e| e.to_string())
}

/// Answer the prompt with this id. The engine decides what the answer means.
#[tauri::command]
fn answer(engine: State<'_, Engine>, id: u64, answer: String) -> Result<(), String> {
    send(&engine, json!({"id": id, "answer": answer}))
}

/// Stop. At a prompt the engine aborts cleanly by itself; while it is busy (building, waiting for
/// the MX5) we end the process. NEVER once the write to the MX5 has begun.
#[tauri::command]
fn stop(engine: State<'_, Engine>, at_prompt: bool) -> Result<(), String> {
    if engine.critical.load(Ordering::SeqCst) {
        return Err("The install is under way. It can't be stopped now.".into());
    }
    if at_prompt {
        return send(&engine, json!({"abort": true}));
    }
    if let Some(child) = engine.child.lock().unwrap().as_mut() {
        let _ = child.kill();
    }
    Ok(())
}

/// Developer aid: `MX5FLEX_AUTOSTART=install` opens that flow at launch (it still stops at its
/// first question). Used to check the engine link without clicking.
#[tauri::command]
fn autostart() -> Option<String> {
    std::env::var("MX5FLEX_AUTOSTART").ok().filter(|f| FLOWS.contains(&f.as_str()))
}

/// The one rule for every way of leaving the app (closing the window, Quit, Cmd-Q): while the
/// write to the MX5 is under way the answer is no, and the engine is left alone. Otherwise the
/// engine is stopped and the app may go.
fn may_leave(engine: &Engine) -> bool {
    if engine.critical.load(Ordering::SeqCst) {
        return false;
    }
    if let Some(child) = engine.child.lock().unwrap().as_mut() {
        let _ = child.kill();
    }
    true
}

fn close_blocked(app: &AppHandle) {
    let _ = app.emit("engine", json!({"v": 1, "event": "close-blocked"}));
}

pub fn run() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_opener::init())
        .manage(Engine::default())
        .invoke_handler(tauri::generate_handler![start_flow, answer, stop, autostart])
        .setup(|app| {
            platform::install_menu(app)?;
            Ok(())
        })
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                if !may_leave(&window.state::<Engine>()) {
                    api.prevent_close();
                    close_blocked(window.app_handle());
                }
            }
        })
        .build(tauri::generate_context!())
        .expect("error while building MX5-flex");

    // Quitting the app is a different event from closing its window, so it gets the same rule.
    app.run(|app, event| {
        if let RunEvent::ExitRequested { api, .. } = event {
            if !may_leave(&app.state::<Engine>()) {
                api.prevent_exit();
                close_blocked(app);
            }
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sleeper() -> Child {
        let mut cmd = if cfg!(windows) {
            let mut c = Command::new("cmd");
            c.args(["/C", "ping -n 60 127.0.0.1 >NUL"]);
            c
        } else {
            let mut c = Command::new("sleep");
            c.arg("60");
            c
        };
        cmd.stdin(Stdio::null()).stdout(Stdio::null()).spawn().expect("spawn a stand-in engine")
    }

    fn still_running(engine: &Engine) -> bool {
        engine.child.lock().unwrap().as_mut().unwrap().try_wait().unwrap().is_none()
    }

    #[test]
    fn leaving_is_refused_and_the_engine_untouched_while_the_write_is_under_way() {
        let engine = Engine::default();
        *engine.child.lock().unwrap() = Some(sleeper());
        engine.critical.store(true, Ordering::SeqCst);
        assert!(!may_leave(&engine));
        std::thread::sleep(std::time::Duration::from_millis(200));
        assert!(still_running(&engine), "the engine must not be killed during the write");

        // once the write is over, leaving is allowed and stops the engine
        engine.critical.store(false, Ordering::SeqCst);
        assert!(may_leave(&engine));
        let status = engine.child.lock().unwrap().as_mut().unwrap().wait().unwrap();
        assert!(!status.success());
    }

    #[test]
    fn clearing_scratch_removes_only_the_scratch_folders() {
        let dir = std::env::temp_dir().join(format!("mx5flex scratch test {}", std::process::id()));
        for name in ["tmp/hrs1gate-x/rootfs", "work/flex", "logs", "cache"] {
            std::fs::create_dir_all(dir.join(name)).unwrap();
        }
        for name in ["tmp/hrs1gate-x/rootfs/big", "work/flex/big", "logs/install.log",
                     "cache/base-1.img", "live.img.rootfs.img"] {
            std::fs::write(dir.join(name), b"x").unwrap();
        }
        clear_scratch(&dir);
        let mut left: Vec<String> = std::fs::read_dir(&dir).unwrap()
            .map(|e| e.unwrap().file_name().into_string().unwrap()).collect();
        left.sort();
        assert_eq!(left, ["cache", "live.img.rootfs.img", "logs"]);
        assert!(dir.join("logs/install.log").exists() && dir.join("cache/base-1.img").exists());
        clear_scratch(&dir); // nothing to remove: no error
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn leaving_is_allowed_when_nothing_is_running() {
        assert!(may_leave(&Engine::default()));
    }
}
