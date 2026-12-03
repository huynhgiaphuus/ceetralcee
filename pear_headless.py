"""Ultra-lightweight multi-tab headless Roblox launcher & Luau runner (Windows x64)."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import os
import queue
import subprocess
import tempfile
import threading
import time
import tkinter as tk
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent
BIN_EXE = BASE_DIR / "bin" / "rove.exe"
DEFAULT_SNAPSHOT = BASE_DIR / "core" / "tests" / "fixtures" / "world_snapshot.json"
DEFAULT_SCRIPT = BASE_DIR / "scripts" / "smoke_headless.luau"
PROFILES_FILE = BASE_DIR / "profiles.json"
WORK_DIR = BASE_DIR / "runtime_tabs"

CREATE_NO_WINDOW = 0x08000000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
PROCESS_SET_QUOTA = 0x0100


class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]


class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


def _ft_to_seconds(ft: FILETIME) -> float:
    val = (ft.dwHighDateTime << 32) | ft.dwLowDateTime
    return val / 10_000_000.0


def get_process_memory_mb(pid: int) -> Optional[Tuple[float, float]]:
    """Return (working_set_mb, private_mb) for a Windows PID, or None."""
    if os.name != "nt" or pid <= 0:
        return None
    kernel32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi
    handle = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
    if not handle:
        return None
    try:
        counters = PROCESS_MEMORY_COUNTERS_EX()
        counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS_EX)
        ok = psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb)
        if not ok:
            return None
        ws_mb = counters.WorkingSetSize / (1024.0 * 1024.0)
        priv_mb = counters.PrivateUsage / (1024.0 * 1024.0)
        return (ws_mb, priv_mb)
    finally:
        kernel32.CloseHandle(handle)


def get_process_cpu_seconds(pid: int) -> Optional[float]:
    """Return total kernel+user CPU seconds for a Windows PID."""
    if os.name != "nt" or pid <= 0:
        return None
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        c_t, e_t, k_t, u_t = FILETIME(), FILETIME(), FILETIME(), FILETIME()
        if not kernel32.GetProcessTimes(handle, ctypes.byref(c_t), ctypes.byref(e_t), ctypes.byref(k_t), ctypes.byref(u_t)):
            return None
        return _ft_to_seconds(k_t) + _ft_to_seconds(u_t)
    finally:
        kernel32.CloseHandle(handle)


def trim_working_set(pid: int) -> bool:
    """Ask Windows to trim idle working-set pages for a running headless tab."""
    if os.name != "nt" or pid <= 0:
        return False
    kernel32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi
    handle = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_SET_QUOTA, False, pid)
    if not handle:
        return False
    try:
        return bool(psapi.EmptyWorkingSet(handle))
    finally:
        kernel32.CloseHandle(handle)


@dataclass
class TabProfile:
    tab_id: str
    name: str
    mode: str = "local_console"  # "live_join" | "local_console" | "local_run"
    place_id: str = "1818"
    job_id: str = ""
    cookie_file: str = ""
    session_seconds: int = 3600
    lua_mem_mb: int = 48
    lightweight: bool = True
    physics: bool = False
    snapshot_path: str = str(DEFAULT_SNAPSHOT)
    script_path: str = str(DEFAULT_SCRIPT)
    editor_code: str = field(
        default_factory=lambda: 'print("[tab] hello from Luau", gcinfo(), game.PlaceId)\n'
    )


def tab_runtime_paths(tab_id: str) -> Tuple[Path, Path]:
    """Return (socket_endpoint_path, lease_root_dir) for local_console mode."""
    root = WORK_DIR / tab_id
    (root / "secrets").mkdir(parents=True, exist_ok=True)
    return root / "console.sock", root


def build_rove_command(profile: TabProfile, exe_path: Path = BIN_EXE) -> Tuple[List[str], Dict[str, str]]:
    """Build exact rove.exe CLI args and minimal environment variables."""
    env = os.environ.copy()
    if profile.lightweight:
        env["ROVE_LIGHTWEIGHT"] = "1"
    else:
        env.pop("ROVE_LIGHTWEIGHT", None)

    mem = str(max(8, min(1536, int(profile.lua_mem_mb))))
    cmd: List[str] = [str(exe_path)]

    if profile.mode == "live_join":
        cmd.extend(["join", "--place-id", str(profile.place_id.strip() or "1818")])
        if profile.job_id.strip():
            cmd.extend(["--job-id", profile.job_id.strip()])
        if profile.cookie_file.strip():
            cmd.extend(["--credential-file", profile.cookie_file.strip()])
        secs = max(1, min(3600, int(profile.session_seconds)))
        cmd.extend(["--session-seconds", str(secs)])
        cmd.append("--physics" if profile.physics else "--no-physics")
        if profile.lightweight:
            cmd.append("--lightweight")
        if profile.script_path.strip():
            cmd.extend(["--script", profile.script_path.strip(), "--lua-memory-mib", mem])
    elif profile.mode == "local_console":
        sock_path, lease_root = tab_runtime_paths(profile.tab_id)
        snap = profile.snapshot_path.strip() or str(DEFAULT_SNAPSHOT)
        cmd.extend([
            "console",
            "--snapshot", snap,
            "--socket", str(sock_path),
            "--lease-root", str(lease_root),
            "--lua-memory-mib", mem,
        ])
    else:  # local_run
        snap = profile.snapshot_path.strip() or str(DEFAULT_SNAPSHOT)
        scr = profile.script_path.strip() or str(DEFAULT_SCRIPT)
        cmd.extend([
            "run",
            "--snapshot", snap,
            "--script", scr,
            "--lua-memory-mib", mem,
            "--json",
        ])

    return cmd, env


def load_profiles(path: Path = PROFILES_FILE) -> List[TabProfile]:
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, list) and raw:
                out = []
                for item in raw:
                    if isinstance(item, dict) and "tab_id" in item:
                        defaults = asdict(TabProfile(tab_id=item["tab_id"], name=item.get("name", item["tab_id"])))
                        defaults.update({k: v for k, v in item.items() if k in defaults})
                        out.append(TabProfile(**defaults))
                if out:
                    return out
        except Exception:
            pass
    return [TabProfile(tab_id="tab_1", name="Tab 1")]


def save_profiles(profiles: List[TabProfile], path: Path = PROFILES_FILE) -> None:
    path.write_text(json.dumps([asdict(p) for p in profiles], indent=2), encoding="utf-8")


class TabRuntimeState:
    def __init__(self, profile: TabProfile) -> None:
        self.profile = profile
        self.proc: Optional[subprocess.Popen[str]] = None
        self.logs: List[str] = []
        self.log_queue: "queue.Queue[str]" = queue.Queue()
        self.last_cpu_time: Optional[float] = None
        self.last_wall_time: Optional[float] = None
        self.ram_ws_mb: float = 0.0
        self.ram_priv_mb: float = 0.0
        self.cpu_pct: float = 0.0

    def is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def append_log(self, line: str) -> None:
        self.log_queue.put(line)


class PearHeadlessApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Pear Headless · Multi-Tab Luau Runner (x64)")
        self.root.geometry("980x640")
        self.root.configure(bg="#0f1218")

        self.profiles = load_profiles()
        self.tabs: Dict[str, TabRuntimeState] = {p.tab_id: TabRuntimeState(p) for p in self.profiles}
        self.active_tab_id: str = self.profiles[0].tab_id
        self.auto_trim = tk.BooleanVar(value=True)

        self._build_ui()
        self._refresh_tab_list()
        self._load_active_tab_into_form()
        self._poll_loop()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self) -> None:
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("TFrame", background="#0f1218")
        style.configure("TLabel", background="#0f1218", foreground="#dbe3f0", font=("Segoe UI", 9))
        style.configure("Header.TLabel", background="#0f1218", foreground="#ffffff", font=("Segoe UI", 11, "bold"))

        main = tk.Frame(self.root, bg="#0f1218")
        main.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        # Left sidebar: Tab List
        left = tk.Frame(main, bg="#151922", width=230, bd=0, highlightthickness=1, highlightbackground="#252c3b")
        left.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 10))
        left.pack_propagate(False)

        tk.Label(left, text="HEADLESS TABS", bg="#151922", fg="#8fa0bd", font=("Segoe UI", 9, "bold")).pack(
            anchor="w", padx=10, pady=(10, 6)
        )

        self.tab_listbox = tk.Listbox(
            left, bg="#11141c", fg="#e6ecf5", selectbackground="#2b5ef5", selectforeground="#ffffff",
            borderwidth=0, highlightthickness=0, font=("Segoe UI", 9), activestyle="none"
        )
        self.tab_listbox.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))
        self.tab_listbox.bind("<<ListboxSelect>>", self._on_select_tab)

        btn_row = tk.Frame(left, bg="#151922")
        btn_row.pack(fill=tk.X, padx=8, pady=(0, 8))
        tk.Button(btn_row, text="+ Add Tab", command=self._add_tab, bg="#238636", fg="#ffffff", relief="flat", padx=8, pady=4).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 4))
        tk.Button(btn_row, text="Remove", command=self._remove_tab, bg="#30363d", fg="#ffffff", relief="flat", padx=8, pady=4).pack(side=tk.LEFT, fill=tk.X, expand=True)

        tk.Checkbutton(
            left, text="Auto-Trim RAM (EmptyWorkingSet)", variable=self.auto_trim,
            bg="#151922", fg="#a9b7d0", selectcolor="#11141c", activebackground="#151922", font=("Segoe UI", 8)
        ).pack(anchor="w", padx=8, pady=(0, 4))
        tk.Button(left, text="Trim All Tabs RAM Now", command=self._trim_all_tabs, bg="#1f6feb", fg="#ffffff", relief="flat", pady=4).pack(fill=tk.X, padx=8, pady=(0, 10))

        # Right panel: Config + Controls + Luau Editor + Logs
        right = tk.Frame(main, bg="#0f1218")
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        # Telemetry header
        hdr = tk.Frame(right, bg="#151922", highlightthickness=1, highlightbackground="#252c3b")
        hdr.pack(fill=tk.X, pady=(0, 8))
        self.lbl_status = tk.Label(hdr, text="Status: Stopped | RAM: 0.0 MB | CPU: 0.0%", bg="#151922", fg="#7ee787", font=("Consolas", 10, "bold"))
        self.lbl_status.pack(side=tk.LEFT, padx=10, pady=8)
        tk.Button(hdr, text="Stop", command=self._stop_active, bg="#da3633", fg="#ffffff", relief="flat", padx=12, pady=4).pack(side=tk.RIGHT, padx=(4, 10), pady=6)
        tk.Button(hdr, text="Start Tab", command=self._start_active, bg="#238636", fg="#ffffff", relief="flat", padx=12, pady=4).pack(side=tk.RIGHT, padx=4, pady=6)

        # Form grid
        form = tk.Frame(right, bg="#151922", highlightthickness=1, highlightbackground="#252c3b")
        form.pack(fill=tk.X, pady=(0, 8), ipadx=6, ipady=6)

        self.var_mode = tk.StringVar()
        self.var_place = tk.StringVar()
        self.var_job = tk.StringVar()
        self.var_cookie = tk.StringVar()
        self.var_mem = tk.StringVar()
        self.var_script = tk.StringVar()
        self.var_light = tk.BooleanVar()
        self.var_phys = tk.BooleanVar()

        r0 = tk.Frame(form, bg="#151922")
        r0.pack(fill=tk.X, padx=8, pady=4)
        tk.Label(r0, text="Mode:", bg="#151922", fg="#9fb0cc").pack(side=tk.LEFT)
        ttk.Combobox(r0, textvariable=self.var_mode, values=["local_console", "live_join", "local_run"], width=14, state="readonly").pack(side=tk.LEFT, padx=(4, 12))
        tk.Label(r0, text="PlaceId:", bg="#151922", fg="#9fb0cc").pack(side=tk.LEFT)
        tk.Entry(r0, textvariable=self.var_place, width=12, bg="#0d1017", fg="#ffffff", insertbackground="#ffffff", relief="flat").pack(side=tk.LEFT, padx=(4, 12))
        tk.Label(r0, text="Lua Cap (MiB):", bg="#151922", fg="#9fb0cc").pack(side=tk.LEFT)
        tk.Entry(r0, textvariable=self.var_mem, width=6, bg="#0d1017", fg="#ffffff", insertbackground="#ffffff", relief="flat").pack(side=tk.LEFT, padx=(4, 12))
        tk.Checkbutton(r0, text="Lightweight (Drop Assets)", variable=self.var_light, bg="#151922", fg="#dbe3f0", selectcolor="#0d1017", activebackground="#151922").pack(side=tk.LEFT, padx=4)
        tk.Checkbutton(r0, text="Physics", variable=self.var_phys, bg="#151922", fg="#dbe3f0", selectcolor="#0d1017", activebackground="#151922").pack(side=tk.LEFT, padx=4)

        r1 = tk.Frame(form, bg="#151922")
        r1.pack(fill=tk.X, padx=8, pady=4)
        tk.Label(r1, text="Cookie File:", bg="#151922", fg="#9fb0cc").pack(side=tk.LEFT)
        tk.Entry(r1, textvariable=self.var_cookie, width=28, bg="#0d1017", fg="#ffffff", insertbackground="#ffffff", relief="flat").pack(side=tk.LEFT, padx=4, fill=tk.X, expand=True)
        tk.Button(r1, text="Browse", command=self._browse_cookie, bg="#30363d", fg="#ffffff", relief="flat", padx=8).pack(side=tk.LEFT, padx=(4, 10))
        tk.Label(r1, text="Startup Script:", bg="#151922", fg="#9fb0cc").pack(side=tk.LEFT)
        tk.Entry(r1, textvariable=self.var_script, width=28, bg="#0d1017", fg="#ffffff", insertbackground="#ffffff", relief="flat").pack(side=tk.LEFT, padx=4, fill=tk.X, expand=True)
        tk.Button(r1, text="Browse", command=self._browse_script, bg="#30363d", fg="#ffffff", relief="flat", padx=8).pack(side=tk.LEFT, padx=(4, 4))
        tk.Button(r1, text="Save", command=self._save_form_to_active, bg="#1f6feb", fg="#ffffff", relief="flat", padx=10).pack(side=tk.LEFT, padx=(4, 0))

        # Luau Editor
        ed_frame = tk.Frame(right, bg="#151922", highlightthickness=1, highlightbackground="#252c3b")
        ed_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 8))
        ed_top = tk.Frame(ed_frame, bg="#151922")
        ed_top.pack(fill=tk.X, padx=8, pady=(6, 4))
        tk.Label(ed_top, text="LUAU SCRIPT RUNNER (ACTIVE TAB)", bg="#151922", fg="#8fa0bd", font=("Segoe UI", 9, "bold")).pack(side=tk.LEFT)
        tk.Button(ed_top, text="Run Luau on Active Tab", command=self._execute_editor_luau, bg="#8957e5", fg="#ffffff", relief="flat", padx=12, pady=3).pack(side=tk.RIGHT)

        self.txt_editor = tk.Text(ed_frame, height=8, bg="#0d1017", fg="#e6edf3", insertbackground="#ffffff", font=("Consolas", 10), relief="flat", undo=True)
        self.txt_editor.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))

        # Log Console
        log_frame = tk.Frame(right, bg="#151922", highlightthickness=1, highlightbackground="#252c3b")
        log_frame.pack(fill=tk.BOTH, expand=True)
        tk.Label(log_frame, text="TAB OUTPUT LOG", bg="#151922", fg="#8fa0bd", font=("Segoe UI", 9, "bold")).pack(anchor="w", padx=8, pady=(6, 4))
        self.txt_log = tk.Text(log_frame, height=10, bg="#0a0c10", fg="#a5d6ff", font=("Consolas", 9), relief="flat", state=tk.DISABLED)
        self.txt_log.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))

    def _refresh_tab_list(self) -> None:
        self.tab_listbox.delete(0, tk.END)
        for p in self.profiles:
            st = self.tabs[p.tab_id]
            mark = "●" if st.is_running() else "○"
            ram = f"{st.ram_ws_mb:.1f}MB" if st.is_running() else "idle"
            self.tab_listbox.insert(tk.END, f"{mark} {p.name} [{ram}]")
        for idx, p in enumerate(self.profiles):
            if p.tab_id == self.active_tab_id:
                self.tab_listbox.selection_set(idx)
                break

    def _get_active(self) -> TabRuntimeState:
        return self.tabs[self.active_tab_id]

    def _load_active_tab_into_form(self) -> None:
        st = self._get_active()
        p = st.profile
        self.var_mode.set(p.mode)
        self.var_place.set(p.place_id)
        self.var_job.set(p.job_id)
        self.var_cookie.set(p.cookie_file)
        self.var_mem.set(str(p.lua_mem_mb))
        self.var_script.set(p.script_path)
        self.var_light.set(p.lightweight)
        self.var_phys.set(p.physics)
        self.txt_editor.delete("1.0", tk.END)
        self.txt_editor.insert("1.0", p.editor_code)
        self._redraw_logs()

    def _save_form_to_active(self) -> None:
        p = self._get_active().profile
        p.mode = self.var_mode.get() or "local_console"
        p.place_id = self.var_place.get().strip() or "1818"
        p.cookie_file = self.var_cookie.get().strip()
        try:
            p.lua_mem_mb = max(8, min(1536, int(self.var_mem.get().strip())))
        except ValueError:
            p.lua_mem_mb = 48
        p.script_path = self.var_script.get().strip()
        p.lightweight = bool(self.var_light.get())
        p.physics = bool(self.var_phys.get())
        p.editor_code = self.txt_editor.get("1.0", tk.END)
        save_profiles(self.profiles)

    def _on_select_tab(self, _event: Any) -> None:
        sel = self.tab_listbox.curselection()
        if not sel:
            return
        self._save_form_to_active()
        self.active_tab_id = self.profiles[sel[0]].tab_id
        self._load_active_tab_into_form()

    def _add_tab(self) -> None:
        self._save_form_to_active()
        n = len(self.profiles) + 1
        tid = f"tab_{int(time.time() * 1000) % 100000}_{n}"
        prof = TabProfile(tab_id=tid, name=f"Tab {n}")
        self.profiles.append(prof)
        self.tabs[tid] = TabRuntimeState(prof)
        self.active_tab_id = tid
        save_profiles(self.profiles)
        self._refresh_tab_list()
        self._load_active_tab_into_form()

    def _remove_tab(self) -> None:
        if len(self.profiles) <= 1:
            return
        st = self._get_active()
        self._stop_tab(st)
        self.profiles = [p for p in self.profiles if p.tab_id != st.profile.tab_id]
        del self.tabs[st.profile.tab_id]
        self.active_tab_id = self.profiles[0].tab_id
        save_profiles(self.profiles)
        self._refresh_tab_list()
        self._load_active_tab_into_form()

    def _browse_cookie(self) -> None:
        path = filedialog.askopenfilename(title="Select Roblox Cookie File")
        if path:
            self.var_cookie.set(path)

    def _browse_script(self) -> None:
        path = filedialog.askopenfilename(title="Select Luau Script", filetypes=[("Luau/Lua", "*.luau *.lua"), ("All", "*.*")])
        if path:
            self.var_script.set(path)

    def _start_active(self) -> None:
        self._save_form_to_active()
        st = self._get_active()
        if not BIN_EXE.exists():
            messagebox.showerror("Missing Binary", f"Not found: {BIN_EXE}")
            return
        self._stop_tab(st)
        cmd, env = build_rove_command(st.profile)
        st.append_log(f"[launch] {' '.join(cmd)}")
        creation_flags = CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 0
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=creation_flags,
        )
        st.proc = proc
        st.last_cpu_time = None
        st.last_wall_time = None

        def reader() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                st.append_log(line.rstrip("\r\n"))
            rc = proc.wait()
            st.append_log(f"[exit] code={rc}")

        threading.Thread(target=reader, daemon=True).start()
        self._refresh_tab_list()

    def _stop_tab(self, st: TabRuntimeState) -> None:
        if st.is_running() and st.proc is not None:
            try:
                st.proc.terminate()
                st.proc.wait(timeout=2)
            except Exception:
                try:
                    st.proc.kill()
                except Exception:
                    pass
        st.proc = None

    def _stop_active(self) -> None:
        self._stop_tab(self._get_active())
        self._refresh_tab_list()

    def _execute_editor_luau(self) -> None:
        self._save_form_to_active()
        st = self._get_active()
        code = self.txt_editor.get("1.0", tk.END)
        if st.profile.mode == "local_console":
            if not st.is_running():
                self._start_active()
                time.sleep(0.35)
            sock_path, _ = tab_runtime_paths(st.profile.tab_id)
            with tempfile.NamedTemporaryFile("w", suffix=".luau", delete=False, encoding="utf-8") as tmp:
                tmp.write(code)
                tmp_path = tmp.name
            def push() -> None:
                try:
                    res = subprocess.run(
                        [str(BIN_EXE), "submit", "--socket", str(sock_path), "--script", tmp_path],
                        capture_output=True, text=True, timeout=15,
                        creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
                    )
                    out = (res.stdout or "") + (res.stderr or "")
                    st.append_log(f"[submit rc={res.returncode}] {out.strip()}")
                finally:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
            threading.Thread(target=push, daemon=True).start()
        else:
            run_script = WORK_DIR / st.profile.tab_id / "active_script.luau"
            run_script.parent.mkdir(parents=True, exist_ok=True)
            run_script.write_text(code, encoding="utf-8")
            st.profile.script_path = str(run_script)
            self.var_script.set(str(run_script))
            save_profiles(self.profiles)
            self._start_active()

    def _trim_all_tabs(self) -> None:
        for st in self.tabs.values():
            if st.is_running() and st.proc is not None:
                trim_working_set(st.proc.pid)

    def _redraw_logs(self) -> None:
        st = self._get_active()
        self.txt_log.configure(state=tk.NORMAL)
        self.txt_log.delete("1.0", tk.END)
        self.txt_log.insert("1.0", "\n".join(st.logs[-300:]) + ("\n" if st.logs else ""))
        self.txt_log.see(tk.END)
        self.txt_log.configure(state=tk.DISABLED)

    def _poll_loop(self) -> None:
        now = time.monotonic()
        active_changed = False
        for st in self.tabs.values():
            drained = False
            while not st.log_queue.empty():
                st.logs.append(st.log_queue.get_nowait())
                if len(st.logs) > 600:
                    st.logs = st.logs[-400:]
                drained = True
            if drained and st.profile.tab_id == self.active_tab_id:
                active_changed = True
            if st.is_running() and st.proc is not None:
                pid = st.proc.pid
                mem = get_process_memory_mb(pid)
                if mem:
                    st.ram_ws_mb, st.ram_priv_mb = mem
                cpu_t = get_process_cpu_seconds(pid)
                if cpu_t is not None and st.last_cpu_time is not None and st.last_wall_time is not None:
                    dt = max(0.05, now - st.last_wall_time)
                    st.cpu_pct = max(0.0, ((cpu_t - st.last_cpu_time) / dt) * 100.0)
                st.last_cpu_time = cpu_t
                st.last_wall_time = now
                if self.auto_trim.get() and st.ram_ws_mb > 35.0:
                    trim_working_set(pid)
            else:
                st.ram_ws_mb = 0.0
                st.ram_priv_mb = 0.0
                st.cpu_pct = 0.0

        if active_changed:
            self._redraw_logs()

        act = self._get_active()
        if act.is_running():
            self.lbl_status.configure(
                text=f"Status: Running (PID {act.proc.pid}) | WS: {act.ram_ws_mb:.1f} MB | Priv: {act.ram_priv_mb:.1f} MB | CPU: {act.cpu_pct:.1f}%",
                fg="#7ee787",
            )
        else:
            self.lbl_status.configure(text="Status: Stopped | WS: 0.0 MB | CPU: 0.0%", fg="#8b949e")
        self._refresh_tab_list()
        self.root.after(1500, self._poll_loop)

    def _on_close(self) -> None:
        self._save_form_to_active()
        for st in self.tabs.values():
            self._stop_tab(st)
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    PearHeadlessApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
