use std::collections::hash_map::RandomState;
use std::fs;
use std::hash::{BuildHasher, Hasher};
use std::io::{BufRead, BufReader};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Emitter, Manager, RunEvent, State};

#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;

#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

const DEFAULT_PORT: u16 = 8000;
const PORT_ATTEMPTS: u16 = 20;
const READY_MARKER: &str = ".rotofox_runtime_v1";
const UV_ZIP_URL: &str =
    "https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip";

struct BackendProcess(Mutex<Option<Child>>);

#[derive(Clone, Serialize)]
pub struct BackendInfo {
    pub host: String,
    pub port: u16,
    pub token: String,
}

#[derive(Clone, Serialize)]
pub struct RuntimeStatus {
    pub installed: bool,
    pub running: bool,
    pub install_dir: String,
    pub gpu_available: bool,
    pub gpu_name: String,
    pub total_vram_gb: Option<f64>,
}

#[derive(Clone, Serialize)]
struct InstallProgressPayload {
    pub progress: u8,
    pub stage: String,
    pub detail: String,
}

#[derive(Serialize, Deserialize, Default)]
struct BootstrapConfig {
    install_dir: Option<String>,
}

enum RuntimeLaunch {
    InstalledVenv {
        python_exe: PathBuf,
        backend_dir: PathBuf,
        data_dir: PathBuf,
    },
    PortableSidecar {
        exe_path: PathBuf,
        data_dir: PathBuf,
    },
    DevVenv {
        python_exe: PathBuf,
        backend_dir: PathBuf,
        data_dir: PathBuf,
    },
}

/// Pick a free loopback TCP port starting at `DEFAULT_PORT`.
fn find_free_port() -> u16 {
    for offset in 0..PORT_ATTEMPTS {
        let candidate = DEFAULT_PORT + offset;
        let addr = SocketAddr::from(([127, 0, 0, 1], candidate));
        if TcpStream::connect_timeout(&addr, Duration::from_millis(40)).is_ok() {
            continue;
        }
        if TcpListener::bind(addr).is_ok() {
            return candidate;
        }
    }
    DEFAULT_PORT
}

/// Generate a per-session secret token using OS-seeded RandomState instances.
fn generate_session_token() -> String {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let pid = std::process::id();

    let mut out = String::with_capacity(64);
    for i in 0..4u64 {
        let state = RandomState::new();
        let mut hasher = state.build_hasher();
        hasher.write_u128(nanos);
        hasher.write_u32(pid);
        hasher.write_u64(i);
        out.push_str(&format!("{:016x}", hasher.finish()));
    }
    out
}

/// Default per-user application data directory (`%LOCALAPPDATA%\RotoFox` on Windows).
fn default_app_data_dir() -> PathBuf {
    if cfg!(target_os = "windows") {
        if let Ok(local_app_data) = std::env::var("LOCALAPPDATA") {
            return PathBuf::from(local_app_data).join("RotoFox");
        }
    }
    if let Ok(home) = std::env::var("USERPROFILE").or_else(|_| std::env::var("HOME")) {
        return PathBuf::from(home)
            .join("AppData")
            .join("Local")
            .join("RotoFox");
    }
    PathBuf::from("RotoFoxData")
}

fn bootstrap_config_path() -> PathBuf {
    let base = default_app_data_dir();
    let _ = fs::create_dir_all(&base);
    base.join("bootstrap.json")
}

fn load_configured_install_dir() -> PathBuf {
    let cfg_path = bootstrap_config_path();
    if let Ok(raw) = fs::read_to_string(&cfg_path) {
        if let Ok(parsed) = serde_json::from_str::<BootstrapConfig>(&raw) {
            if let Some(dir) = parsed.install_dir {
                let trimmed = dir.trim();
                if !trimmed.is_empty() {
                    return PathBuf::from(trimmed);
                }
            }
        }
    }
    default_app_data_dir()
}

fn save_configured_install_dir(install_dir: &Path) -> Result<(), String> {
    let cfg_path = bootstrap_config_path();
    let cfg = BootstrapConfig {
        install_dir: Some(install_dir.to_string_lossy().to_string()),
    };
    let json = serde_json::to_string_pretty(&cfg).map_err(|e| e.to_string())?;
    fs::write(&cfg_path, json).map_err(|e| format!("Could not save {}: {e}", cfg_path.display()))?;

    // Also write rotofox_config.json inside install_dir so the Python backend
    // stores checkpoints in <install_dir>/checkpoints by default.
    let checkpoints_dir = install_dir.join("checkpoints");
    let _ = fs::create_dir_all(&checkpoints_dir);
    let backend_cfg_path = install_dir.join("rotofox_config.json");
    if !backend_cfg_path.exists() {
        let backend_cfg = serde_json::json!({
            "checkpoints_dir": checkpoints_dir.to_string_lossy().to_string()
        });
        if let Ok(text) = serde_json::to_string_pretty(&backend_cfg) {
            let _ = fs::write(&backend_cfg_path, text);
        }
    }

    Ok(())
}

/// Query NVIDIA GPU availability via `nvidia-smi` without needing Python/PyTorch yet.
fn detect_hardware() -> (bool, String, Option<f64>) {
    let mut cmd = Command::new("nvidia-smi");
    cmd.args([
        "--query-gpu=name,memory.total",
        "--format=csv,noheader,nounits",
    ])
    .stdout(Stdio::piped())
    .stderr(Stdio::null());

    #[cfg(target_os = "windows")]
    cmd.creation_flags(CREATE_NO_WINDOW);

    if let Ok(output) = cmd.output() {
        if output.status.success() {
            let text = String::from_utf8_lossy(&output.stdout);
            if let Some(first_line) = text.lines().next() {
                let parts: Vec<&str> = first_line.split(',').map(|s| s.trim()).collect();
                if !parts.is_empty() && !parts[0].is_empty() {
                    let name = parts[0].to_string();
                    let vram_gb = parts
                        .get(1)
                        .and_then(|v| v.parse::<f64>().ok())
                        .map(|mb| ((mb / 1024.0) * 10.0).round() / 10.0);
                    return (true, name, vram_gb);
                }
            }
        }
    }

    (false, "CPU".to_string(), None)
}

fn first_backend_source(candidates: Vec<PathBuf>) -> Option<PathBuf> {
    candidates
        .into_iter()
        .find(|dir| dir.join("main.py").is_file() && dir.join("app").is_dir())
}

/// Backend sources staged into this build (`resources/backend`).
fn locate_packaged_backend_source(app: &AppHandle) -> Option<PathBuf> {
    let mut candidates: Vec<PathBuf> = Vec::new();

    if let Ok(res_dir) = app.path().resource_dir() {
        candidates.push(res_dir.join("resources").join("backend"));
        candidates.push(res_dir.join("backend"));
    }

    if let Ok(current_exe) = std::env::current_exe() {
        if let Some(exe_dir) = current_exe.parent() {
            candidates.push(exe_dir.join("resources").join("backend"));
            candidates.push(exe_dir.join("backend"));
        }
    }

    first_backend_source(candidates)
}

/// Locate the bundled pure-Python backend source tree, or the developer checkout.
fn locate_bundled_backend_source(app: &AppHandle) -> Option<PathBuf> {
    locate_packaged_backend_source(app).or_else(|| {
        let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        first_backend_source(vec![
            manifest_dir.join("resources").join("backend"),
            manifest_dir.join("..").join("..").join("backend"),
        ])
    })
}

fn is_venv_installed(install_dir: &Path) -> bool {
    let venv_py = if cfg!(target_os = "windows") {
        install_dir
            .join("runtime")
            .join("venv")
            .join("Scripts")
            .join("python.exe")
    } else {
        install_dir
            .join("runtime")
            .join("venv")
            .join("bin")
            .join("python")
    };
    let marker = install_dir.join("runtime").join("venv").join(READY_MARKER);
    let backend_main = install_dir.join("runtime").join("backend").join("main.py");
    venv_py.is_file() && marker.is_file() && backend_main.is_file()
}

/// Resolve how the backend should be launched if a runtime is already available.
fn resolve_runtime_launch(app: &AppHandle, install_dir: &Path) -> Option<RuntimeLaunch> {
    // 1. User-installed runtime inside `<install_dir>/runtime`
    if is_venv_installed(install_dir) {
        let python_exe = if cfg!(target_os = "windows") {
            install_dir
                .join("runtime")
                .join("venv")
                .join("Scripts")
                .join("python.exe")
        } else {
            install_dir
                .join("runtime")
                .join("venv")
                .join("bin")
                .join("python")
        };
        let backend_dir = install_dir.join("runtime").join("backend");
        return Some(RuntimeLaunch::InstalledVenv {
            python_exe,
            backend_dir,
            data_dir: install_dir.to_path_buf(),
        });
    }

    // 2. Portable build with `_internal` next to the executable
    if let Ok(current_exe) = std::env::current_exe() {
        if let Some(exe_dir) = current_exe.parent() {
            if exe_dir.join("_internal").is_dir() {
                for name in [
                    "rotofox-backend.exe",
                    "rotofox-backend-x86_64-pc-windows-msvc.exe",
                ] {
                    let candidate = exe_dir.join(name);
                    if candidate.is_file() {
                        return Some(RuntimeLaunch::PortableSidecar {
                            exe_path: candidate,
                            data_dir: install_dir.to_path_buf(),
                        });
                    }
                }
            }
        }
    }

    // 3. Developer mode (`cargo run` / `tauri dev`)
    if cfg!(debug_assertions) || std::env::var("ROTOFOX_DEV").as_deref() == Ok("1") {
        let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        let dev_backend = manifest_dir.join("..").join("..").join("backend");
        let dev_py = if cfg!(target_os = "windows") {
            dev_backend.join(".venv").join("Scripts").join("python.exe")
        } else {
            dev_backend.join(".venv").join("bin").join("python")
        };
        if dev_py.is_file() && dev_backend.join("main.py").is_file() {
            return Some(RuntimeLaunch::DevVenv {
                python_exe: dev_py,
                backend_dir: dev_backend.clone(),
                data_dir: dev_backend,
            });
        }
    }

    let _ = app;
    None
}

fn kill_child(mut child: Child) {
    let pid = child.id();
    #[cfg(target_os = "windows")]
    {
        let _ = Command::new("taskkill")
            .args(["/F", "/T", "/PID", &pid.to_string()])
            .creation_flags(CREATE_NO_WINDOW)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
    let _ = child.kill();
    let _ = child.wait();
}

fn spawn_backend_process(launch: RuntimeLaunch, info: &BackendInfo) -> std::io::Result<Child> {
    let mut cmd = match &launch {
        RuntimeLaunch::InstalledVenv {
            python_exe,
            backend_dir,
            data_dir,
        }
        | RuntimeLaunch::DevVenv {
            python_exe,
            backend_dir,
            data_dir,
        } => {
            let mut c = Command::new(python_exe);
            let main_py = backend_dir.join("main.py");
            c.arg(&main_py)
                .args(["--port", &info.port.to_string(), "--token", &info.token])
                .current_dir(backend_dir)
                .env("PYTHONPATH", backend_dir)
                .env("PYTHONUTF8", "1")
                .env("ROTOFOX_DATA_DIR", data_dir);
            c
        }
        RuntimeLaunch::PortableSidecar { exe_path, data_dir } => {
            let mut c = Command::new(exe_path);
            c.args(["--port", &info.port.to_string(), "--token", &info.token])
                .env("ROTOFOX_DATA_DIR", data_dir);
            if let Some(parent) = exe_path.parent() {
                c.current_dir(parent);
            }
            c
        }
    };

    // Portable and offline builds ship `checkpoints/` beside this executable.
    if let Ok(current_exe) = std::env::current_exe() {
        if let Some(exe_dir) = current_exe.parent() {
            cmd.env("ROTOFOX_APP_DIR", exe_dir);
        }
    }

    cmd.env("ROTOFOX_PORT", info.port.to_string())
        .env("ROTOFOX_TOKEN", &info.token)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    #[cfg(target_os = "windows")]
    cmd.creation_flags(CREATE_NO_WINDOW);

    let mut child = cmd.spawn()?;

    if let Some(stdout) = child.stdout.take() {
        std::thread::spawn(move || {
            let reader = BufReader::new(stdout);
            for line in reader.lines().map_while(Result::ok) {
                println!("[backend] {line}");
            }
        });
    }

    if let Some(stderr) = child.stderr.take() {
        std::thread::spawn(move || {
            let reader = BufReader::new(stderr);
            for line in reader.lines().map_while(Result::ok) {
                eprintln!("[backend] {line}");
            }
        });
    }

    Ok(child)
}

fn ensure_backend_running(app: &AppHandle, install_dir: &Path) -> bool {
    let proc_state = app.state::<BackendProcess>();
    // Held until the child is stored, so two callers cannot swap sources or spawn at once.
    let mut guard = match proc_state.0.lock() {
        Ok(g) => g,
        Err(p) => p.into_inner(),
    };
    if let Some(child) = guard.as_mut() {
        if matches!(child.try_wait(), Ok(None)) {
            return true;
        }
        *guard = None;
    }

    // An app upgrade replaces the bundled sources, not the copy the venv runs.
    if let Some(src) = locate_packaged_backend_source(app) {
        match update_deployed_backend(&src, install_dir) {
            Ok(true) => println!("RotoFox backend updated from {}", src.display()),
            Ok(false) => {}
            // The previous copy is still in place, so launch that one.
            Err(err) => eprintln!("Could not update the RotoFox backend: {err}"),
        }
    }

    let Some(launch) = resolve_runtime_launch(app, install_dir) else {
        return false;
    };

    let info = app.state::<BackendInfo>().inner().clone();
    match spawn_backend_process(launch, &info) {
        Ok(child) => {
            println!(
                "RotoFox backend started (pid {}, port {}).",
                child.id(),
                info.port
            );
            *guard = Some(child);
            true
        }
        Err(err) => {
            eprintln!("Failed to spawn RotoFox backend: {err}");
            false
        }
    }
}

fn shutdown_backend(state: &BackendProcess) {
    let child = match state.0.lock() {
        Ok(mut guard) => guard.take(),
        Err(poisoned) => poisoned.into_inner().take(),
    };

    if let Some(child) = child {
        kill_child(child);
        println!("RotoFox backend stopped.");
    }
}

/// Entries that are never deployed: Python's caches and version control.
fn is_generated(name: &str) -> bool {
    name == "__pycache__" || name == ".git" || name.ends_with(".pyc")
}

fn copy_dir_recursive(src: &Path, dst: &Path) -> std::io::Result<()> {
    fs::create_dir_all(dst)?;
    for entry in fs::read_dir(src)? {
        let entry = entry?;
        let file_type = entry.file_type()?;
        let name = entry.file_name();
        let name_str = name.to_string_lossy();
        if is_generated(&name_str) {
            continue;
        }
        let dest_path = dst.join(&name);
        if file_type.is_dir() {
            copy_dir_recursive(&entry.path(), &dest_path)?;
        } else {
            fs::copy(entry.path(), dest_path)?;
        }
    }
    Ok(())
}

/// Relative paths of the files under `root`, skipping what `copy_dir_recursive` skips.
fn source_files(root: &Path) -> std::io::Result<Vec<PathBuf>> {
    let mut files = Vec::new();
    let mut pending = vec![PathBuf::new()];
    while let Some(dir) = pending.pop() {
        for entry in fs::read_dir(root.join(&dir))? {
            let entry = entry?;
            let name = entry.file_name();
            if is_generated(&name.to_string_lossy()) {
                continue;
            }
            if entry.file_type()?.is_dir() {
                pending.push(dir.join(name));
            } else {
                files.push(dir.join(name));
            }
        }
    }
    files.sort();
    Ok(files)
}

/// A deployed `.py` that is no longer bundled is stale. Anything else there is the user's.
fn is_python_source(path: &Path) -> bool {
    path.extension()
        .is_some_and(|ext| ext.eq_ignore_ascii_case("py"))
}

/// True when the deployed tree holds every bundled file with the same bytes and no other
/// Python source. The sources are under 1 MB.
fn same_sources(bundled: &Path, deployed: &Path) -> std::io::Result<bool> {
    let files = source_files(bundled)?;
    if source_files(deployed)?
        .iter()
        .any(|file| is_python_source(file) && !files.contains(file))
    {
        return Ok(false);
    }
    for file in files {
        if fs::read(bundled.join(&file))? != fs::read(deployed.join(&file))? {
            return Ok(false);
        }
    }
    Ok(true)
}

/// Put the user's files from the deployed folder into its replacement. Hard links cost no
/// time or space however large the files are; a volume without them gets a copy.
fn carry_over_user_files(deployed: &Path, staging: &Path) -> std::io::Result<()> {
    for file in source_files(deployed)? {
        let (from, to) = (deployed.join(&file), staging.join(&file));
        if is_python_source(&file) || to.is_file() {
            continue;
        }
        if let Some(parent) = to.parent() {
            fs::create_dir_all(parent)?;
        }
        fs::hard_link(&from, &to).or_else(|_| fs::copy(&from, &to).map(drop))?;
    }
    Ok(())
}

/// Copy the backend sources to `<runtime_dir>/backend` through a sibling folder, so an
/// interrupted copy never leaves a half-written backend.
fn deploy_backend_sources(src: &Path, runtime_dir: &Path) -> std::io::Result<()> {
    let dest = runtime_dir.join("backend");
    let staging = runtime_dir.join("backend.new");
    let previous = runtime_dir.join("backend.old");

    if staging.exists() {
        fs::remove_dir_all(&staging)?;
    }
    copy_dir_recursive(src, &staging)?;

    // A developer checkout keeps sam2 / matanyone2 nested instead of flattened.
    let nested = [
        ("sam2", src.join("sam2_src").join("sam2")),
        (
            "matanyone2",
            src.join("third_party")
                .join("MatAnyone2")
                .join("matanyone2"),
        ),
    ];
    for (name, package) in nested {
        if package.is_dir() && !staging.join(name).is_dir() {
            copy_dir_recursive(&package, &staging.join(name))?;
        }
    }

    // A run killed between the two renames below left the only copy in `previous`.
    if !dest.exists() && previous.exists() {
        fs::rename(&previous, &dest)?;
    }
    // Before anything is moved or removed, so a failure leaves the old folder as it was.
    if dest.exists() {
        carry_over_user_files(&dest, &staging)?;
    }

    if previous.exists() {
        fs::remove_dir_all(&previous)?;
    }
    if dest.exists() {
        fs::rename(&dest, &previous)?;
    }
    if let Err(err) = fs::rename(&staging, &dest) {
        let _ = fs::rename(&previous, &dest);
        return Err(err);
    }
    let _ = fs::remove_dir_all(&previous);
    Ok(())
}

/// Redeploy an installed runtime's backend when the bundled sources differ. Python packages
/// are left alone. Returns whether anything was replaced.
fn update_deployed_backend(src: &Path, install_dir: &Path) -> std::io::Result<bool> {
    let runtime_dir = install_dir.join("runtime");
    if !runtime_dir.join("venv").join(READY_MARKER).is_file() {
        return Ok(false);
    }
    // An unreadable or missing deployed copy counts as different.
    if same_sources(src, &runtime_dir.join("backend")).unwrap_or(false) {
        return Ok(false);
    }
    deploy_backend_sources(src, &runtime_dir)?;
    Ok(true)
}

fn emit_install_progress(app: &AppHandle, progress: u8, stage: &str, detail: &str) {
    let _ = app.emit(
        "runtime-install-progress",
        InstallProgressPayload {
            progress,
            stage: stage.to_string(),
            detail: detail.to_string(),
        },
    );
}

/// Run `cmd`, handing each non-empty stderr line to `on_line`; a failure reports the last ones.
fn run_command_reading_stderr(
    mut cmd: Command,
    stage: &str,
    mut on_line: impl FnMut(&str),
) -> Result<(), String> {
    // Only stderr is read. A piped stdout nobody drains fills up and blocks the child forever.
    cmd.stdout(Stdio::null()).stderr(Stdio::piped());
    #[cfg(target_os = "windows")]
    cmd.creation_flags(CREATE_NO_WINDOW);

    let mut child = cmd
        .spawn()
        .map_err(|e| format!("Failed to start {stage}: {e}"))?;

    let mut last_lines: Vec<String> = Vec::new();
    if let Some(err_stream) = child.stderr.take() {
        for line in BufReader::new(err_stream).lines().map_while(Result::ok) {
            let trimmed = line.trim().to_string();
            if trimmed.is_empty() {
                continue;
            }
            on_line(&trimmed);
            if last_lines.len() >= 10 {
                last_lines.remove(0);
            }
            last_lines.push(trimmed);
        }
    }

    let status = child
        .wait()
        .map_err(|e| format!("Error waiting for {stage}: {e}"))?;

    if !status.success() {
        let summary = if last_lines.is_empty() {
            format!("Process exited with status {status}")
        } else {
            last_lines.join(" | ")
        };
        return Err(format!("{stage} failed: {summary}"));
    }

    Ok(())
}

fn run_command_with_progress(
    cmd: Command,
    app: &AppHandle,
    start_pct: u8,
    end_pct: u8,
    stage: &str,
) -> Result<(), String> {
    let span = (end_pct.saturating_sub(start_pct)) as u32;
    let mut step_count: u32 = 0;
    run_command_reading_stderr(cmd, stage, |line| {
        step_count = step_count.saturating_add(1);
        let bumped =
            start_pct + ((step_count.min(40) * span) / 40).min(span.saturating_sub(1)) as u8;
        emit_install_progress(app, bumped, stage, line);
    })
}

#[tauri::command]
fn stop_backend(state: State<'_, BackendProcess>) {
    shutdown_backend(&state);
}

#[tauri::command]
fn get_backend_info(state: State<'_, BackendInfo>) -> BackendInfo {
    state.inner().clone()
}

#[tauri::command]
fn get_runtime_status(app: AppHandle) -> RuntimeStatus {
    let install_dir = load_configured_install_dir();
    let (gpu_available, gpu_name, total_vram_gb) = detect_hardware();
    let installed = resolve_runtime_launch(&app, &install_dir).is_some();
    let running = if installed {
        ensure_backend_running(&app, &install_dir)
    } else {
        false
    };

    RuntimeStatus {
        installed,
        running,
        install_dir: install_dir.to_string_lossy().to_string(),
        gpu_available,
        gpu_name,
        total_vram_gb,
    }
}

#[tauri::command]
async fn install_ai_runtime(app: AppHandle, install_dir: String) -> Result<RuntimeStatus, String> {
    let app_clone = app.clone();
    tauri::async_runtime::spawn_blocking(move || {
        let target_dir = if install_dir.trim().is_empty() {
            load_configured_install_dir()
        } else {
            PathBuf::from(install_dir.trim())
        };

        fs::create_dir_all(&target_dir)
            .map_err(|e| format!("Cannot create directory {}: {e}", target_dir.display()))?;

        // Check write permission before starting a multi-gigabyte download
        let probe = target_dir.join(".rotofox_write_test");
        fs::write(&probe, b"ok")
            .map_err(|e| format!("Folder {} is not writable: {e}", target_dir.display()))?;
        let _ = fs::remove_file(&probe);

        save_configured_install_dir(&target_dir)?;

        let (gpu_available, gpu_name, total_vram_gb) = detect_hardware();

        // Stop any running backend before modifying runtime
        shutdown_backend(&app_clone.state::<BackendProcess>());

        // If the selected folder already has a ready runtime, simply start it!
        if is_venv_installed(&target_dir) {
            emit_install_progress(
                &app_clone,
                95,
                "Starting AI Engine",
                "Existing AI runtime found in selected folder. Starting server...",
            );
            let running = ensure_backend_running(&app_clone, &target_dir);
            emit_install_progress(&app_clone, 100, "Complete", "AI Engine is ready.");
            return Ok(RuntimeStatus {
                installed: true,
                running,
                install_dir: target_dir.to_string_lossy().to_string(),
                gpu_available,
                gpu_name,
                total_vram_gb,
            });
        }

        let runtime_dir = target_dir.join("runtime");
        let uv_dir = runtime_dir.join("uv");
        let python_install_dir = runtime_dir.join("python");
        let venv_dir = runtime_dir.join("venv");

        fs::create_dir_all(&uv_dir)
            .map_err(|e| format!("Failed to create runtime folder: {e}"))?;
        fs::create_dir_all(&python_install_dir)
            .map_err(|e| format!("Failed to create python folder: {e}"))?;

        // ── Stage 1: Download `uv` package manager (~14 MB) ──────────────────
        let uv_exe = uv_dir.join("uv.exe");
        if !uv_exe.is_file() {
            emit_install_progress(
                &app_clone,
                5,
                "Downloading Package Manager",
                "Fetching standalone uv installer...",
            );
            let zip_path = uv_dir.join("uv.zip");
            let mut curl_cmd = Command::new("curl.exe");
            curl_cmd.args([
                "-L",
                "--fail",
                "--retry",
                "3",
                "-o",
                &zip_path.to_string_lossy(),
                UV_ZIP_URL,
            ]);
            run_command_with_progress(
                curl_cmd,
                &app_clone,
                5,
                12,
                "Downloading Package Manager",
            )?;

            emit_install_progress(
                &app_clone,
                13,
                "Extracting Package Manager",
                "Unpacking uv.exe...",
            );
            let mut tar_cmd = Command::new("tar.exe");
            tar_cmd.args([
                "-xf",
                &zip_path.to_string_lossy(),
                "-C",
                &uv_dir.to_string_lossy(),
            ]);
            run_command_with_progress(
                tar_cmd,
                &app_clone,
                13,
                15,
                "Extracting Package Manager",
            )?;
            let _ = fs::remove_file(&zip_path);
        }

        // ── Stage 2: Create isolated Python 3.12 virtual environment ─────────
        emit_install_progress(
            &app_clone,
            16,
            "Installing Python 3.12 Runtime",
            "Creating isolated Python 3.12 environment in selected folder...",
        );
        let mut venv_cmd = Command::new(&uv_exe);
        venv_cmd
            .args([
                "venv",
                &venv_dir.to_string_lossy(),
                "--python",
                "3.12",
                "--clear",
            ])
            .env("UV_PYTHON_INSTALL_DIR", &python_install_dir)
            .env("UV_NO_CACHE", "1");
        run_command_with_progress(
            venv_cmd,
            &app_clone,
            16,
            30,
            "Installing Python 3.12 Runtime",
        )?;

        let venv_python = venv_dir.join("Scripts").join("python.exe");
        if !venv_python.is_file() {
            return Err(format!(
                "Python executable was not created at {}",
                venv_python.display()
            ));
        }

        // ── Stage 3: Install PyTorch (CUDA if NVIDIA GPU detected, else CPU) ─
        if gpu_available {
            emit_install_progress(
                &app_clone,
                32,
                "Installing PyTorch CUDA Engine",
                &format!("Downloading GPU-accelerated PyTorch for {gpu_name}..."),
            );
            let mut torch_cmd = Command::new(&uv_exe);
            torch_cmd
                .args([
                    "pip",
                    "install",
                    "--python",
                    &venv_python.to_string_lossy(),
                    "--no-cache",
                    "torch>=2.5.1",
                    "torchvision>=0.20.1",
                    "--index-url",
                    "https://download.pytorch.org/whl/cu124",
                ])
                .env("UV_PYTHON_INSTALL_DIR", &python_install_dir);

            if run_command_with_progress(
                torch_cmd,
                &app_clone,
                32,
                76,
                "Installing PyTorch CUDA Engine",
            )
            .is_err()
            {
                emit_install_progress(
                    &app_clone,
                    35,
                    "Installing PyTorch (CPU Fallback)",
                    "CUDA wheel download failed; falling back to CPU PyTorch...",
                );
                let mut cpu_cmd = Command::new(&uv_exe);
                cpu_cmd
                    .args([
                        "pip",
                        "install",
                        "--python",
                        &venv_python.to_string_lossy(),
                        "--no-cache",
                        "torch>=2.5.1",
                        "torchvision>=0.20.1",
                        "--index-url",
                        "https://download.pytorch.org/whl/cpu",
                    ])
                    .env("UV_PYTHON_INSTALL_DIR", &python_install_dir);
                run_command_with_progress(
                    cpu_cmd,
                    &app_clone,
                    35,
                    76,
                    "Installing PyTorch Engine",
                )?;
            }
        } else {
            emit_install_progress(
                &app_clone,
                32,
                "Installing PyTorch CPU Engine",
                "Downloading PyTorch runtime for CPU...",
            );
            let mut cpu_cmd = Command::new(&uv_exe);
            cpu_cmd
                .args([
                    "pip",
                    "install",
                    "--python",
                    &venv_python.to_string_lossy(),
                    "--no-cache",
                    "torch>=2.5.1",
                    "torchvision>=0.20.1",
                    "--index-url",
                    "https://download.pytorch.org/whl/cpu",
                ])
                .env("UV_PYTHON_INSTALL_DIR", &python_install_dir);
            run_command_with_progress(
                cpu_cmd,
                &app_clone,
                32,
                76,
                "Installing PyTorch CPU Engine",
            )?;
        }

        // ── Stage 4: Install FastAPI, OpenCV, Hydra, FFmpeg & AI dependencies
        emit_install_progress(
            &app_clone,
            78,
            "Installing AI & Video Libraries",
            "Installing FastAPI, OpenCV, Hydra, FFmpeg and SAM 2 dependencies...",
        );
        let mut deps_cmd = Command::new(&uv_exe);
        deps_cmd
            .args([
                "pip",
                "install",
                "--python",
                &venv_python.to_string_lossy(),
                "--no-cache",
                "fastapi>=0.115.6",
                "uvicorn[standard]>=0.34.0",
                "websockets>=13.1",
                "python-multipart>=0.0.20",
                "opencv-python>=4.10.0.84",
                "numpy>=1.26.4",
                "pillow>=11.1.0",
                "hydra-core>=1.3.2",
                "omegaconf>=2.3.0",
                "iopath>=0.1.10",
                "psutil>=6.1.1",
                "imageio-ffmpeg>=0.5.1",
                "tqdm>=4.67.1",
                "einops",
                "scipy",
                "timm",
                // MatAnyone 2 imports both at module level.
                "imageio",
                "huggingface_hub",
                "pyyaml",
            ])
            .env("UV_PYTHON_INSTALL_DIR", &python_install_dir);
        run_command_with_progress(
            deps_cmd,
            &app_clone,
            78,
            94,
            "Installing AI & Video Libraries",
        )?;

        // ── Stage 5: Copy bundled backend source & start backend server ──────
        emit_install_progress(
            &app_clone,
            95,
            "Deploying RotoFox Backend",
            "Copying SAM 2.1 and MatAnyone 2 modules...",
        );
        let src_backend = locate_bundled_backend_source(&app_clone)
            .ok_or_else(|| "Bundled backend resources not found in installation.".to_string())?;

        deploy_backend_sources(&src_backend, &runtime_dir)
            .map_err(|e| format!("Failed to copy backend sources: {e}"))?;

        let marker = venv_dir.join(READY_MARKER);
        fs::write(&marker, b"ready").map_err(|e| format!("Could not write ready marker: {e}"))?;

        emit_install_progress(
            &app_clone,
            98,
            "Starting AI Server",
            "Launching local RotoFox AI backend...",
        );
        let running = ensure_backend_running(&app_clone, &target_dir);
        emit_install_progress(&app_clone, 100, "Complete", "AI Engine installed and running!");

        Ok(RuntimeStatus {
            installed: true,
            running,
            install_dir: target_dir.to_string_lossy().to_string(),
            gpu_available,
            gpu_name,
            total_vram_gb,
        })
    })
    .await
    .map_err(|e| format!("Runtime installer task panicked: {e}"))?
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let backend_info = BackendInfo {
        host: "127.0.0.1".to_string(),
        port: find_free_port(),
        token: generate_session_token(),
    };

    let init_script = format!(
        "window.__ROTOFOX__ = {{ host: {:?}, port: {}, token: {:?} }};",
        backend_info.host, backend_info.port, backend_info.token
    );

    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_shell::init())
        .manage(BackendProcess(Mutex::new(None)))
        .manage(backend_info)
        .append_invoke_initialization_script(init_script)
        .invoke_handler(tauri::generate_handler![
            stop_backend,
            get_backend_info,
            get_runtime_status,
            install_ai_runtime
        ])
        .setup(move |app| {
            let install_dir = load_configured_install_dir();
            let handle = app.handle().clone();
            if ensure_backend_running(&handle, &install_dir) {
                println!(
                    "RotoFox backend launched from {}",
                    install_dir.display()
                );
            } else {
                println!(
                    "AI runtime not yet installed at {}; awaiting Setup Wizard.",
                    install_dir.display()
                );
            }
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building the RotoFox application")
        .run(|app_handle, event| {
            if let RunEvent::ExitRequested { .. } | RunEvent::Exit = event {
                shutdown_backend(&app_handle.state::<BackendProcess>());
            }
        });
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A fresh scratch folder holding an installed runtime and newer bundled sources.
    fn upgrade_fixture(name: &str) -> (PathBuf, PathBuf, PathBuf) {
        let root = std::env::temp_dir().join(format!("rotofox-{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let (bundled, install) = (root.join("bundled"), root.join("install"));
        write(&bundled.join("main.py"), "v2");
        write(&bundled.join("app").join("added.py"), "v2");
        write(
            &install.join("runtime").join("venv").join(READY_MARKER),
            "ready",
        );
        write(
            &install.join("runtime").join("backend").join("main.py"),
            "v1",
        );
        write(
            &install
                .join("runtime")
                .join("backend")
                .join("app")
                .join("removed.py"),
            "v1",
        );
        (root, bundled, install)
    }

    fn write(path: &Path, text: &str) {
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, text).unwrap();
    }

    #[test]
    fn an_upgrade_replaces_the_deployed_sources_once() {
        let (root, bundled, install) = upgrade_fixture("upgrade");
        let runtime = install.join("runtime");
        write(
            &runtime.join("backend.new").join("junk.py"),
            "left by a killed copy",
        );

        assert!(update_deployed_backend(&bundled, &install).unwrap());

        let backend = runtime.join("backend");
        assert_eq!(fs::read_to_string(backend.join("main.py")).unwrap(), "v2");
        assert_eq!(
            source_files(&backend).unwrap(),
            source_files(&bundled).unwrap()
        );
        assert!(!runtime.join("backend.new").exists() && !runtime.join("backend.old").exists());
        assert!(runtime.join("venv").join(READY_MARKER).is_file());

        // Python's own caches must not look like a change on the next launch.
        write(
            &backend.join("app").join("__pycache__").join("added.pyc"),
            "cache",
        );
        assert!(!update_deployed_backend(&bundled, &install).unwrap());
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    #[cfg(target_os = "windows")]
    fn a_failed_copy_keeps_the_working_backend() {
        use std::os::windows::fs::OpenOptionsExt;

        let (root, bundled, install) = upgrade_fixture("failed-copy");
        // Sharing nothing makes every read and copy of this file fail.
        let _locked = fs::OpenOptions::new()
            .read(true)
            .share_mode(0)
            .open(bundled.join("app").join("added.py"))
            .unwrap();

        assert!(update_deployed_backend(&bundled, &install).is_err());

        let backend = install.join("runtime").join("backend");
        assert_eq!(fs::read_to_string(backend.join("main.py")).unwrap(), "v1");
        assert!(backend.join("app").join("removed.py").is_file());
        drop(_locked);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_users_files_are_not_a_change_and_survive_an_upgrade() {
        let (root, bundled, install) = upgrade_fixture("user-files");
        let backend = install.join("runtime").join("backend");
        let clip = backend.join("exports").join("H\u{1b0}ng").join("clip.mov");
        write(&clip, "clip");

        assert!(update_deployed_backend(&bundled, &install).unwrap());

        assert_eq!(fs::read_to_string(&clip).unwrap(), "clip");
        assert_eq!(fs::read_to_string(backend.join("main.py")).unwrap(), "v2");
        assert!(!backend.join("app").join("removed.py").exists());
        // The next launch finds nothing to do, although the file is not in the bundle.
        assert!(!update_deployed_backend(&bundled, &install).unwrap());

        // A stale source is still a change.
        write(&backend.join("app").join("stale.py"), "v1");
        assert!(update_deployed_backend(&bundled, &install).unwrap());
        assert!(!backend.join("app").join("stale.py").exists());
        assert_eq!(fs::read_to_string(&clip).unwrap(), "clip");
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_file_that_cannot_be_carried_over_keeps_the_old_folder() {
        let (root, bundled, install) = upgrade_fixture("carry-over");
        let backend = install.join("runtime").join("backend");
        // The new bundle has a file where the user has a folder.
        write(&backend.join("exports").join("clip.mov"), "clip");
        write(&bundled.join("exports"), "v2");

        assert!(update_deployed_backend(&bundled, &install).is_err());

        assert_eq!(fs::read_to_string(backend.join("main.py")).unwrap(), "v1");
        assert_eq!(
            fs::read_to_string(backend.join("exports").join("clip.mov")).unwrap(),
            "clip"
        );
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_swap_that_was_cut_short_keeps_the_users_files() {
        let (root, bundled, install) = upgrade_fixture("cut-short");
        let runtime = install.join("runtime");
        write(
            &runtime.join("backend").join("exports").join("clip.mov"),
            "clip",
        );
        // Killed after the old folder was moved aside, before the new one arrived.
        fs::rename(runtime.join("backend"), runtime.join("backend.old")).unwrap();

        assert!(update_deployed_backend(&bundled, &install).unwrap());

        let clip = runtime.join("backend").join("exports").join("clip.mov");
        assert_eq!(fs::read_to_string(clip).unwrap(), "clip");
        assert!(!runtime.join("backend.old").exists());
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_folder_without_an_installed_runtime_is_left_alone() {
        let (root, bundled, _) = upgrade_fixture("not-installed");
        let empty = root.join("empty");

        assert!(!update_deployed_backend(&bundled, &empty).unwrap());
        assert!(!empty.exists());
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    #[cfg(target_os = "windows")]
    fn a_child_that_floods_stdout_still_finishes() {
        let (done, finished) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let mut cmd = Command::new("cmd.exe");
            // About 170 KB, far beyond any pipe buffer.
            cmd.args([
                "/C",
                "for /L %i in (1,1,4000) do @echo 0123456789012345678901234567890123456789",
            ]);
            let _ = done.send(run_command_reading_stderr(cmd, "flood", |_| {}));
        });

        assert_eq!(finished.recv_timeout(Duration::from_secs(60)), Ok(Ok(())));
    }
}
