#!/usr/bin/env python3
"""Local AI Control: start/stop the local AI services and clean up leftover GPU/RAM use.

Services (systemd):
  llama-server.service      user unit   llama.cpp router, port 8080
  openclaw-gateway.service  user unit   OpenClaw web GUI + agents, port 18789
  ollama.service            system unit only shown if installed (start/stop asks for your password)

"Leftovers" are local-AI processes (llama-server, ollama, ...) that are NOT part of a running
service, e.g. a llama-server started by hand or left behind after a crash. Only those, plus
models loaded in llama-server, are ever offered for cleanup. Other programs that use the GPU
(Discord, the desktop, games) are listed for information and are never touched.

Run:      local-ai-control   (or: python3 ai_control.py)
Checks:   python3 ai_control.py --check            print what the app sees, no window
          python3 ai_control.py --screenshot X.png render the window to an image and exit
"""
import argparse
import atexit
from concurrent.futures import ThreadPoolExecutor
import ctypes
import html
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import psutil
from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QIcon
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView,
    QLabel, QMainWindow, QMessageBox, QProgressBar, QPushButton, QSizePolicy, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

APP_NAME = "Local AI Control"
APP_VERSION = "1.0.0"
REFRESH_ACTIVE_MS = 3000   # refresh rate while window is focused
REFRESH_BG_MS = 10000      # slower rate while visible but unfocused (paused when minimized/hidden)
MISSING_UNIT_TTL_S = 60.0  # re-check uninstalled units (e.g. ollama) infrequently
LLAMA_URL = os.environ.get("LOCAL_AI_CONTROL_LLAMA_URL", "http://127.0.0.1:8080").rstrip("/")

SERVICES = [
    {"unit": "llama-server.service", "name": "llama.cpp server", "scope": "user",
     "desc": "Runs your GGUF models · port 8080"},
    {"unit": "openclaw-gateway.service", "name": "OpenClaw gateway", "scope": "user",
     "desc": "OpenClaw web GUI and agents · port 18789"},
    {"unit": "ollama.service", "name": "Ollama", "scope": "system",
     "desc": "Ollama server · port 11434"},
]
SERVICE_UNITS = {s["unit"]: s for s in SERVICES}

# Only processes with these names count as local-AI runtimes (and can be cleaned up).
AI_NAMES = {"llama-server", "llama-cli", "llama-bench", "llama-mtmd-cli", "llama-run",
            "ollama", "ollama_llama_server", "koboldcpp", "lms", "vllm"}

COLORS = {"good": "#2e9d4f", "busy": "#d98b00", "bad": "#d0342c", "off": "#8a8a8a"}

# Bypass any system HTTP proxy variables for localhost llama.cpp requests.
_HTTP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# Cache of uninstalled units -> monotonic timestamp when last checked.
_MISSING_UNITS = {}
_MISSING_LOCK = threading.Lock()


# --------------------------------------------------------------------------- NVML (no subprocess churn)

class _NvmlMemory(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]


class _NvmlUtilization(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class _NvmlProcInfoV3(ctypes.Structure):
    _fields_ = [
        ("pid", ctypes.c_uint),
        ("usedGpuMemory", ctypes.c_ulonglong),
        ("gpuInstanceId", ctypes.c_uint),
        ("computeInstanceId", ctypes.c_uint),
    ]


class _NvmlProcInfoV2(ctypes.Structure):
    _fields_ = [("pid", ctypes.c_uint), ("usedGpuMemory", ctypes.c_ulonglong)]


_NVML_SUCCESS = 0
_NVML_ERROR_INSUFFICIENT_SIZE = 7
_NVML_TEMPERATURE_GPU = 0
_NVML_VALUE_NOT_AVAILABLE = 0xFFFFFFFFFFFFFFFF


class _NvmlClient:
    """Thin persistent ctypes wrapper around libnvidia-ml.so.1 (no CUDA/GL context, 0 VRAM)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._lib = None
        self._initialized = False
        self._unavailable = False
        self._handles = []
        self._names = []
        self._proc_fn = None
        self._proc_struct = None

    def _ensure_init(self):
        if self._initialized:
            return True
        if self._unavailable:
            return False
        try:
            lib = ctypes.CDLL("libnvidia-ml.so.1")
            if lib.nvmlInit_v2() != _NVML_SUCCESS:
                self._unavailable = True
                return False
            count = ctypes.c_uint(0)
            if lib.nvmlDeviceGetCount_v2(ctypes.byref(count)) != _NVML_SUCCESS:
                lib.nvmlShutdown()
                self._unavailable = True
                return False
            handles, names = [], []
            buf = ctypes.create_string_buffer(128)
            for idx in range(count.value):
                h = ctypes.c_void_p()
                if lib.nvmlDeviceGetHandleByIndex_v2(idx, ctypes.byref(h)) != _NVML_SUCCESS:
                    continue
                if lib.nvmlDeviceGetName(h, buf, ctypes.sizeof(buf)) == _NVML_SUCCESS:
                    name = buf.value.decode("utf-8", errors="replace").strip()
                else:
                    name = f"NVIDIA GPU {idx}"
                handles.append((idx, h))
                names.append(name)
            if hasattr(lib, "nvmlDeviceGetComputeRunningProcesses_v3"):
                proc_fn, proc_struct = lib.nvmlDeviceGetComputeRunningProcesses_v3, _NvmlProcInfoV3
            elif hasattr(lib, "nvmlDeviceGetComputeRunningProcesses_v2"):
                proc_fn, proc_struct = lib.nvmlDeviceGetComputeRunningProcesses_v2, _NvmlProcInfoV2
            else:
                proc_fn, proc_struct = None, None
            self._lib = lib
            self._handles = handles
            self._names = names
            self._proc_fn = proc_fn
            self._proc_struct = proc_struct
            self._initialized = True
            return True
        except OSError:
            self._unavailable = True
            return False

    def shutdown(self):
        with self._lock:
            if self._initialized and self._lib is not None:
                try:
                    self._lib.nvmlShutdown()
                except Exception:  # noqa: BLE001
                    pass
            self._initialized = False
            self._handles = []
            self._names = []

    def query(self):
        with self._lock:
            if not self._ensure_init():
                return None
            gpus = []
            per_pid = {}
            mem = _NvmlMemory()
            util = _NvmlUtilization()
            temp = ctypes.c_uint(0)
            for (idx, handle), name in zip(self._handles, self._names):
                rc_mem = self._lib.nvmlDeviceGetMemoryInfo(handle, ctypes.byref(mem))
                if rc_mem != _NVML_SUCCESS:
                    # Driver reset or GPU lost: tear down so next call can re-init or fall back.
                    self._reset_locked()
                    return None
                rc_util = self._lib.nvmlDeviceGetUtilizationRates(handle, ctypes.byref(util))
                rc_temp = self._lib.nvmlDeviceGetTemperature(handle, _NVML_TEMPERATURE_GPU, ctypes.byref(temp))
                gpus.append({
                    "index": idx,
                    "name": name,
                    "used": int(mem.used),
                    "total": int(mem.total),
                    "util": str(util.gpu) if rc_util == _NVML_SUCCESS else "?",
                    "temp": str(temp.value) if rc_temp == _NVML_SUCCESS else "?",
                })
                if self._proc_fn is not None:
                    cap = 64
                    for _ in range(3):
                        n = ctypes.c_uint(cap)
                        arr = (self._proc_struct * cap)()
                        rc_p = self._proc_fn(handle, ctypes.byref(n), arr)
                        if rc_p == _NVML_ERROR_INSUFFICIENT_SIZE:
                            cap = max(int(n.value) + 16, cap * 2)
                            continue
                        if rc_p == _NVML_SUCCESS:
                            for i in range(n.value):
                                used = int(arr[i].usedGpuMemory)
                                if used == _NVML_VALUE_NOT_AVAILABLE:
                                    used = 0
                                pid = int(arr[i].pid)
                                per_pid[pid] = per_pid.get(pid, 0) + used
                        break
            return gpus, per_pid

    def _reset_locked(self):
        if self._initialized and self._lib is not None:
            try:
                self._lib.nvmlShutdown()
            except Exception:  # noqa: BLE001
                pass
        self._initialized = False
        self._handles = []
        self._names = []


_NVML = _NvmlClient()
atexit.register(_NVML.shutdown)


# --------------------------------------------------------------------------- data collection

def run(cmd, timeout=10):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess(cmd, 1, "", str(e))


def systemctl(scope, *args, timeout=90):
    cmd = ["systemctl"] + (["--user"] if scope == "user" else []) + list(args)
    if scope == "system" and args and args[0] in ("start", "stop", "restart"):
        cmd = ["pkexec"] + cmd  # system units need admin rights; pkexec shows a password prompt
    return run(cmd, timeout)


def http_json(path, body=None, timeout=1.5):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(LLAMA_URL + path, data=data,
                                 headers={"Content-Type": "application/json"} if data else {})
    with _HTTP_OPENER.open(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw) if raw else {}


def cgroup_pids(cgroup):
    pids = set()
    if not cgroup:
        return pids
    for root, _dirs, files in os.walk("/sys/fs/cgroup" + cgroup):
        if "cgroup.procs" in files:
            try:
                with open(os.path.join(root, "cgroup.procs")) as f:
                    pids.update(int(x) for x in f.read().split())
            except OSError:
                pass
    return pids


def process_unit(pid):
    """The systemd unit a process runs under, e.g. 'llama-server.service', or None."""
    try:
        with open(f"/proc/{pid}/cgroup") as f:
            for line in f:
                if line.startswith("0::"):
                    for part in reversed(line.strip()[3:].split("/")):
                        if part.endswith(".service") and not part.startswith("user@"):
                            return part
    except OSError:
        pass
    return None


def pretty_unit(unit):
    """'app-com.anthropic.Claude@1c32….service' -> 'com.anthropic.Claude'."""
    if not unit:
        return "—"
    name = unit.rsplit(".", 1)[0].split("@", 1)[0]
    for prefix in ("app-", "plasma-"):
        if name.startswith(prefix):
            name = name[len(prefix):]
    return name.replace("\\x2d", "-")


def _parse_systemctl_show_blocks(stdout, units):
    """Parse batched `systemctl show u1 u2 ...` output into {unit: {prop: val}}."""
    blocks = [b for b in stdout.strip().split("\n\n") if b.strip()]
    parsed = {}
    for idx, block in enumerate(blocks):
        info = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        unit = info.get("Id") or (units[idx] if idx < len(units) else "")
        if unit:
            parsed[unit] = info
    return parsed


def collect_services(force=False):
    """Collect systemd service states, batching by scope and caching uninstalled units."""
    now = time.monotonic()
    by_scope = {}
    with _MISSING_LOCK:
        for svc in SERVICES:
            last_missing = _MISSING_UNITS.get(svc["unit"])
            if not force and last_missing is not None and (now - last_missing) < MISSING_UNIT_TTL_S:
                continue
            by_scope.setdefault(svc["scope"], []).append(svc)

    props = "Id,LoadState,ActiveState,SubState,MainPID,NRestarts,UnitFileState,ControlGroup"
    raw_info = {}
    for scope, svcs in by_scope.items():
        units = [s["unit"] for s in svcs]
        out = systemctl(scope, "show", *units, "-p", props, timeout=5).stdout
        raw_info.update(_parse_systemctl_show_blocks(out, units))

    services = []
    for svc in SERVICES:
        info = raw_info.get(svc["unit"])
        if info is None:
            continue
        exists = info.get("LoadState") == "loaded"
        with _MISSING_LOCK:
            if not exists and info.get("LoadState") == "not-found":
                _MISSING_UNITS[svc["unit"]] = now
            else:
                _MISSING_UNITS.pop(svc["unit"], None)
        if not exists:
            continue
        pids = cgroup_pids(info.get("ControlGroup"))
        rss = 0
        for pid in pids:
            try:
                rss += psutil.Process(pid).memory_info().rss
            except psutil.Error:
                pass
        active, sub = info.get("ActiveState", "unknown"), info.get("SubState", "")
        try:
            restarts = int(info.get("NRestarts") or 0)
        except ValueError:
            restarts = 0
        looping = sub == "auto-restart" or (active in ("activating", "failed") and restarts >= 3)
        last_log = ""
        if looping:
            j = run(["journalctl"] + (["--user"] if svc["scope"] == "user" else [])
                    + ["-u", svc["unit"], "-n", "8", "-o", "cat", "--no-pager"], timeout=5).stdout
            lines = [l for l in j.splitlines() if l.strip() and "Scheduled restart" not in l
                     and not l.startswith(("Started ", "Stopped "))]
            last_log = lines[-1] if lines else ""
        services.append({
            **svc, "exists": True, "active": active, "sub": sub, "restarts": restarts,
            "looping": looping, "enabled": info.get("UnitFileState", ""), "pids": sorted(pids),
            "rss": rss, "last_log": last_log,
        })
    return services


def _gpu_info_nvidia_smi():
    r = run(["nvidia-smi", "--query-gpu=index,name,memory.used,memory.total,utilization.gpu,temperature.gpu",
             "--format=csv,noheader,nounits"], timeout=5)
    if r.returncode != 0:
        return None, {}
    gpus = []
    for line in r.stdout.strip().splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) < 6:
            continue
        idx_s = parts[0]
        name = ", ".join(parts[1:-4])
        used_s, total_s, util_s, temp_s = parts[-4:]
        try:
            idx = int(idx_s)
            used = int(float(used_s) * 2**20)
            total = int(float(total_s) * 2**20)
        except ValueError:
            continue
        try:
            temp = f"{float(temp_s):.0f}"
        except ValueError:
            temp = "?"
        gpus.append({"index": idx, "name": name, "used": used, "total": total,
                     "util": util_s if util_s.isdigit() else "?", "temp": temp})
    per_pid = {}
    r = run(["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"], timeout=5)
    for line in r.stdout.strip().splitlines():
        try:
            pid_s, mib_s = [x.strip() for x in line.split(",", 1)]
            per_pid[int(pid_s)] = per_pid.get(int(pid_s), 0) + int(float(mib_s) * 2**20)
        except ValueError:
            pass
    return gpus, per_pid


def gpu_info():
    res = _NVML.query()
    if res is not None:
        return res
    return _gpu_info_nvidia_smi()


def is_ai_process(name, cmdline):
    exe = os.path.basename(cmdline[0]) if cmdline else ""
    return name in AI_NAMES or exe in AI_NAMES


def serving_model(cmdline):
    if "--alias" in cmdline:
        i = cmdline.index("--alias")
        if i + 1 < len(cmdline):
            return cmdline[i + 1]
    if "--models-preset" in cmdline:
        return "(router)"
    if "runner" in cmdline:
        return "(ollama runner)"
    return ""


def collect(force=False):
    services = collect_services(force=force)
    running_units = {s["unit"] for s in services if s["active"] in ("active", "reloading")}

    gpus, gpu_pids = gpu_info()
    vm, sw = psutil.virtual_memory(), psutil.swap_memory()
    me = os.getpid()

    procs = []
    has_llama_proc = False
    # Only read lightweight attributes for every PID; fetch memory/username/create_time only for matches.
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        info = p.info
        pid = info["pid"]
        if pid == me:
            continue
        name = info.get("name") or ""
        cmd = info.get("cmdline") or []
        ai = is_ai_process(name, cmd)
        if not ai and pid not in gpu_pids:
            continue
        if name == "llama-server" or (cmd and os.path.basename(cmd[0]) == "llama-server"):
            has_llama_proc = True
        try:
            with p.oneshot():
                mem = p.memory_info()
                user = p.username()
                create_time = p.create_time()
        except psutil.Error:
            continue
        unit = process_unit(pid)
        owner = SERVICE_UNITS.get(unit, {}).get("name") if unit else None
        if ai:
            leftover = unit not in running_units
            note = "Leftover: not part of a running service" if leftover else serving_model(cmd)
        else:
            leftover = False
            note = "Other program using the GPU (never touched)"
        procs.append({
            "pid": pid, "name": name or "?", "ai": ai, "owner": owner or pretty_unit(unit),
            "rss": mem.rss if mem else 0, "vram": gpu_pids.get(pid, 0), "leftover": leftover,
            "note": note, "user": user or "", "create_time": create_time, "unit": unit,
        })
    procs.sort(key=lambda x: (not x["leftover"], not x["ai"], -(x["vram"] + x["rss"])))

    models = None
    if "llama-server.service" in running_units or has_llama_proc:
        try:
            models = [{"id": m["id"], "status": (m.get("status") or {}).get("value", "?")}
                      for m in http_json("/models").get("data", [])]
        except (urllib.error.URLError, OSError, ValueError, KeyError):
            pass

    return {"time": time.time(), "services": services, "models": models, "gpus": gpus,
            "ram": {"total": vm.total, "used": vm.total - vm.available, "available": vm.available,
                    "swap_total": sw.total, "swap_used": sw.used},
            "procs": procs}


def cleanup_plan(snap, include_models=True):
    """What 'Clean up' would do, as (kind, target, description) tuples."""
    plan = []
    for p in snap["procs"]:
        if p["ai"] and p["leftover"]:
            target = {"pid": p["pid"], "create_time": p.get("create_time", 0.0), "name": p["name"]}
            plan.append(("kill", target, f"Stop leftover {p['name']} (PID {p['pid']}): "
                                         f"{fmt(p['rss'])} RAM, {fmt(p['vram'])} GPU"))
    for s in snap["services"]:
        if s["looping"]:
            plan.append(("stop", s["unit"], f"Stop {s['name']}: it keeps crashing and restarting "
                                             f"({s['restarts']} restarts)"))
    if include_models:
        for m in snap["models"] or []:
            if m["status"] in ("loaded", "loading"):
                plan.append(("unload", m["id"], f"Unload model {m['id']} from llama.cpp server "
                                                f"(frees its GPU memory and RAM; it reloads on next use)"))
    return plan


def _verify_pid_target(target):
    """Confirm PID is still the exact leftover AI process seen when the plan was created."""
    pid = target["pid"] if isinstance(target, dict) else int(target)
    try:
        p = psutil.Process(pid)
        if p.status() == psutil.STATUS_ZOMBIE:
            return False
        if isinstance(target, dict):
            expected_ct = target.get("create_time")
            if expected_ct and abs(p.create_time() - expected_ct) > 1.0:
                return False
            if not is_ai_process(p.name(), p.cmdline()):
                return False
        return True
    except psutil.Error:
        return False


def run_cleanup(plan, log=print):
    victims = []
    root_victims = []
    for kind, target, _desc in plan:
        if kind == "kill":
            pid = target["pid"] if isinstance(target, dict) else int(target)
            if not _verify_pid_target(target):
                log(f"PID {pid} already exited or changed; skipped")
                continue
            try:
                os.kill(pid, signal.SIGTERM)
                victims.append(target)
                log(f"Sent stop signal to PID {pid}")
            except ProcessLookupError:
                pass
            except PermissionError:  # belongs to another user (e.g. the ollama system user)
                root_victims.append(target)
        elif kind == "stop":
            svc = SERVICE_UNITS[target]
            r = systemctl(svc["scope"], "stop", target)
            log(f"{svc['name']}: " + ("stopped" if r.returncode == 0 else r.stderr.strip()[:200]))
        elif kind == "unload":
            try:
                http_json("/models/unload", {"model": target}, timeout=30)
                log(f"Unloaded {target}")
            except (urllib.error.URLError, OSError, ValueError) as e:
                log(f"Could not unload {target}: {e}")

    if root_victims:
        pids = [str(v["pid"]) for v in root_victims if _verify_pid_target(v)]
        if pids:
            r = run(["pkexec", "kill", "-TERM", *pids], timeout=60)
            log(f"PIDs {', '.join(pids)}: " + ("stopped with admin rights" if r.returncode == 0 else "could not stop"))
            if r.returncode != 0:
                root_victims = []

    deadline = time.time() + 6
    while (victims or root_victims) and time.time() < deadline:
        victims = [v for v in victims if _verify_pid_target(v)]
        root_victims = [v for v in root_victims if _verify_pid_target(v)]
        if victims or root_victims:
            time.sleep(0.3)

    for v in victims:  # still alive after 6 s: force it
        if not _verify_pid_target(v):
            continue
        pid = v["pid"]
        try:
            os.kill(pid, signal.SIGKILL)
            log(f"Force-stopped PID {pid}")
        except OSError:
            pass

    still_root = [str(v["pid"]) for v in root_victims if _verify_pid_target(v)]
    if still_root:
        r = run(["pkexec", "kill", "-KILL", *still_root], timeout=60)
        if r.returncode == 0:
            log(f"Force-stopped PIDs {', '.join(still_root)} with admin rights")


def run_service_batch(services, action):
    """Run start/stop sequentially in order so dependent services start/stop cleanly."""
    results = []
    for svc in services:
        r = systemctl(svc["scope"], action, svc["unit"])
        results.append((svc, r))
    return results


def fmt(n):
    if not n:
        return "0"
    gb = n / 2**30
    return f"{gb:.1f} GB" if gb >= 1 else f"{n / 2**20:.0f} MB"


# --------------------------------------------------------------------------- UI

def dot(color):
    lbl = QLabel("●")
    lbl.setStyleSheet(f"color: {color}; font-size: 16px;")
    return lbl


def small(text, color="palette(mid)"):
    lbl = QLabel(text)
    f = lbl.font()
    f.setPointSizeF(f.pointSizeF() * 0.9)
    lbl.setFont(f)
    lbl.setStyleSheet(f"color: {color};")
    return lbl


class Window(QMainWindow):
    _task_finished = Signal(int, bool, object)

    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(QIcon.fromTheme("preferences-system-performance", QIcon.fromTheme("cpu")))
        self.resize(940, 900)
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ai-ctl")
        self._next_task_id = 0
        self._task_callbacks = {}
        self._closing = False
        self._task_finished.connect(self._on_task_finished)
        self.snap = None
        self.refreshing = False
        self.busy = set()  # units / model ids / 'cleanup' with an action in progress

        self._service_order = None
        self._service_rows = {}
        self._model_order = None
        self._model_rows = {}
        self._model_loaded = {}
        self._procs_key = None

        self._color_good = QColor(COLORS["good"])
        self._color_busy = QColor(COLORS["busy"])
        self._color_off = QColor(COLORS["off"])
        self._font_bold = QFont(self.font())
        self._font_bold.setBold(True)
        self._icon_start = QIcon.fromTheme("media-playback-start")
        self._icon_stop = QIcon.fromTheme("media-playback-stop")
        self._icon_restart = QIcon.fromTheme("view-refresh")

        root = QWidget()
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)

        # services
        self.svc_box = QGroupBox("Services")
        self.svc_grid = QGridLayout(self.svc_box)
        self.svc_grid.setColumnStretch(1, 1)
        layout.addWidget(self.svc_box)
        row = QHBoxLayout()
        self.btn_start_all = QPushButton(self._icon_start, "Start all")
        self.btn_stop_all = QPushButton(self._icon_stop, "Stop all")
        self.btn_start_all.clicked.connect(lambda: self.service_action_all("start"))
        self.btn_stop_all.clicked.connect(lambda: self.service_action_all("stop"))
        row.addWidget(self.btn_start_all)
        row.addWidget(self.btn_stop_all)
        row.addStretch()
        layout.addLayout(row)

        # models
        self.models_box = QGroupBox("llama.cpp models")
        mv = QVBoxLayout(self.models_box)
        self.models_table = self.make_table(["Model", "Status", ""])
        self.models_table.setMaximumHeight(215)
        mh = self.models_table.horizontalHeader()
        mh.setStretchLastSection(False)
        mh.setSectionResizeMode(0, QHeaderView.Stretch)
        mh.setSectionResizeMode(2, QHeaderView.Fixed)
        self.models_table.setColumnWidth(2, 110)
        mv.addWidget(self.models_table)
        self.models_hint = small("Only one model is loaded at a time; loading another unloads the current one.")
        mv.addWidget(self.models_hint)
        layout.addWidget(self.models_box)

        # resources (separate GPU grid above RAM/Swap grid so any number of GPUs fits cleanly)
        res = QGroupBox("Resources")
        rv = QVBoxLayout(res)
        col0_w = self.fontMetrics().horizontalAdvance("GPU 00") + 8
        self.gpu_grid = QGridLayout()
        self.gpu_grid.setColumnMinimumWidth(0, col0_w)
        self.gpu_grid.setColumnStretch(1, 1)
        self.gpu_bars = []
        self.gpu_empty_lbl = QLabel("GPU")
        self.gpu_empty_val = QLabel("nvidia-smi / NVML not available")
        self.gpu_grid.addWidget(self.gpu_empty_lbl, 0, 0)
        self.gpu_grid.addWidget(self.gpu_empty_val, 0, 1)
        self.gpu_empty_lbl.setVisible(False)
        self.gpu_empty_val.setVisible(False)
        rv.addLayout(self.gpu_grid)

        ram_grid = QGridLayout()
        ram_grid.setColumnMinimumWidth(0, col0_w)
        ram_grid.setColumnStretch(1, 1)
        self.ram_bar, self.swap_bar = QProgressBar(), QProgressBar()
        for b in (self.ram_bar, self.swap_bar):
            b.setTextVisible(True)
            b.setRange(0, 1000)
        ram_grid.addWidget(QLabel("RAM"), 0, 0)
        ram_grid.addWidget(self.ram_bar, 0, 1)
        ram_grid.addWidget(QLabel("Swap"), 1, 0)
        ram_grid.addWidget(self.swap_bar, 1, 1)
        rv.addLayout(ram_grid)
        layout.addWidget(res)

        # processes
        pbox = QGroupBox("Processes using AI runtimes or the GPU")
        pv = QVBoxLayout(pbox)
        self.proc_table = self.make_table(["Process", "PID", "Belongs to", "RAM", "GPU memory", "Note"])
        pv.addWidget(self.proc_table)
        layout.addWidget(pbox, 1)

        # actions
        row = QHBoxLayout()
        self.cleanup_summary = QLabel("")
        self.cleanup_summary.setWordWrap(True)
        self.chk_auto = QCheckBox("Auto-refresh")
        self.chk_auto.setChecked(True)
        self.chk_auto.setToolTip(
            "Polls every 3s while focused, 10s in background, and pauses automatically when minimized. "
            "Uncheck for manual-only refresh (zero background polling)."
        )
        self.chk_auto.toggled.connect(self._update_timer)
        self.btn_cleanup = QPushButton(QIcon.fromTheme("edit-clear-all"), "Clean up…")
        self.btn_cleanup.clicked.connect(self.cleanup)
        self.btn_refresh = QPushButton(self._icon_restart, "Refresh")
        self.btn_refresh.clicked.connect(lambda: self.refresh(force=True))
        row.addWidget(self.cleanup_summary, 1)
        row.addWidget(self.chk_auto)
        row.addWidget(self.btn_refresh)
        row.addWidget(self.btn_cleanup)
        layout.addLayout(row)

        self.statusBar().showMessage("Loading…")
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self._update_timer()
        self.refresh(force=True)

    @staticmethod
    def make_table(headers):
        t = QTableWidget(0, len(headers))
        t.setHorizontalHeaderLabels(headers)
        t.verticalHeader().setVisible(False)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setSelectionMode(QAbstractItemView.NoSelection)
        t.setFocusPolicy(Qt.NoFocus)
        h = t.horizontalHeader()
        h.setSectionResizeMode(QHeaderView.ResizeToContents)
        h.setStretchLastSection(True)
        return t

    # ---- visibility-aware timer (zero CPU / GPU polling while minimized or paused)

    def _update_timer(self):
        if self._closing or not self.chk_auto.isChecked() or self.isMinimized() or not self.isVisible():
            self.timer.stop()
            return
        interval = REFRESH_ACTIVE_MS if self.isActiveWindow() else REFRESH_BG_MS
        if not self.timer.isActive() or self.timer.interval() != interval:
            self.timer.start(interval)

    def showEvent(self, event):
        super().showEvent(event)
        self._update_timer()

    def hideEvent(self, event):
        super().hideEvent(event)
        self.timer.stop()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.WindowStateChange, QEvent.ActivationChange):
            was_stopped = not self.timer.isActive()
            self._update_timer()
            if was_stopped and self.timer.isActive() and self.chk_auto.isChecked():
                self.refresh()

    def closeEvent(self, event):
        self._closing = True
        self.timer.stop()
        self._task_callbacks.clear()
        self._executor.shutdown(wait=False, cancel_futures=True)
        super().closeEvent(event)

    # ---- leak-free background task runner (zero QObject/QRunnable churn per refresh)

    def _run_bg(self, task_id, fn, args):
        try:
            result, ok = fn(*args), True
        except Exception as e:  # noqa: BLE001 - report anything to the UI instead of dying
            result, ok = f"{type(e).__name__}: {e}", False
        if not self._closing:
            try:
                self._task_finished.emit(task_id, ok, result)
            except RuntimeError:
                pass  # window closed while task was in flight

    def launch(self, fn, *args, on_done=None, on_fail=None):
        if self._closing:
            return
        self._next_task_id += 1
        task_id = self._next_task_id
        self._task_callbacks[task_id] = (on_done, on_fail)
        self._executor.submit(self._run_bg, task_id, fn, args)

    def _on_task_finished(self, task_id, ok, payload):
        on_done, on_fail = self._task_callbacks.pop(task_id, (None, None))
        if self._closing:
            return
        cb = on_done if ok else on_fail
        if cb is not None:
            cb(payload)

    # ---- refresh

    def refresh(self, force=False):
        if self.refreshing or self._closing:
            return
        self.refreshing = True
        self.launch(collect, force, on_done=self.on_snapshot, on_fail=self.on_refresh_failed)

    def on_refresh_failed(self, msg):
        self.refreshing = False
        self.statusBar().showMessage(f"Could not read system state: {msg}")

    def on_snapshot(self, snap):
        self.refreshing = False
        self.snap = snap
        self.render_services(snap)
        self.render_models(snap)
        self.render_resources(snap)
        self.render_procs(snap)
        self._update_summary_and_buttons(snap)
        if not self.busy:
            self.statusBar().showMessage("Updated " + time.strftime("%H:%M:%S", time.localtime(snap["time"])))

    def _update_summary_and_buttons(self, snap):
        plan = cleanup_plan(snap, include_models=False)
        loaded = [m for m in snap["models"] or [] if m["status"] in ("loaded", "loading")]
        parts = []
        if plan:
            parts.append(f"<b style='color:{COLORS['busy']}'>{len(plan)} leftover item(s) to clean up.</b>")
        else:
            parts.append("No leftovers found.")
        if loaded:
            used = sum(p["vram"] for p in snap["procs"] if p["ai"] and not p["leftover"]
                       and p.get("unit") == "llama-server.service")
            parts.append(f"{len(loaded)} model loaded ({fmt(used)} GPU memory); Clean up can unload it.")
        self.cleanup_summary.setText(" ".join(parts))
        self.btn_cleanup.setEnabled(bool(plan or loaded) and "cleanup" not in self.busy)

        svcs = snap["services"]
        any_svc_busy = any(s["unit"] in self.busy for s in svcs)
        can_start = any(not (s["active"] in ("active", "activating", "reloading") or s["looping"]) for s in svcs)
        can_stop = any(s["active"] in ("active", "activating", "reloading") or s["looping"] for s in svcs)
        self.btn_start_all.setEnabled(can_start and not any_svc_busy)
        self.btn_stop_all.setEnabled(can_stop and not any_svc_busy)

    def _rebuild_service_rows(self, services):
        while self.svc_grid.count():
            item = self.svc_grid.takeAt(0)
            w = item.widget() if item else None
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        self._service_rows.clear()
        self._service_order = [s["unit"] for s in services]
        if not services:
            empty = small("No supported systemd services found (llama-server, openclaw-gateway, ollama).")
            empty.setWordWrap(True)
            self.svc_grid.addWidget(empty, 0, 0, 1, 7)
            return
        for r, s in enumerate(services):
            unit = s["unit"]
            dot_lbl = dot(COLORS["off"])
            name_lbl = QLabel(f"<b>{html.escape(s['name'])}</b>")
            desc_lbl = small(s["desc"])
            desc_lbl.setWordWrap(True)
            box = QVBoxLayout()
            box.setContentsMargins(0, 0, 0, 0)
            box.setSpacing(0)
            box.addWidget(name_lbl)
            box.addWidget(desc_lbl)
            holder = QWidget()
            holder.setLayout(box)
            holder.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
            state_lbl = QLabel("")
            rss_lbl = QLabel("")

            btn_start = QPushButton(self._icon_start, "Start")
            btn_stop = QPushButton(self._icon_stop, "Stop")
            btn_restart = QPushButton(self._icon_restart, "Restart")
            btn_start.clicked.connect(lambda _=False, u=unit: self.service_action(SERVICE_UNITS[u], "start"))
            btn_stop.clicked.connect(lambda _=False, u=unit: self.service_action(SERVICE_UNITS[u], "stop"))
            btn_restart.clicked.connect(lambda _=False, u=unit: self.service_action(SERVICE_UNITS[u], "restart"))

            self.svc_grid.addWidget(dot_lbl, r, 0)
            self.svc_grid.addWidget(holder, r, 1)
            self.svc_grid.addWidget(state_lbl, r, 2)
            self.svc_grid.addWidget(rss_lbl, r, 3)
            self.svc_grid.addWidget(btn_start, r, 4)
            self.svc_grid.addWidget(btn_stop, r, 5)
            self.svc_grid.addWidget(btn_restart, r, 6)
            self._service_rows[unit] = {
                "dot": dot_lbl, "dot_color": None, "desc": desc_lbl, "desc_color": None,
                "state": state_lbl, "rss": rss_lbl,
                "start": btn_start, "stop": btn_stop, "restart": btn_restart,
            }

    def render_services(self, snap):
        services = snap["services"]
        order = [s["unit"] for s in services]
        if order != self._service_order:
            self._rebuild_service_rows(services)
        for s in services:
            row = self._service_rows[s["unit"]]
            busy = s["unit"] in self.busy
            if s["looping"]:
                color, state = COLORS["bad"], f"Crash loop ({s['restarts']} restarts)"
            elif s["active"] == "active":
                color, state = COLORS["good"], "Running"
            elif s["active"] in ("activating", "deactivating", "reloading") or busy:
                color, state = COLORS["busy"], "Working…" if busy else s["active"].capitalize()
            elif s["active"] == "failed":
                color, state = COLORS["bad"], "Failed"
            else:
                color, state = COLORS["off"], "Stopped"

            if row["dot_color"] != color:
                row["dot"].setStyleSheet(f"color: {color}; font-size: 16px;")
                row["dot_color"] = color

            if s["last_log"]:
                desc_text, desc_color = s["last_log"][:140], COLORS["bad"]
            else:
                desc_text = s["desc"] + (" · starts at login" if s["enabled"] == "enabled" else "")
                desc_color = "palette(mid)"
            if row["desc"].text() != desc_text:
                row["desc"].setText(desc_text)
            if row["desc_color"] != desc_color:
                row["desc"].setStyleSheet(f"color: {desc_color};")
                row["desc_color"] = desc_color

            if row["state"].text() != state:
                row["state"].setText(state)
            rss_text = fmt(s["rss"]) + " RAM" if s["rss"] else ""
            if row["rss"].text() != rss_text:
                row["rss"].setText(rss_text)

            running = s["active"] in ("active", "activating", "reloading") or s["looping"]
            row["start"].setEnabled((not running) and not busy)
            row["stop"].setEnabled(running and not busy)
            row["restart"].setEnabled((s["active"] == "active") and not busy)

    def _on_model_button(self, model_id):
        action = "unload" if self._model_loaded.get(model_id) else "load"
        self.model_action(model_id, action)

    def render_models(self, snap):
        models = snap["models"]
        self.models_box.setVisible(models is not None)
        if models is None:
            return
        order = [m["id"] for m in models]
        t = self.models_table
        if order != self._model_order:
            self._model_order = order
            self._model_rows.clear()
            t.setRowCount(len(models))
            for r, m in enumerate(models):
                mid = m["id"]
                t.setItem(r, 0, QTableWidgetItem(mid))
                st = QTableWidgetItem("")
                t.setItem(r, 1, st)
                b = QPushButton("")
                b.clicked.connect(lambda _=False, m_id=mid: self._on_model_button(m_id))
                t.setCellWidget(r, 2, b)
                self._model_rows[mid] = (st, b)

        for m in models:
            mid = m["id"]
            st, b = self._model_rows[mid]
            status = m["status"]
            st_text = status.capitalize()
            if st.text() != st_text:
                st.setText(st_text)
            st.setForeground(self._color_good if status == "loaded" else
                             self._color_busy if status == "loading" else self._color_off)
            loaded = status in ("loaded", "loading")
            self._model_loaded[mid] = loaded
            b_text = "Unload" if loaded else "Load"
            if b.text() != b_text:
                b.setText(b_text)
            b.setEnabled(mid not in self.busy)

    def render_resources(self, snap):
        gpus = snap["gpus"] or []
        self.gpu_empty_lbl.setVisible(not gpus)
        self.gpu_empty_val.setVisible(not gpus)

        while len(self.gpu_bars) < len(gpus):
            i = len(self.gpu_bars)
            lbl, bar = QLabel(), QProgressBar()
            bar.setRange(0, 1000)
            bar.setTextVisible(True)
            self.gpu_grid.addWidget(lbl, i + 1, 0)
            self.gpu_grid.addWidget(bar, i + 1, 1)
            self.gpu_bars.append((lbl, bar))

        for i, (lbl, bar) in enumerate(self.gpu_bars):
            visible = i < len(gpus)
            lbl.setVisible(visible)
            bar.setVisible(visible)
            if visible:
                g = gpus[i]
                lbl.setText(f"GPU {g['index']}")
                lbl.setToolTip(g["name"])
                pct = int(1000 * g["used"] / g["total"]) if g["total"] > 0 else 0
                bar.setValue(max(0, min(1000, pct)))
                bar.setFormat(f"{g['name']}: {fmt(g['used'])} of {fmt(g['total'])} used · "
                              f"busy {g['util']}% · {g['temp']}°C")

        ram = snap["ram"]
        ram_pct = int(1000 * ram["used"] / ram["total"]) if ram["total"] > 0 else 0
        self.ram_bar.setValue(max(0, min(1000, ram_pct)))
        self.ram_bar.setFormat(f"{fmt(ram['used'])} of {fmt(ram['total'])} in use · {fmt(ram['available'])} available")
        if ram["swap_total"] > 0:
            swap_pct = int(1000 * ram["swap_used"] / ram["swap_total"])
            self.swap_bar.setValue(max(0, min(1000, swap_pct)))
            self.swap_bar.setFormat(f"{fmt(ram['swap_used'])} of {fmt(ram['swap_total'])}")
        else:
            self.swap_bar.setValue(0)
            self.swap_bar.setFormat("No swap configured")

    def render_procs(self, snap):
        procs = snap["procs"]
        rows = [
            (p["name"], str(p["pid"]), p["owner"], fmt(p["rss"]),
             fmt(p["vram"]) if p["vram"] else "—", p["note"], p["leftover"], p["ai"])
            for p in procs
        ]
        if rows == self._procs_key:
            return
        self._procs_key = rows

        t = self.proc_table
        t.setUpdatesEnabled(False)
        try:
            t.setRowCount(len(rows))
            default_brush = self.palette().text()
            default_font = self.font()
            for r, row_data in enumerate(rows):
                cells = row_data[:6]
                leftover, ai = row_data[6], row_data[7]
                for c, text in enumerate(cells):
                    it = t.item(r, c)
                    if it is None:
                        it = QTableWidgetItem(text)
                        if c in (1, 3, 4):
                            it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                        t.setItem(r, c, it)
                    elif it.text() != text:
                        it.setText(text)
                    if leftover:
                        it.setForeground(self._color_busy)
                        it.setFont(self._font_bold)
                    elif not ai:
                        it.setForeground(self._color_off)
                        it.setFont(default_font)
                    else:
                        it.setForeground(default_brush)
                        it.setFont(default_font)
        finally:
            t.setUpdatesEnabled(True)

    # ---- actions

    def start_task(self, keys, fn, *args, done_msg=None):
        key_set = {keys} if isinstance(keys, str) else set(keys)
        self.busy.update(key_set)
        if self.snap:
            self.render_services(self.snap)
            self.render_models(self.snap)
            self._update_summary_and_buttons(self.snap)

        def on_done(result):
            self.busy.difference_update(key_set)
            msg = done_msg(result) if done_msg else "Done"
            self.statusBar().showMessage(msg, 8000)
            self.refresh(force=True)

        def on_fail(err):
            self.busy.difference_update(key_set)
            self.statusBar().showMessage(err, 8000)
            self.refresh(force=True)

        self.launch(fn, *args, on_done=on_done, on_fail=on_fail)

    def service_action(self, svc, action):
        if svc["unit"] in self.busy:
            return
        self.statusBar().showMessage(f"{action.capitalize()}ing {svc['name']}…")

        def describe(r):
            if r.returncode == 0:
                return f"{svc['name']}: {action} done"
            return f"{svc['name']}: {action} failed: {(r.stderr or r.stdout).strip()[:200]}"

        self.start_task(svc["unit"], systemctl, svc["scope"], action, svc["unit"], done_msg=describe)

    def service_action_all(self, action):
        if not self.snap:
            return
        order = self.snap["services"] if action == "start" else list(reversed(self.snap["services"]))
        targets = []
        for s in order:
            if s["unit"] in self.busy:
                continue
            running = s["active"] in ("active", "activating", "reloading") or s["looping"]
            if (action == "start" and not running) or (action == "stop" and running):
                targets.append(s)
        if not targets:
            return
        self.statusBar().showMessage(f"{action.capitalize()}ing {len(targets)} service(s)…")

        def describe(results):
            failed = [f"{s['name']}: {(r.stderr or r.stdout).strip()[:120]}" for s, r in results if r.returncode != 0]
            if not failed:
                return f"All services: {action} done"
            return f"Some services failed to {action}: " + "; ".join(failed)

        self.start_task([s["unit"] for s in targets], run_service_batch, targets, action, done_msg=describe)

    def model_action(self, model_id, action):
        if model_id in self.busy:
            return
        self.statusBar().showMessage(f"{'Loading' if action == 'load' else 'Unloading'} {model_id}…")
        self.start_task(model_id, http_json, f"/models/{action}", {"model": model_id}, 600 if action == "load" else 60,
                        done_msg=lambda _r: f"{model_id}: {action} requested")

    def cleanup(self):
        if not self.snap or "cleanup" in self.busy:
            return
        plan = cleanup_plan(self.snap, include_models=True)
        if not plan:
            QMessageBox.information(self, APP_NAME, "Nothing to clean up.")
            return
        text = "<p>Clean up will:</p><ul>" + "".join(f"<li>{html.escape(d)}</li>" for _k, _t, d in plan) + "</ul>"
        text += ("<p>Other programs that use the GPU (Discord, the desktop, games) are not touched. "
                 "Services stay running.</p>")
        box = QMessageBox(QMessageBox.Question, APP_NAME, text, QMessageBox.Yes | QMessageBox.Cancel, self)
        box.button(QMessageBox.Yes).setText("Clean up")
        box.setDefaultButton(QMessageBox.Cancel)
        if box.exec() != QMessageBox.Yes:
            return
        log = []
        self.start_task("cleanup", run_cleanup, plan, log.append,
                        done_msg=lambda _r: "Cleanup: " + ("; ".join(log) if log else "done"))


def _parse_args(argv):
    parser = argparse.ArgumentParser(
        prog="local-ai-control",
        description="Start/stop local AI systemd services and clean up leftover GPU/RAM usage.",
    )
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {APP_VERSION}")
    parser.add_argument("--check", action="store_true",
                        help="Print detected services, models, GPUs, RAM, and processes, then exit")
    parser.add_argument("--screenshot", metavar="FILE",
                        help="Render the main window to an image file and exit")
    parser.add_argument("--llama-url", metavar="URL",
                        help=f"Override llama.cpp server URL (default: {LLAMA_URL})")
    return parser.parse_known_args(argv)


def main(argv=None):
    global LLAMA_URL
    args, qt_args = _parse_args(sys.argv[1:] if argv is None else argv)
    if args.llama_url:
        LLAMA_URL = args.llama_url.rstrip("/")

    if args.check:
        snap = collect(force=True)
        for s in snap["services"]:
            print(f"service  {s['name']:18s} {s['active']:10s} {s['sub']:12s} looping={s['looping']} RAM {fmt(s['rss'])}")
        for m in snap["models"] or []:
            print(f"model    {m['id']:34s} {m['status']}")
        for g in snap["gpus"] or []:
            print(f"gpu      {g['name']}: {fmt(g['used'])}/{fmt(g['total'])} util {g['util']}%")
        r = snap["ram"]
        print(f"ram      {fmt(r['used'])}/{fmt(r['total'])} used, {fmt(r['available'])} available")
        for p in snap["procs"]:
            print(f"process  {p['name']:18s} pid {p['pid']:<7} {p['owner']:22s} RAM {fmt(p['rss']):>8} "
                  f"GPU {fmt(p['vram']):>8}  {'LEFTOVER ' if p['leftover'] else ''}{p['note']}")
        print("cleanup plan:", *[d for _k, _t, d in cleanup_plan(snap)] or ["(nothing)"], sep="\n  ")
        return 0

    screenshot_out = args.screenshot

    app = QApplication([sys.argv[0], *qt_args])
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    app.setDesktopFileName("local-ai-control")
    win = Window()
    if screenshot_out:
        win.show()
        QTimer.singleShot(4000, lambda: (win.grab().save(screenshot_out), app.quit()))
    else:
        win.show()
    code = app.exec()
    win.timer.stop()
    win._executor.shutdown(wait=False, cancel_futures=True)
    _NVML.shutdown()
    return code


if __name__ == "__main__":
    sys.exit(main())
