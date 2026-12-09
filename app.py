from flask import Flask, render_template_string, request, redirect, url_for, flash, send_from_directory, jsonify
import os
import sys
import subprocess
import shutil
import traceback
import threading
import time
import zipfile
import re
from datetime import datetime
from functools import wraps
from collections import defaultdict

try:
    import psutil
    HAS_PSUTIL = True
except ImportError:
    HAS_PSUTIL = False

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "PN_PRO_PANEL_SECRET_77")

# ================= CONFIG =================
UPLOAD_FOLDER = "uploads"
LOGS_FOLDER = "logs"
REPOS_FOLDER = "repos"
RUN_FOLDER = "run_output"

MAX_UPLOAD_MB = 50  # 50MB for zip files
MAX_CONTENT_LENGTH = MAX_UPLOAD_MB * 1024 * 1024
PIP_TIMEOUT = 600       # 10 min for heavy packages
GIT_TIMEOUT = 600
RUN_TIMEOUT = 0         # 0 = no timeout (long-running bots)
MAX_OUTPUT_CHARS = 30000
LOG_MAX_BYTES = 5 * 1024 * 1024
MAX_CONCURRENT_TASKS = 5
RATE_LIMIT_PER_MIN = 30
MEMORY_THRESHOLD = 90

app.config['MAX_CONTENT_LENGTH'] = MAX_CONTENT_LENGTH

for folder in [UPLOAD_FOLDER, LOGS_FOLDER, REPOS_FOLDER, RUN_FOLDER]:
    os.makedirs(folder, exist_ok=True)

LOG_FILE = os.path.join(LOGS_FOLDER, "activity.log")
ERROR_LOG = os.path.join(LOGS_FOLDER, "errors.log")

# ================= RUNNING PROCESSES =================
running_processes = {}  # filename -> {process, log_file, start_time, type}
process_lock = threading.Lock()

# ================= CONCURRENCY =================
task_lock = threading.Lock()
active_tasks = 0
rate_limits = defaultdict(list)


def can_start_task():
    with task_lock:
        return active_tasks < MAX_CONCURRENT_TASKS


def start_task():
    global active_tasks
    with task_lock:
        active_tasks += 1


def end_task():
    global active_tasks
    with task_lock:
        active_tasks = max(0, active_tasks - 1)


def check_rate_limit(ip):
    now = time.time()
    with task_lock:
        rate_limits[ip] = [t for t in rate_limits[ip] if now - t < 60]
        if len(rate_limits[ip]) >= RATE_LIMIT_PER_MIN:
            return False
        rate_limits[ip].append(now)
        return True


def memory_ok():
    if not HAS_PSUTIL:
        return True
    try:
        return psutil.virtual_memory().percent < MEMORY_THRESHOLD
    except Exception:
        return True


# ================= HELPERS =================
def rotate_if_needed(path, max_bytes=LOG_MAX_BYTES):
    try:
        if os.path.exists(path) and os.path.getsize(path) > max_bytes:
            backup = path + ".old"
            if os.path.exists(backup):
                os.remove(backup)
            os.rename(path, backup)
    except Exception:
        pass


def log_activity(msg):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        rotate_if_needed(LOG_FILE)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def log_error(msg):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        rotate_if_needed(ERROR_LOG)
        with open(ERROR_LOG, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def read_logs(path, limit=200):
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()
        return [l.strip()[:500] for l in lines[-limit:]][::-1]
    except Exception:
        return []


def get_logs(limit=200):
    return read_logs(LOG_FILE, limit)


def get_errors(limit=100):
    return read_logs(ERROR_LOG, limit)


def trim_output(text):
    if not text:
        return "NO OUTPUT"
    text = text.strip()
    if len(text) > MAX_OUTPUT_CHARS:
        return text[:MAX_OUTPUT_CHARS] + f"\n\n... [TRUNCATED — {len(text) - MAX_OUTPUT_CHARS} more chars]"
    return text


def human_size(b):
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if b < 1024:
            return f"{b:.1f} {unit}"
        b /= 1024
    return f"{b:.1f} PB"


def get_system_stats():
    stats = {"ram_percent": 0, "disk_free_gb": 0, "active_runs": 0}
    try:
        total, used, free = shutil.disk_usage(".")
        stats["disk_free_gb"] = round(free / (1024**3), 1)
    except Exception:
        pass
    if HAS_PSUTIL:
        try:
            stats["ram_percent"] = psutil.virtual_memory().percent
        except Exception:
            pass
    else:
        try:
            with open("/proc/meminfo", "r") as f:
                info = {}
                for line in f:
                    parts = line.split()
                    if len(parts) >= 2:
                        info[parts[0].rstrip(":")] = int(parts[1])
                total_kb = info.get("MemTotal", 0)
                avail_kb = info.get("MemAvailable", info.get("MemFree", 0))
                if total_kb > 0:
                    stats["ram_percent"] = int(((total_kb - avail_kb) / total_kb) * 100)
        except Exception:
            pass
    with process_lock:
        stats["active_runs"] = len(running_processes)
    return stats


def safe_route(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        ip = request.remote_addr or "unknown"
        try:
            if not check_rate_limit(ip):
                flash("Too many requests. Please slow down.", "error")
                return redirect(url_for("index"))
            return f(*args, **kwargs)
        except MemoryError:
            log_error(f"OUT OF MEMORY in {f.__name__}")
            flash("Server ran out of memory — recovered.", "error")
            return redirect(url_for("index"))
        except Exception as e:
            tb = traceback.format_exc()
            log_error(f"ROUTE ERROR [{f.__name__}]: {e}\n{tb}")
            flash(f"Error: {str(e)[:120]}", "error")
            try:
                return redirect(url_for("index"))
            except Exception:
                return "<h3>Recovered.</h3>", 500
    return wrapper


# ================= AUTO PIP INSTALL =================
def auto_install_module(module_name):
    """Auto-install a Python module via pip"""
    package_map = {
        'telebot': 'pyTelegramBotAPI',
        'telegram': 'python-telegram-bot',
        'bs4': 'beautifulsoup4',
        'cv2': 'opencv-python',
        'yaml': 'PyYAML',
        'dotenv': 'python-dotenv',
        'dateutil': 'python-dateutil',
        'pil': 'Pillow',
        'PIL': 'Pillow',
        'sklearn': 'scikit-learn',
        'discord': 'discord.py',
        'pytz': 'pytz',
        'nacl': 'PyNaCl',
        'crypto': 'pycryptodome',
        'Crypto': 'pycryptodome',
    }
    package = package_map.get(module_name, module_name)
    log_activity(f"AUTO-INSTALL: {module_name} -> {package}")
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--no-cache-dir", package],
            capture_output=True, text=True, timeout=PIP_TIMEOUT,
            encoding="utf-8", errors="ignore"
        )
        output = (result.stdout or "") + (result.stderr or "")
        success = result.returncode == 0
        log_activity(f"AUTO-INSTALL {package} -> {'OK' if success else 'FAIL'}")
        if not success:
            log_error(f"AUTO-INSTALL FAIL {package}: {output[:300]}")
        return success, trim_output(output)
    except subprocess.TimeoutExpired:
        return False, "Install timeout"
    except Exception as e:
        return False, str(e)


def detect_missing_module(output):
    """Detect missing module from error output"""
    patterns = [
        r"ModuleNotFoundError: No module named '([^']+)'",
        r"ImportError: No module named '([^']+)'",
        r"ModuleNotFoundError: No module named \"([^\"]+)\"",
    ]
    for pattern in patterns:
        m = re.search(pattern, output)
        if m:
            return m.group(1).split('.')[0]
    return None


# ================= PROCESS MANAGEMENT =================
def kill_process_tree(pid):
    """Kill process and all children"""
    try:
        if HAS_PSUTIL:
            try:
                parent = psutil.Process(pid)
                children = parent.children(recursive=True)
                for child in children:
                    try:
                        child.terminate()
                    except Exception:
                        pass
                for child in children:
                    try:
                        child.kill()
                    except Exception:
                        pass
                try:
                    parent.terminate()
                    parent.wait(timeout=2)
                except Exception:
                    try:
                        parent.kill()
                    except Exception:
                        pass
                return True
            except psutil.NoSuchProcess:
                return True
        else:
            try:
                os.kill(pid, 9)
                return True
            except Exception:
                return False
    except Exception as e:
        log_error(f"Kill error for PID {pid}: {e}")
        return False


def run_script_background(filename, filepath):
    """Run Python script in background with auto-install and auto-restart"""
    log_file_path = os.path.join(RUN_FOLDER, f"{filename}.log")

    def runner():
        max_auto_installs = 10
        auto_install_count = 0
        restart_count = 0
        max_restarts = 3

        while restart_count < max_restarts:
            try:
                with open(log_file_path, "a", encoding="utf-8", errors="ignore") as log_file:
                    log_file.write(f"\n{'='*60}\n")
                    log_file.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] STARTING: {filename}\n")
                    log_file.write(f"{'='*60}\n")
                    log_file.flush()

                    process = subprocess.Popen(
                        [sys.executable, "-u", filepath],
                        cwd=UPLOAD_FOLDER,
                        stdout=log_file, stderr=log_file,
                        stdin=subprocess.DEVNULL,
                        encoding="utf-8", errors="ignore"
                    )

                    with process_lock:
                        running_processes[filename] = {
                            "process": process,
                            "log_file": log_file_path,
                            "start_time": datetime.now(),
                            "pid": process.pid,
                            "restart_count": restart_count
                        }

                    log_activity(f"RUN STARTED: {filename} (PID: {process.pid})")

                    # Wait for process to finish or crash
                    try:
                        return_code = process.wait()
                    except Exception as e:
                        log_error(f"Wait error {filename}: {e}")
                        return_code = -1

                    # Read output to detect missing modules
                    try:
                        with open(log_file_path, "r", encoding="utf-8", errors="ignore") as f:
                            recent_output = f.read()[-10000:]
                    except Exception:
                        recent_output = ""

                    # Auto-install missing modules
                    missing = detect_missing_module(recent_output)
                    if missing and auto_install_count < max_auto_installs:
                        auto_install_count += 1
                        log_file.write(f"\n[AUTO-INSTALL] Missing module: {missing}\n")
                        log_file.flush()
                        success, out = auto_install_module(missing)
                        if success:
                            log_file.write(f"[AUTO-INSTALL] {missing} installed. Retrying...\n")
                            log_file.flush()
                            continue  # Retry immediately
                        else:
                            log_file.write(f"[AUTO-INSTALL] Failed: {out[:500]}\n")
                            log_file.flush()

                    # Non-zero exit -> maybe crash
                    if return_code != 0:
                        restart_count += 1
                        log_file.write(f"\n[CRASH] Exit code: {return_code}. Restart {restart_count}/{max_restarts} in 5s...\n")
                        log_file.flush()
                        log_activity(f"RUN CRASHED: {filename} (exit {return_code}, restart {restart_count})")
                        time.sleep(5)
                        continue

                    # Normal exit
                    log_file.write(f"\n[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] PROCESS EXITED (code 0)\n")
                    log_file.flush()
                    break

            except Exception as e:
                log_error(f"RUNNER ERROR {filename}: {e}\n{traceback.format_exc()}")
                restart_count += 1
                time.sleep(5)

        # Cleanup
        with process_lock:
            if filename in running_processes:
                del running_processes[filename]
        log_activity(f"RUN ENDED: {filename}")

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    return thread


def is_running(filename):
    """Check if a script is running"""
    with process_lock:
        if filename not in running_processes:
            return False
        info = running_processes[filename]
        proc = info.get("process")
        if proc and proc.poll() is None:
            return True
        # Process died
        del running_processes[filename]
        return False


def stop_script(filename):
    """Stop a running script"""
    with process_lock:
        if filename not in running_processes:
            return False
        info = running_processes[filename]
        pid = info.get("pid")
    if pid:
        kill_process_tree(pid)
    with process_lock:
        if filename in running_processes:
            del running_processes[filename]
    log_activity(f"RUN STOPPED: {filename}")
    return True


def get_run_log(filename, tail_lines=200):
    """Get last N lines of run log"""
    log_path = os.path.join(RUN_FOLDER, f"{filename}.log")
    if not os.path.exists(log_path):
        return "No log file found."
    try:
        with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()
        return trim_output("".join(lines[-tail_lines:]))
    except Exception as e:
        return f"Error reading log: {e}"


# ================= BASE TEMPLATE =================
BASE = """
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>PN PRO PANEL</title>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>
* { margin: 0; padding: 0; box-sizing: border-box; }
body {
    font-family: 'Inter', sans-serif;
    background: #0a0e17;
    color: #cbd5e1;
    min-height: 100vh;
    font-size: 14px;
}
.navbar {
    background: #0f1523;
    border-bottom: 1px solid #1e293b;
    padding: 0 28px;
    height: 56px;
    display: flex;
    justify-content: center;
    align-items: center;
    position: sticky;
    top: 0;
    z-index: 100;
}
.navbar .brand {
    font-size: 16px;
    font-weight: 700;
    color: #f1f5f9;
    letter-spacing: 0.5px;
    display: flex;
    align-items: center;
    gap: 10px;
}
.navbar .brand .dot {
    width: 8px; height: 8px; border-radius: 50%;
    background: #22c55e;
    box-shadow: 0 0 8px #22c55e;
}
.container { max-width: 1100px; margin: 0 auto; padding: 28px 24px; }
.tabs {
    display: flex;
    gap: 4px;
    margin: 0 auto 24px;
    background: #0f1523;
    padding: 4px;
    border-radius: 10px;
    border: 1px solid #1e293b;
    width: fit-content;
}
.tabs a {
    width: 44px; height: 40px;
    border-radius: 7px;
    display: flex;
    align-items: center;
    justify-content: center;
    color: #94a3b8;
    transition: 0.15s;
    position: relative;
}
.tabs a svg { width: 18px; height: 18px; }
.tabs a.active { background: #1e293b; color: #60a5fa; }
.tabs a:hover:not(.active) { color: #e2e8f0; }
.tabs a::after {
    content: attr(data-tip);
    position: absolute;
    bottom: -30px;
    left: 50%;
    transform: translateX(-50%);
    background: #1e293b;
    color: #e2e8f0;
    font-size: 11px;
    padding: 4px 8px;
    border-radius: 5px;
    white-space: nowrap;
    opacity: 0;
    pointer-events: none;
    transition: 0.15s;
    z-index: 10;
}
.tabs a:hover::after { opacity: 1; }
.card {
    background: #0f1523;
    border: 1px solid #1e293b;
    border-radius: 10px;
    padding: 20px 22px;
    margin-bottom: 16px;
}
.card .card-head {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 4px;
}
.card h2 { font-size: 14px; font-weight: 600; color: #f1f5f9; }
.card p.desc { font-size: 12.5px; color: #64748b; margin-bottom: 14px; }
.badge {
    font-size: 11px;
    font-weight: 600;
    color: #94a3b8;
    background: #1e293b;
    padding: 3px 9px;
    border-radius: 20px;
}
input[type="text"], input[type="file"] {
    width: 100%;
    padding: 9px 12px;
    background: #0a0e17;
    border: 1px solid #1e293b;
    border-radius: 7px;
    color: #e2e8f0;
    font-family: inherit;
    font-size: 13px;
    margin-bottom: 10px;
}
input:focus { outline: none; border-color: #3b82f6; }
input::placeholder { color: #475569; }
input[type="file"]::file-selector-button {
    background: #1e293b; color: #cbd5e1; border: none;
    padding: 6px 12px; border-radius: 5px; cursor: pointer;
    font-family: inherit; font-size: 12px; margin-right: 10px;
}
button.btn, a.btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 5px;
    padding: 8px 16px;
    border: none;
    border-radius: 7px;
    font-family: inherit;
    font-weight: 500;
    font-size: 12.5px;
    cursor: pointer;
    text-decoration: none;
    transition: 0.15s;
    background: #2563eb;
    color: #fff;
    white-space: nowrap;
}
button.btn:hover, a.btn:hover { background: #1d4ed8; }
.btn-green { background: #16a34a !important; }
.btn-green:hover { background: #15803d !important; }
.btn-red { background: #dc2626 !important; }
.btn-red:hover { background: #b91c1c !important; }
.btn-purple { background: #7c3aed !important; }
.btn-purple:hover { background: #6d28d9 !important; }
.btn-yellow { background: #eab308 !important; color: #0a0e17 !important; }
.btn-yellow:hover { background: #ca8a04 !important; }
.action-icons { display: flex; gap: 14px; align-items: center; justify-content: flex-end; }
.action-icons form { display: inline-flex; margin: 0; padding: 0; }
.icon-btn {
    background: transparent;
    border: none;
    padding: 2px;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    transition: 0.15s;
    position: relative;
}
.icon-btn svg { width: 17px; height: 17px; }
.icon-btn.run { color: #22c55e; }
.icon-btn.run:hover { color: #4ade80; transform: scale(1.15); }
.icon-btn.stop { color: #f59e0b; }
.icon-btn.stop:hover { color: #fbbf24; transform: scale(1.15); }
.icon-btn.logs { color: #60a5fa; }
.icon-btn.logs:hover { color: #93c5fd; transform: scale(1.15); }
.icon-btn.del { color: #ef4444; }
.icon-btn.del:hover { color: #f87171; transform: scale(1.15); }
.icon-btn::after {
    content: attr(data-tip);
    position: absolute;
    bottom: -26px;
    left: 50%;
    transform: translateX(-50%);
    background: #1e293b;
    color: #e2e8f0;
    font-size: 10.5px;
    padding: 3px 7px;
    border-radius: 4px;
    white-space: nowrap;
    opacity: 0;
    pointer-events: none;
    transition: 0.15s;
    z-index: 10;
}
.icon-btn:hover::after { opacity: 1; }
.flash {
    padding: 11px 15px;
    border-radius: 7px;
    margin-bottom: 16px;
    font-size: 13px;
    font-weight: 500;
}
.flash-success { background: rgba(34,197,94,0.1); color: #4ade80; border: 1px solid rgba(34,197,94,0.3); }
.flash-error { background: rgba(239,68,68,0.1); color: #f87171; border: 1px solid rgba(239,68,68,0.3); }
pre.output {
    background: #060911;
    border: 1px solid #1e293b;
    border-radius: 7px;
    padding: 12px 14px;
    font-family: 'JetBrains Mono', monospace;
    font-size: 12px;
    color: #94a3b8;
    max-height: 500px;
    overflow: auto;
    white-space: pre-wrap;
    word-break: break-word;
    margin-top: 10px;
    line-height: 1.55;
}
pre.output.ok { color: #4ade80; border-color: rgba(34,197,94,0.3); }
pre.output.fail { color: #f87171; border-color: rgba(239,68,68,0.3); }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th, td {
    padding: 9px 12px;
    text-align: left;
    border-bottom: 1px solid #1e293b;
}
th {
    color: #64748b;
    font-size: 11px;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.6px;
}
tr:last-child td { border-bottom: none; }
tr:hover { background: rgba(59,130,246,0.04); }
td a.dl { color: #60a5fa; text-decoration: none; font-weight: 500; }
td a.dl:hover { text-decoration: underline; }
.muted { color: #64748b; font-size: 12px; }
.empty { text-align: center; color: #475569; padding: 28px 20px; font-size: 13px; }
.stats { display: grid; grid-template-columns: repeat(4,1fr); gap: 12px; margin-bottom: 18px; }
.stat {
    background: #0f1523;
    border: 1px solid #1e293b;
    border-radius: 10px;
    padding: 15px 18px;
}
.stat .label {
    font-size: 11px;
    color: #64748b;
    text-transform: uppercase;
    letter-spacing: 0.5px;
    margin-bottom: 6px;
    font-weight: 500;
}
.stat .value { font-size: 20px; font-weight: 700; color: #f1f5f9; }
.stat .value.warn { color: #f59e0b; }
.stat .value.danger { color: #ef4444; }
.health-bar {
    height: 5px;
    background: #1e293b;
    border-radius: 3px;
    overflow: hidden;
    margin-top: 8px;
}
.health-bar .fill {
    height: 100%;
    background: #22c55e;
    transition: 0.3s;
}
.health-bar .fill.warn { background: #f59e0b; }
.health-bar .fill.danger { background: #ef4444; }
.status-running { color: #22c55e; font-weight: 600; }
.status-stopped { color: #ef4444; font-weight: 600; }
.log-line {
    font-family: 'JetBrains Mono', monospace;
    font-size: 11.5px;
    padding: 6px 10px;
    border-bottom: 1px solid #1e293b;
    color: #94a3b8;
    white-space: pre-wrap;
    word-break: break-all;
    line-height: 1.5;
}
.log-line:last-child { border-bottom: none; }
.log-line:hover { background: rgba(59,130,246,0.04); color: #cbd5e1; }
.log-line.err { color: #f87171; }
.footer { text-align: center; color: #475569; font-size: 12px; padding: 24px; }
.spinner {
    display: inline-block;
    width: 12px; height: 12px;
    border: 2px solid rgba(255,255,255,0.3);
    border-top-color: #fff;
    border-radius: 50%;
    animation: spin 0.7s linear infinite;
}
@keyframes spin { to { transform: rotate(360deg); } }
@media (max-width: 768px) {
    .stats { grid-template-columns: repeat(2,1fr); }
}
@media (max-width: 640px) {
    .stats { grid-template-columns: 1fr; }
    .container { padding: 16px; }
    .navbar { padding: 0 16px; }
}
</style>
</head>
<body>
<div class="navbar">
    <div class="brand"><span class="dot"></span> PN PRO PANEL</div>
</div>
<div class="container">
    {% with messages = get_flashed_messages(with_categories=true) %}
        {% if messages %}
            {% for cat, msg in messages %}
                <div class="flash flash-{{ cat }}">{{ msg }}</div>
            {% endfor %}
        {% endif %}
    {% endwith %}
    <div class="tabs">
        <a href="{{ url_for('index') }}" class="{{ 'active' if active=='home' else '' }}" data-tip="Files & Run">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M13 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/><polyline points="13 2 13 9 20 9"/></svg>
        </a>
        <a href="{{ url_for('logs') }}" class="{{ 'active' if active=='logs' else '' }}" data-tip="Logs">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/></svg>
        </a>
        <a href="{{ url_for('install_page') }}" class="{{ 'active' if active=='install' else '' }}" data-tip="Pip Install">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/><polyline points="3.27 6.96 12 12.01 20.73 6.96"/><line x1="12" y1="22.08" x2="12" y2="12"/></svg>
        </a>
        <a href="{{ url_for('github_page') }}" class="{{ 'active' if active=='github' else '' }}" data-tip="GitHub">
            <svg viewBox="0 0 24 24" fill="currentColor"><path d="M12 .5C5.73.5.5 5.73.5 12c0 5.08 3.29 9.39 7.86 10.91.58.11.79-.25.79-.56v-2.17c-3.2.7-3.87-1.36-3.87-1.36-.52-1.33-1.28-1.69-1.28-1.69-1.05-.71.08-.7.08-.7 1.16.08 1.77 1.19 1.77 1.19 1.03 1.77 2.7 1.26 3.36.96.1-.75.4-1.26.73-1.55-2.55-.29-5.24-1.28-5.24-5.69 0-1.26.45-2.29 1.19-3.1-.12-.29-.52-1.46.11-3.05 0 0 .97-.31 3.18 1.18a11.1 11.1 0 0 1 5.79 0c2.2-1.49 3.17-1.18 3.17-1.18.63 1.59.23 2.76.11 3.05.74.81 1.19 1.84 1.19 3.1 0 4.42-2.69 5.4-5.26 5.68.41.36.78 1.06.78 2.14v3.17c0 .31.21.67.8.56A11.5 11.5 0 0 0 23.5 12C23.5 5.73 18.27.5 12 .5z"/></svg>
        </a>
    </div>
    {% block content %}{% endblock %}
    <div class="footer">PN PRO PANEL</div>
</div>
<script>
document.querySelectorAll('form').forEach(f => {
    f.addEventListener('submit', () => {
        const btn = f.querySelector('button[type="submit"]');
        if (btn && !btn.classList.contains('icon-btn')) {
            btn.disabled = true;
            btn.innerHTML = '<span class="spinner"></span> Working...';
        }
    });
});
</script>
</body>
</html>
"""

# ================= HOME =================
HOME_PAGE = BASE.replace("{% block content %}{% endblock %}", """
<div class="stats">
    <div class="stat">
        <div class="label">RAM Usage</div>
        <div class="value {{ 'danger' if sys.ram_percent > 85 else ('warn' if sys.ram_percent > 70 else '') }}">{{ sys.ram_percent }}%</div>
        <div class="health-bar"><div class="fill {{ 'danger' if sys.ram_percent > 85 else ('warn' if sys.ram_percent > 70 else '') }}" style="width:{{ sys.ram_percent }}%"></div></div>
    </div>
    <div class="stat">
        <div class="label">Disk Free</div>
        <div class="value {{ 'warn' if sys.disk_free_gb < 2 else '' }}">{{ sys.disk_free_gb }} GB</div>
    </div>
    <div class="stat">
        <div class="label">Files</div>
        <div class="value">{{ files|length }}</div>
    </div>
    <div class="stat">
        <div class="label">Running</div>
        <div class="value">{{ sys.active_runs }}</div>
    </div>
</div>

<div class="card">
    <div class="card-head">
        <h2>Upload File</h2>
        <span class="badge">MAX {{ max_upload_mb }} MB</span>
    </div>
    <p class="desc">Upload .py files or .zip archives (auto-extracts and runs main.py). Large files up to {{ max_upload_mb }}MB.</p>
    <form method="POST" action="{{ url_for('upload') }}" enctype="multipart/form-data">
        <input type="file" name="file" required>
        <button type="submit" class="btn btn-green">Upload File</button>
    </form>
</div>

<div class="card">
    <div class="card-head">
        <h2>Deployed Files</h2>
        <span class="badge">{{ files|length }}</span>
    </div>
    <p class="desc">Run, stop, view logs, or delete files. Python files auto-install missing modules.</p>
    {% if files %}
    <table>
        <thead><tr><th>#</th><th>Filename</th><th>Status</th><th style="text-align:right">Actions</th></tr></thead>
        <tbody>
            {% for f in files %}
            <tr>
                <td class="muted">{{ loop.index }}</td>
                <td><a class="dl" href="{{ url_for('download', filename=f.name) }}">{{ f.name }}</a> <span class="muted">({{ f.size }})</span></td>
                <td>
                    {% if f.running %}
                        <span class="status-running">● RUNNING</span>
                    {% else %}
                        <span class="status-stopped">● STOPPED</span>
                    {% endif %}
                </td>
                <td>
                    <div class="action-icons">
                        {% if f.name.endswith('.py') or f.name.endswith('.js') %}
                            {% if f.running %}
                            <form method="POST" action="{{ url_for('stop_file', filename=f.name) }}">
                                <button class="icon-btn stop" data-tip="Stop" title="Stop" type="submit">
                                    <svg viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>
                                </button>
                            </form>
                            {% else %}
                            <form method="POST" action="{{ url_for('run_file', filename=f.name) }}">
                                <button class="icon-btn run" data-tip="Run" title="Run" type="submit">
                                    <svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>
                                </button>
                            </form>
                            {% endif %}
                            <a href="{{ url_for('view_logs', filename=f.name) }}" class="icon-btn logs" data-tip="Logs" title="Logs">
                                <svg viewBox="0 0 24 24" fill="currentColor"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8" fill="none" stroke="currentColor" stroke-width="2"/><line x1="16" y1="13" x2="8" y2="13" stroke="currentColor" stroke-width="2"/><line x1="16" y1="17" x2="8" y2="17" stroke="currentColor" stroke-width="2"/></svg>
                            </a>
                        {% endif %}
                        <form method="POST" action="{{ url_for('delete_file', filename=f.name) }}">
                            <button class="icon-btn del" data-tip="Delete" title="Delete" type="submit"
                                    onclick="return confirm('Delete {{ f.name }}?')">
                                <svg viewBox="0 0 24 24" fill="currentColor"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/></svg>
                            </button>
                        </form>
                    </div>
                </td>
            </tr>
            {% endfor %}
        </tbody>
    </table>
    {% else %}
    <div class="empty">No files uploaded yet</div>
    {% endif %}
</div>
""")

# ================= VIEW LOGS =================
VIEW_LOGS_PAGE = BASE.replace("{% block content %}{% endblock %}", """
<div class="card">
    <div class="card-head">
        <h2>Logs — {{ filename }}</h2>
        <span class="badge">{{ 'RUNNING' if running else 'STOPPED' }}</span>
    </div>
    <p class="desc">Live log output. Refresh to see latest.</p>
    <div style="display:flex; gap:8px; margin-bottom:12px; flex-wrap:wrap;">
        <a href="{{ url_for('view_logs', filename=filename) }}" class="btn btn-purple">Refresh</a>
        <a href="{{ url_for('index') }}" class="btn">Back to Files</a>
        <form method="POST" action="{{ url_for('clear_run_log', filename=filename) }}" style="display:inline">
            <button class="btn btn-red" onclick="return confirm('Clear logs?')">Clear Logs</button>
        </form>
    </div>
    <pre class="output {{ 'ok' if running else 'fail' }}">{{ log_content }}</pre>
</div>
""")

# ================= LOGS =================
LOGS_PAGE = BASE.replace("{% block content %}{% endblock %}", """
<div class="card">
    <div class="card-head">
        <h2>Activity Logs</h2>
        <span class="badge">{{ logs|length }} entries</span>
    </div>
    <p class="desc">All server activity is recorded here.</p>
    <form method="POST" action="{{ url_for('clear_logs') }}" style="margin-bottom:14px">
        <button class="btn btn-red" onclick="return confirm('Clear all logs?')">Clear All Logs</button>
    </form>
    {% if logs %}
        {% for line in logs %}
            <div class="log-line">{{ line }}</div>
        {% endfor %}
    {% else %}
        <div class="empty">No activity recorded yet</div>
    {% endif %}
</div>
<div class="card">
    <div class="card-head">
        <h2 style="color:#f87171">Error Logs</h2>
        <span class="badge">{{ errors|length }} entries</span>
    </div>
    <p class="desc">Crashes and errors are captured here for recovery.</p>
    {% if errors %}
        {% for line in errors %}
            <div class="log-line err">{{ line }}</div>
        {% endfor %}
    {% else %}
        <div class="empty">No errors — everything is healthy ✅</div>
    {% endif %}
</div>
""")

# ================= INSTALL =================
INSTALL_PAGE = BASE.replace("{% block content %}{% endblock %}", """
<div class="card">
    <div class="card-head">
        <h2>Install Python Package</h2>
        <span class="badge">TIMEOUT {{ pip_timeout }}s</span>
    </div>
    <p class="desc">Enter a package name (e.g. requests, pyTelegramBotAPI). Multiple packages: space separated.</p>
    <form method="POST" action="{{ url_for('install_page') }}">
        <input type="text" name="package" placeholder="package-name" required>
        <button type="submit" class="btn btn-green">Install Package</button>
    </form>
</div>
{% if output %}
<div class="card">
    <div class="card-head">
        <h2>Install Logs — {{ last_pkg }}</h2>
        <span class="badge">{{ 'SUCCESS' if success else 'FAILED' }}</span>
    </div>
    <pre class="output {{ 'ok' if success else 'fail' }}">{{ output }}</pre>
</div>
{% endif %}
""")

# ================= GITHUB =================
GITHUB_PAGE = BASE.replace("{% block content %}{% endblock %}", """
<div class="card">
    <div class="card-head">
        <h2>Clone GitHub Repository</h2>
        <span class="badge">TIMEOUT {{ git_timeout }}s</span>
    </div>
    <p class="desc">Paste a GitHub repository URL to clone.</p>
    <form method="POST" action="{{ url_for('github_page') }}">
        <input type="text" name="repo_url" placeholder="https://github.com/user/repo.git" required>
        <button type="submit" class="btn btn-green">Clone Repository</button>
    </form>
</div>
{% if output %}
<div class="card">
    <div class="card-head">
        <h2>Clone Output</h2>
        <span class="badge">{{ 'SUCCESS' if success else 'FAILED' }}</span>
    </div>
    <pre class="output {{ 'ok' if success else 'fail' }}">{{ output }}</pre>
</div>
{% endif %}
<div class="card">
    <div class="card-head">
        <h2>Cloned Repositories</h2>
        <span class="badge">{{ repos|length }}</span>
    </div>
    {% if repos %}
    <table>
        <thead><tr><th>#</th><th>Repository</th><th style="text-align:right">Actions</th></tr></thead>
        <tbody>
            {% for r in repos %}
            <tr>
                <td class="muted">{{ loop.index }}</td>
                <td style="color:#60a5fa;font-weight:500">{{ r }}</td>
                <td>
                    <div class="action-icons">
                        <form method="POST" action="{{ url_for('delete_repo', name=r) }}">
                            <button class="icon-btn del" data-tip="Delete" title="Delete" type="submit"
                                    onclick="return confirm('Delete repo {{ r }}?')">
                                <svg viewBox="0 0 24 24" fill="currentColor"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/></svg>
                            </button>
                        </form>
                    </div>
                </td>
            </tr>
            {% endfor %}
        </tbody>
    </table>
    {% else %}
    <div class="empty">No repositories cloned yet</div>
    {% endif %}
</div>
""")


# ================= ROUTES =================
@app.route("/")
@safe_route
def index():
    files = []
    try:
        for f in sorted(os.listdir(UPLOAD_FOLDER)):
            path = os.path.join(UPLOAD_FOLDER, f)
            if os.path.isfile(path):
                files.append({
                    "name": f,
                    "size": human_size(os.path.getsize(path)),
                    "running": is_running(f)
                })
    except Exception as e:
        log_error(f"index file list error: {e}")

    return render_template_string(
        HOME_PAGE, active="home", files=files,
        sys=get_system_stats(),
        max_upload_mb=MAX_UPLOAD_MB
    )


@app.route("/upload", methods=["POST"])
@safe_route
def upload():
    if get_system_stats()["disk_free_gb"] < 1:
        flash("Not enough disk space.", "error")
        return redirect(url_for("index"))

    f = request.files.get("file")
    if not f or not f.filename:
        flash("No file selected.", "error")
        return redirect(url_for("index"))

    filename = os.path.basename(f.filename).replace("..", "_")
    if not filename:
        flash("Invalid filename.", "error")
        return redirect(url_for("index"))

    ext = os.path.splitext(filename)[1].lower()
    if ext not in ['.py', '.js', '.zip']:
        flash("Only .py, .js, .zip files allowed.", "error")
        return redirect(url_for("index"))

    path = os.path.join(UPLOAD_FOLDER, filename)

    try:
        chunk_size = 512 * 1024
        with open(path, "wb") as out:
            while True:
                chunk = f.stream.read(chunk_size)
                if not chunk:
                    break
                out.write(chunk)
    except Exception as e:
        log_error(f"UPLOAD FAIL {filename}: {e}")
        flash(f"Upload failed: {str(e)[:100]}", "error")
        return redirect(url_for("index"))

    size = human_size(os.path.getsize(path))
    log_activity(f"UPLOADED: {filename} ({size})")

    # Handle ZIP: extract
    if ext == '.zip':
        try:
            extract_dir = os.path.join(UPLOAD_FOLDER, filename.replace('.zip', '') + '_extracted')
            os.makedirs(extract_dir, exist_ok=True)
            with zipfile.ZipFile(path, 'r') as z:
                for member in z.infolist():
                    member_path = os.path.abspath(os.path.join(extract_dir, member.filename))
                    if not member_path.startswith(os.path.abspath(extract_dir)):
                        raise Exception(f"Unsafe path: {member.filename}")
                z.extractall(extract_dir)
            # Find main .py or .js
            extracted = os.listdir(extract_dir)
            py_files = [x for x in extracted if x.endswith('.py')]
            js_files = [x for x in extracted if x.endswith('.js')]
            main = None
            for cand in ['main.py', 'app.py', 'bot.py', 'HOSTINGH.py', 'index.js', 'main.js', 'bot.js', 'app.js']:
                if cand in extracted:
                    main = cand
                    break
            if not main:
                if py_files:
                    main = py_files[0]
                elif js_files:
                    main = js_files[0]
            # Move files to upload root
            if main:
                for item in extracted:
                    src = os.path.join(extract_dir, item)
                    dst = os.path.join(UPLOAD_FOLDER, item)
                    if os.path.isdir(dst):
                        shutil.rmtree(dst, ignore_errors=True)
                    elif os.path.exists(dst):
                        os.remove(dst)
                    shutil.move(src, dst)
                shutil.rmtree(extract_dir, ignore_errors=True)
                os.remove(path)
                flash(f"ZIP extracted. Main file: {main}. Click Run to start.", "success")
            else:
                flash("ZIP extracted but no .py/.js found.", "error")
        except Exception as e:
            log_error(f"ZIP extract error: {e}")
            flash(f"ZIP extract error: {str(e)[:100]}", "error")
    else:
        flash(f"File '{filename}' uploaded successfully ({size}).", "success")

    return redirect(url_for("index"))


@app.route("/download/<path:filename>")
@safe_route
def download(filename):
    log_activity(f"DOWNLOADED: {filename}")
    return send_from_directory(UPLOAD_FOLDER, filename, as_attachment=True)


@app.route("/delete/<path:filename>", methods=["POST"])
@safe_route
def delete_file(filename):
    path = os.path.join(UPLOAD_FOLDER, filename)
    if not os.path.exists(path):
        flash("File not found.", "error")
        return redirect(url_for("index"))

    # Stop if running
    if is_running(filename):
        stop_script(filename)
        time.sleep(1)

    try:
        os.remove(path)
        log_activity(f"DELETED FILE: {filename}")
        flash(f"File '{filename}' deleted.", "success")
    except Exception as e:
        flash(f"Could not delete: {str(e)[:100]}", "error")
    return redirect(url_for("index"))


@app.route("/run/<path:filename>", methods=["POST"])
@safe_route
def run_file(filename):
    path = os.path.join(UPLOAD_FOLDER, filename)
    if not os.path.exists(path):
        flash("File not found.", "error")
        return redirect(url_for("index"))

    ext = os.path.splitext(filename)[1].lower()
    if ext not in ['.py', '.js']:
        flash("Only .py and .js files can be run.", "error")
        return redirect(url_for("index"))

    if is_running(filename):
        flash(f"'{filename}' is already running.", "error")
        return redirect(url_for("index"))

    # Start background thread — returns immediately
    run_script_background(filename, path)
    flash(f"'{filename}' started in background. Click Logs to see output.", "success")
    return redirect(url_for("view_logs", filename=filename))


@app.route("/stop/<path:filename>", methods=["POST"])
@safe_route
def stop_file(filename):
    if not is_running(filename):
        flash(f"'{filename}' is not running.", "error")
        return redirect(url_for("index"))
    stop_script(filename)
    flash(f"'{filename}' stopped.", "success")
    return redirect(url_for("index"))


@app.route("/logs/<path:filename>")
@safe_route
def view_logs(filename):
    log_content = get_run_log(filename, tail_lines=300)
    running = is_running(filename)
    return render_template_string(
        VIEW_LOGS_PAGE, active="home",
        filename=filename, log_content=log_content, running=running
    )


@app.route("/logs/<path:filename>/clear", methods=["POST"])
@safe_route
def clear_run_log(filename):
    log_path = os.path.join(RUN_FOLDER, f"{filename}.log")
    try:
        if os.path.exists(log_path):
            os.remove(log_path)
        flash("Run log cleared.", "success")
    except Exception as e:
        flash(f"Error: {e}", "error")
    return redirect(url_for("view_logs", filename=filename))


@app.route("/logs")
@safe_route
def logs():
    return render_template_string(
        LOGS_PAGE, active="logs",
        logs=get_logs(200), errors=get_errors(100)
    )


@app.route("/logs/clear", methods=["POST"])
@safe_route
def clear_logs():
    for f in [LOG_FILE, ERROR_LOG]:
        if os.path.exists(f):
            try:
                os.remove(f)
            except Exception:
                pass
    log_activity("LOGS CLEARED")
    flash("All logs cleared.", "success")
    return redirect(url_for("logs"))


@app.route("/install", methods=["GET", "POST"])
@safe_route
def install_page():
    output = None
    success = True
    last_pkg = None

    if request.method == "POST":
        pkg = request.form.get("package", "").strip()
        if not pkg:
            flash("Package name is required.", "error")
        else:
            last_pkg = pkg
            pkgs = pkg.split()
            results = []
            all_ok = True
            for p in pkgs:
                if not all(c.isalnum() or c in "-_.[]=<>, " for c in p):
                    results.append(f"INVALID: {p}")
                    all_ok = False
                    continue
                success_p, out_p = auto_install_module(p)
                results.append(f"{'OK' if success_p else 'FAIL'}: {p}\n{out_p[:1000]}")
                if not success_p:
                    all_ok = False
            output = "\n\n".join(results)
            success = all_ok
            log_activity(f"PIP INSTALL {pkg} -> {'OK' if success else 'FAIL'}")
            flash(f"Installation {'completed' if success else 'had errors'}.", "success" if success else "error")

    return render_template_string(
        INSTALL_PAGE, active="install",
        output=output, success=success, last_pkg=last_pkg,
        pip_timeout=PIP_TIMEOUT
    )


@app.route("/github", methods=["GET", "POST"])
@safe_route
def github_page():
    output = None
    success = True

    if request.method == "POST":
        url = request.form.get("repo_url", "").strip()
        if not url:
            flash("Repository URL is required.", "error")
        elif not (url.startswith("https://") or url.startswith("git@")):
            flash("Invalid URL. Must start with https:// or git@", "error")
        else:
            try:
                r = subprocess.run(
                    ["git", "clone", "--depth", "1", url],
                    cwd=REPOS_FOLDER, capture_output=True, text=True,
                    timeout=GIT_TIMEOUT, encoding="utf-8", errors="ignore",
                    stdin=subprocess.DEVNULL
                )
                success = r.returncode == 0
                output = trim_output((r.stdout or "") + (r.stderr or ""))
            except subprocess.TimeoutExpired:
                success, output = False, f"TIMEOUT: Cloning exceeded {GIT_TIMEOUT}s"
            except Exception as e:
                success, output = False, f"ERROR: {str(e)}"

            log_activity(f"GIT CLONE {url} -> {'OK' if success else 'FAIL'}")
            if not success:
                log_error(f"GIT CLONE FAIL {url}: {output[:300]}")
                flash("Clone failed — see output below.", "error")
            else:
                flash("Repository cloned successfully.", "success")

    repos = []
    try:
        repos = sorted([d for d in os.listdir(REPOS_FOLDER)
                        if os.path.isdir(os.path.join(REPOS_FOLDER, d))])
    except Exception:
        pass

    return render_template_string(
        GITHUB_PAGE, active="github",
        output=output, success=success, repos=repos,
        git_timeout=GIT_TIMEOUT
    )


@app.route("/github/delete/<path:name>", methods=["POST"])
@safe_route
def delete_repo(name):
    path = os.path.join(REPOS_FOLDER, name)
    if os.path.isdir(path):
        try:
            shutil.rmtree(path, ignore_errors=True)
            log_activity(f"DELETED REPO: {name}")
            flash(f"Repository '{name}' deleted.", "success")
        except Exception as e:
            flash(f"Could not delete repo: {str(e)[:100]}", "error")
    else:
        flash("Repository not found.", "error")
    return redirect(url_for("github_page"))


@app.route("/api/status/<path:filename>")
@safe_route
def api_status(filename):
    return jsonify({
        "running": is_running(filename),
        "log": get_run_log(filename, tail_lines=50)
    })


# ================= ERROR HANDLERS =================
@app.errorhandler(404)
def not_found(e):
    return redirect(url_for("index"))


@app.errorhandler(413)
def too_large(e):
    flash(f"File too large. Maximum upload size is {MAX_UPLOAD_MB}MB.", "error")
    return redirect(url_for("index"))


@app.errorhandler(500)
def server_error(e):
    tb = traceback.format_exc()
    log_error(f"500 ERROR: {e}\n{tb}")
    flash("Server error occurred — recovered automatically.", "error")
    return redirect(url_for("index"))


@app.errorhandler(Exception)
def handle_exception(e):
    tb = traceback.format_exc()
    log_error(f"UNHANDLED: {e}\n{tb}")
    flash(f"Error: {str(e)[:120]}", "error")
    return redirect(url_for("index"))


if __name__ == "__main__":
    log_activity("PN PRO PANEL STARTED (AUTO-INSTALL + BOT HOSTING)")
    print("=" * 60)
    print("  PN PRO PANEL — BOT HOSTING EDITION")
    print(f"  psutil: {'AVAILABLE' if HAS_PSUTIL else 'NOT INSTALLED'}")
    print(f"  Max Upload: {MAX_UPLOAD_MB} MB")
    print("  URL: http://127.0.0.1:5000")
    print("=" * 60)
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False, threaded=True)