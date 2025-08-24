#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Supervisor GUI - Python/Tkinter
Features:
- Launch and monitor binaries or bash scripts
- Show name, status, PID, start time, uptime, CPU%, memory
- Add/edit/remove processes
- Start/Stop/Restart per process
- Stop All / Restart All buttons
- Auto-restart on crash (optional)
- Auto-restart on file change (optional, via hash diff of watched files)
- JSON configuration for processes
- View live logs for a selected process
- Save/Load configuration
- Minimal external deps: relies on standard library; CPU/Mem via 'ps' command on Unix-like systems

Tested on Linux. Requires that 'ps' command is available.
"""

import os
import sys
import json
import time
import signal
import shlex
import queue
import hashlib
import threading
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

APP_TITLE = "Supervisor GUI"
DEFAULT_CONFIG_FILE = "supervisor_config.json"
DEFAULT_LOG_DIR = "logs"
UI_UPDATE_MS = 1000  # 1 second
USAGE_UPDATE_MS = 2000  # 2 seconds
STOP_TIMEOUT_SEC = 8

def human_bytes(kbytes: float) -> str:
    mb = kbytes / 1024.0
    if mb < 1024:
        return f"{mb:.1f} MB"
    gb = mb / 1024.0
    return f"{gb:.2f} GB"

def format_timedelta(delta: timedelta) -> str:
    total = int(delta.total_seconds())
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    return f"{h:02d}:{m:02d}:{s:02d}"

def now_local_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def compute_file_sha256(path: Path) -> Optional[str]:
    try:
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return None

def ps_usage(pid: int) -> Tuple[float, float]:
    """
    Returns (cpu_percent, rss_kb) for a PID using 'ps'.
    If it fails, returns (0.0, 0.0).
    """
    try:
        # -o %cpu,rss prints CPU% and RSS (KB). '=' removes headers.
        out = subprocess.check_output(
            ["ps", "-p", str(pid), "-o", "%cpu=", "-o", "rss="],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        if not out:
            return (0.0, 0.0)
        parts = out.split()
        if len(parts) >= 2:
            cpu = float(parts[0])
            rss = float(parts[1])
            return (cpu, rss)
        return (0.0, 0.0)
    except Exception:
        return (0.0, 0.0)

class ManagedProcess:
    def __init__(self, cfg: Dict[str, Any], log_dir: Path):
        self.cfg = cfg
        self.name = cfg.get("name", "Unnamed")
        self.cmd = cfg.get("cmd", "")
        self.args = cfg.get("args", [])
        self.cwd = cfg.get("cwd") or None
        self.env = cfg.get("env") or {}
        self.autostart = bool(cfg.get("autostart", False))
        self.autorestart_on_crash = bool(cfg.get("autorestart_on_crash", False))
        self.restart_on_change = bool(cfg.get("restart_on_change", False))
        self.watch_files = [Path(p) for p in cfg.get("watch_files", [])]
        self.shell = bool(cfg.get("shell", False))
        self.stop_timeout = int(cfg.get("stop_timeout", STOP_TIMEOUT_SEC))

        # If no watch_files provided and cmd points to a file, watch it.
        try:
            maybe_file = Path(shlex.split(self.cmd)[0] if not self.shell else self.cmd)
            if not self.watch_files and isinstance(maybe_file, (str, Path)):
                p = Path(str(maybe_file))
                if p.exists() and p.is_file():
                    self.watch_files = [p]
        except Exception:
            pass

        self.log_dir = log_dir
        self.proc: Optional[subprocess.Popen] = None
        self.pid: Optional[int] = None
        self.start_time: Optional[datetime] = None
        self.status = "stopped"  # "running" | "stopped" | "exited" | "starting" | "stopping" | "error"
        self.returncode: Optional[int] = None

        self._stdout_thr: Optional[threading.Thread] = None
        self._stderr_thr: Optional[threading.Thread] = None
        self._io_queue: "queue.Queue[Tuple[str,str]]" = queue.Queue()  # (stream, line)
        self._stop_log_threads = threading.Event()
        self.current_cpu = 0.0
        self.current_rss_kb = 0.0
        self._last_usage_check = 0.0

        self._baseline_hashes: Dict[Path, Optional[str]] = {}
        self._last_change_detected: Optional[datetime] = None
        self._hash_lock = threading.Lock()
        self._init_hashes()

    def _init_hashes(self):
        for p in self.watch_files:
            self._baseline_hashes[p] = compute_file_sha256(p)

    def check_file_changes_and_maybe_restart(self) -> Optional[str]:
        if not self.restart_on_change or not self.watch_files:
            return None
        with self._hash_lock:
            for p in self.watch_files:
                new_hash = compute_file_sha256(p)
                old_hash = self._baseline_hashes.get(p)
                if new_hash is not None and old_hash is not None and new_hash != old_hash:
                    self._baseline_hashes[p] = new_hash
                    self._last_change_detected = datetime.now()
                    # Restart if running
                    if self.is_running():
                        self.restart(reason=f"File changed: {p}")
                    return str(p)
        return None

    def is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self):
        if self.is_running():
            return
        self.status = "starting"
        env = os.environ.copy()
        env.update({str(k): str(v) for k, v in self.env.items()})

        log_dir = self.log_dir / self._safe_name(self.name)
        log_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.log_file = log_dir / f"{self._safe_name(self.name)}_{timestamp}.log"

        stdout_pipe = subprocess.PIPE
        stderr_pipe = subprocess.PIPE

        try:
            full_cmd = self._build_command()
            self.proc = subprocess.Popen(
                full_cmd,
                cwd=self.cwd or None,
                env=env,
                stdout=stdout_pipe,
                stderr=stderr_pipe,
                text=True,
                bufsize=1,
                universal_newlines=True,
                shell=self.shell,
                preexec_fn=os.setsid if os.name != "nt" else None,
            )
            self.pid = self.proc.pid
            self.start_time = datetime.now()
            self.status = "running"
            self.returncode = None
            self._stop_log_threads.clear()
            self._stdout_thr = threading.Thread(target=self._read_stream, args=("STDOUT", self.proc.stdout), daemon=True)
            self._stderr_thr = threading.Thread(target=self._read_stream, args=("STDERR", self.proc.stderr), daemon=True)
            self._stdout_thr.start()
            self._stderr_thr.start()
            self._log_line("INFO", f"Started with PID {self.pid} at {now_local_str()} - CMD: {full_cmd}")
        except Exception as e:
            self.status = "error"
            self._log_line("ERROR", f"Failed to start: {e}")

    def _build_command(self) -> List[str] or str:
        if self.shell:
            # Run as a shell command string for complex pipelines
            arg_str = ""
            if isinstance(self.args, list) and self.args:
                arg_str = " " + " ".join(shlex.quote(str(a)) for a in self.args)
            return f"{self.cmd}{arg_str}"
        # Exec form
        if isinstance(self.args, list):
            return [self.cmd] + [str(a) for a in self.args]
        elif isinstance(self.args, str) and self.args.strip():
            return [self.cmd] + shlex.split(self.args)
        else:
            return [self.cmd]

    def _safe_name(self, name: str) -> str:
        return "".join(c if c.isalnum() or c in "-_." else "_" for c in name)[:64]

    def _read_stream(self, stream_name: str, stream):
        if stream is None:
            return
        with self.log_file.open("a", encoding="utf-8", errors="replace") as f:
            try:
                for line in stream:
                    if self._stop_log_threads.is_set():
                        break
                    f.write(f"[{stream_name}] {line}")
                    f.flush()
                    try:
                        self._io_queue.put_nowait((stream_name, line.rstrip("\n")))
                    except queue.Full:
                        pass
            except Exception as e:
                try:
                    f.write(f"[ERROR] Log thread exception: {e}\n")
                    f.flush()
                except Exception:
                    pass

    def _log_line(self, stream_name: str, msg: str):
        with self.log_file.open("a", encoding="utf-8", errors="replace") as f:
            f.write(f"[{stream_name}] {msg}\n")
            f.flush()

    def stop(self, force: bool = False):
        if not self.proc:
            self.status = "stopped"
            return
        if self.proc.poll() is not None:
            self.status = "exited"
            self.returncode = self.proc.returncode
            return

        self.status = "stopping"
        try:
            if os.name != "nt":
                # Send SIGTERM to the process group for a polite shutdown
                try:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
                except Exception:
                    self.proc.terminate()
            else:
                self.proc.terminate()
        except Exception:
            pass

        try:
            self.proc.wait(timeout=self.stop_timeout if not force else 2)
        except subprocess.TimeoutExpired:
            try:
                if os.name != "nt":
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
                else:
                    self.proc.kill()
            except Exception:
                pass
            self.proc.wait(timeout=2)

        self._stop_log_threads.set()
        self.status = "stopped"
        self.returncode = self.proc.returncode
        self._log_line("INFO", f"Stopped at {now_local_str()} (rc={self.returncode})")

    def restart(self, reason: Optional[str] = None):
        was_running = self.is_running()
        if was_running:
            self.stop()
        self.start()
        if reason:
            self._log_line("INFO", f"Restarted due to: {reason}")

    def poll_status(self):
        if not self.proc:
            return
        rc = self.proc.poll()
        if rc is None:
            self.status = "running"
        else:
            prev = self.status
            self.status = "exited"
            self.returncode = rc
            if prev == "running" and self.autorestart_on_crash:
                self._log_line("WARN", f"Process exited (rc={rc}). Auto-restarting...")
                self.start()

    def update_usage_if_due(self):
        now = time.time()
        if now - self._last_usage_check < USAGE_UPDATE_MS / 1000.0:
            return
        self._last_usage_check = now
        if self.is_running():
            cpu, rss = ps_usage(self.pid)
            self.current_cpu = cpu
            self.current_rss_kb = rss
        else:
            self.current_cpu = 0.0
            self.current_rss_kb = 0.0

    def current_uptime(self) -> str:
        if not self.start_time or not self.is_running():
            return "00:00:00"
        return format_timedelta(datetime.now() - self.start_time)

class SupervisorApp(tk.Tk):
    def __init__(self, config_path: Path):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1100x600")
        self.minsize(900, 520)

        self.config_path = config_path
        self.log_dir = Path(self._cfg_get("log_dir", DEFAULT_LOG_DIR))
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.processes: List[ManagedProcess] = []
        self._load_processes_from_config()
        self._build_ui()

        # Autostart
        for mp in self.processes:
            if mp.autostart:
                mp.start()

        # Periodic updates
        self.after(UI_UPDATE_MS, self._periodic_update)

        # On close
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    # --------------- Config ---------------
    def _cfg_get(self, key: str, default=None):
        cfg = self._read_config_raw()
        return cfg.get(key, default)

    def _read_config_raw(self) -> Dict[str, Any]:
        if self.config_path.exists():
            try:
                with self.config_path.open("r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                messagebox.showwarning("Config", f"Failed to parse {self.config_path}. Using defaults.")
        return {"processes": [], "log_dir": DEFAULT_LOG_DIR}

    def _write_config_raw(self, cfg: Dict[str, Any]):
        try:
            with self.config_path.open("w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2, ensure_ascii=False)
        except Exception as e:
            messagebox.showerror("Config", f"Failed to save config: {e}")

    def _load_processes_from_config(self):
        cfg = self._read_config_raw()
        self.log_dir = Path(cfg.get("log_dir", DEFAULT_LOG_DIR))
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.processes = [ManagedProcess(pcfg, self.log_dir) for pcfg in cfg.get("processes", [])]

    def _save_processes_to_config(self):
        cfg = self._read_config_raw()
        cfg["log_dir"] = str(self.log_dir)
        cfg["processes"] = [mp.cfg for mp in self.processes]
        self._write_config_raw(cfg)

    # --------------- UI ---------------
    def _build_ui(self):
        # Toolbar
        tb = ttk.Frame(self)
        tb.pack(side=tk.TOP, fill=tk.X, padx=6, pady=6)

        self.btn_add = ttk.Button(tb, text="Ajouter", command=self.on_add)
        self.btn_edit = ttk.Button(tb, text="Éditer", command=self.on_edit)
        self.btn_remove = ttk.Button(tb, text="Supprimer", command=self.on_remove)
        self.btn_start = ttk.Button(tb, text="Démarrer", command=self.on_start)
        self.btn_stop = ttk.Button(tb, text="Stopper", command=self.on_stop)
        self.btn_restart = ttk.Button(tb, text="Relancer", command=self.on_restart)

        self.btn_stop_all = ttk.Button(tb, text="Stop All", command=self.on_stop_all)
        self.btn_restart_all = ttk.Button(tb, text="Restart All", command=self.on_restart_all)
        self.btn_logs = ttk.Button(tb, text="Voir logs", command=self.on_view_logs)
        self.btn_open_cfg = ttk.Button(tb, text="Ouvrir config", command=self.on_open_config)
        self.btn_save_cfg = ttk.Button(tb, text="Sauver config", command=self.on_save_config)

        for b in (self.btn_add, self.btn_edit, self.btn_remove, self.btn_start, self.btn_stop,
                  self.btn_restart, self.btn_stop_all, self.btn_restart_all, self.btn_logs,
                  self.btn_open_cfg, self.btn_save_cfg):
            b.pack(side=tk.LEFT, padx=3)

        # Tree
        columns = ("Name", "Status", "PID", "Start", "Uptime", "CPU%", "Mem", "Watched", "AutoCrash", "OnChange")
        self.tree = ttk.Treeview(self, columns=columns, show="headings", selectmode="extended")
        for col, w in zip(columns,
                          (180, 100, 70, 160, 90, 70, 80, 200, 90, 90)):
            self.tree.heading(col, text=col)
            self.tree.column(col, width=w, anchor=tk.W)
        self.tree.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=6, pady=(0,6))

        # Status bar
        self.status_var = tk.StringVar(value="Prêt.")
        sb = ttk.Label(self, textvariable=self.status_var, anchor=tk.W)
        sb.pack(side=tk.BOTTOM, fill=tk.X)

        self._refresh_tree(full=True)

    def _refresh_tree(self, full: bool = False):
        if full:
            for i in self.tree.get_children():
                self.tree.delete(i)
            for idx, mp in enumerate(self.processes):
                self.tree.insert("", tk.END, iid=str(idx), values=self._row_values(mp))
        else:
            for idx, mp in enumerate(self.processes):
                if str(idx) in self.tree.get_children():
                    self.tree.item(str(idx), values=self._row_values(mp))

    def _row_values(self, mp: ManagedProcess) -> Tuple[str, ...]:
        pid = mp.pid if mp.pid else ""
        start = mp.start_time.strftime("%Y-%m-%d %H:%M:%S") if mp.start_time else ""
        mem_str = human_bytes(mp.current_rss_kb) if mp.current_rss_kb > 0 else ""
        watched = ", ".join(str(p) for p in mp.watch_files) if mp.watch_files else ""
        return (
            mp.name,
            f"{mp.status}" + (f" (rc={mp.returncode})" if mp.status == "exited" and mp.returncode is not None else ""),
            str(pid),
            start,
            mp.current_uptime(),
            f"{mp.current_cpu:.1f}" if mp.current_cpu > 0 else "",
            mem_str,
            watched,
            "yes" if mp.autorestart_on_crash else "no",
            "yes" if mp.restart_on_change else "no",
        )

    def _periodic_update(self):
        # Update processes
        for mp in self.processes:
            mp.poll_status()
            mp.update_usage_if_due()
            changed = mp.check_file_changes_and_maybe_restart()
            if changed:
                self.status_var.set(f"Changement détecté: {changed} -> redémarrage de '{mp.name}'.")
        self._refresh_tree(full=False)

        running = sum(1 for mp in self.processes if mp.is_running())
        self.status_var.set(f"{running}/{len(self.processes)} en cours - {now_local_str()}")
        self.after(UI_UPDATE_MS, self._periodic_update)

    # --------------- UI actions ---------------
    def _selected_indices(self) -> List[int]:
        sel = self.tree.selection()
        out: List[int] = []
        for iid in sel:
            try:
                out.append(int(iid))
            except Exception:
                pass
        return sorted(out)

    def on_add(self):
        dlg = ProcessDialog(self, title="Ajouter un process")
        self.wait_window(dlg)
        if dlg.result:
            cfg = dlg.result
            mp = ManagedProcess(cfg, self.log_dir)
            self.processes.append(mp)
            self._save_processes_to_config()
            self._refresh_tree(full=True)
            if mp.autostart:
                mp.start()

    def on_edit(self):
        idxs = self._selected_indices()
        if len(idxs) != 1:
            messagebox.showinfo("Éditer", "Sélectionnez un seul process à éditer.")
            return
        mp = self.processes[idxs[0]]
        dlg = ProcessDialog(self, title="Éditer le process", initial=mp.cfg)
        self.wait_window(dlg)
        if dlg.result:
            # If process is running, keep running but update settings that won't break it (watch_files, flags)
            new_cfg = dlg.result
            mp.cfg = new_cfg
            mp.name = new_cfg.get("name", mp.name)
            mp.cmd = new_cfg.get("cmd", mp.cmd)
            mp.args = new_cfg.get("args", mp.args)
            mp.cwd = new_cfg.get("cwd", mp.cwd)
            mp.env = new_cfg.get("env", mp.env)
            mp.autostart = bool(new_cfg.get("autostart", mp.autostart))
            mp.autorestart_on_crash = bool(new_cfg.get("autorestart_on_crash", mp.autorestart_on_crash))
            mp.restart_on_change = bool(new_cfg.get("restart_on_change", mp.restart_on_change))
            mp.shell = bool(new_cfg.get("shell", mp.shell))
            mp.stop_timeout = int(new_cfg.get("stop_timeout", mp.stop_timeout))
            mp.watch_files = [Path(p) for p in new_cfg.get("watch_files", [])]
            mp._init_hashes()
            self._save_processes_to_config()
            self._refresh_tree(full=True)

    def on_remove(self):
        idxs = self._selected_indices()
        if not idxs:
            return
        idxs = list(reversed(idxs))  # remove from end
        for idx in idxs:
            mp = self.processes[idx]
            if mp.is_running():
                messagebox.showwarning("Supprimer", f"Process '{mp.name}' en cours. Stoppez-le d'abord.")
                return
        for idx in idxs:
            self.processes.pop(idx)
        self._save_processes_to_config()
        self._refresh_tree(full=True)

    def on_start(self):
        idxs = self._selected_indices()
        for idx in idxs:
            self.processes[idx].start()
        self._refresh_tree(full=False)

    def on_stop(self):
        idxs = self._selected_indices()
        for idx in idxs:
            self.processes[idx].stop()
        self._refresh_tree(full=False)

    def on_restart(self):
        idxs = self._selected_indices()
        for idx in idxs:
            self.processes[idx].restart(reason="Manual restart")
        self._refresh_tree(full=False)

    def on_stop_all(self):
        for mp in self.processes:
            if mp.is_running():
                mp.stop()
        self._refresh_tree(full=False)

    def on_restart_all(self):
        for mp in self.processes:
            if mp.is_running():
                mp.restart(reason="Restart all")
            else:
                mp.start()
        self._refresh_tree(full=False)

    def on_view_logs(self):
        idxs = self._selected_indices()
        if len(idxs) != 1:
            messagebox.showinfo("Logs", "Sélectionnez un seul process.")
            return
        mp = self.processes[idxs[0]]
        # open latest log file in a basic viewer
        try:
            log_dir = (self.log_dir / ManagedProcess._safe_name(mp, mp.name))  # type: ignore
        except TypeError:
            # static call trickery, fallback
            log_dir = self.log_dir / "".join(c if c.isalnum() or c in "-_." else "_" for c in mp.name)[:64]
        if not log_dir.exists():
            messagebox.showinfo("Logs", "Pas de logs disponibles.")
            return
        # pick latest file
        latest = None
        for p in log_dir.glob("*.log"):
            if latest is None or p.stat().st_mtime > latest.stat().st_mtime:
                latest = p
        if not latest:
            messagebox.showinfo("Logs", "Pas de logs disponibles.")
            return
        LogViewer(self, log_path=latest)

    def on_open_config(self):
        path = filedialog.askopenfilename(
            title="Ouvrir configuration",
            filetypes=[("JSON", "*.json"), ("Tous", "*.*")],
            initialfile=self.config_path.name
        )
        if not path:
            return
        self.config_path = Path(path)
        self._load_processes_from_config()
        self._refresh_tree(full=True)

    def on_save_config(self):
        path = filedialog.asksaveasfilename(
            title="Sauver configuration",
            defaultextension=".json",
            filetypes=[("JSON", "*.json"), ("Tous", "*.*")],
            initialfile=self.config_path.name
        )
        if not path:
            return
        self.config_path = Path(path)
        self._save_processes_to_config()

    def on_close(self):
        if messagebox.askyesno("Quitter", "Stopper tous les process avant de quitter ?"):
            self.on_stop_all()
        self.destroy()

class ProcessDialog(tk.Toplevel):
    def __init__(self, parent, title="Process", initial: Optional[Dict[str, Any]] = None):
        super().__init__(parent)
        self.title(title)
        self.resizable(False, False)
        self.result: Optional[Dict[str, Any]] = None

        self.vars: Dict[str, Any] = {}
        init = initial or {}
        # Fields
        fields = [
            ("Nom", "name", init.get("name", "")),
            ("Commande (binaire/script)", "cmd", init.get("cmd", "")),
            ("Arguments (ligne)", "args", " ".join(init.get("args", [])) if isinstance(init.get("args"), list) else init.get("args", "")),
            ("Répertoire de travail (cwd)", "cwd", init.get("cwd", "")),
            ("Env (KEY=VAL;KEY2=VAL2)", "env", ";".join(f"{k}={v}" for k, v in (init.get("env") or {}).items())),
            ("Fichiers à surveiller (séparés par ;)", "watch_files", ";".join(init.get("watch_files", []))),
            ("Timeout arrêt (sec)", "stop_timeout", str(init.get("stop_timeout", STOP_TIMEOUT_SEC))),
        ]
        bools = [
            ("Démarrer automatiquement", "autostart", bool(init.get("autostart", False))),
            ("Redémarrer si crash", "autorestart_on_crash", bool(init.get("autorestart_on_crash", False))),
            ("Redémarrer si fichier change", "restart_on_change", bool(init.get("restart_on_change", False))),
            ("Exécuter via shell", "shell", bool(init.get("shell", False))),
        ]

        frm = ttk.Frame(self)
        frm.pack(padx=10, pady=10, fill=tk.BOTH, expand=True)

        self.entries: Dict[str, tk.Entry] = {}
        row = 0
        for label, key, default in fields:
            ttk.Label(frm, text=label).grid(row=row, column=0, sticky="w", pady=2)
            e = ttk.Entry(frm, width=64)
            e.insert(0, str(default))
            e.grid(row=row, column=1, sticky="w", pady=2)
            self.entries[key] = e
            row += 1

        self.bool_vars: Dict[str, tk.BooleanVar] = {}
        for label, key, default in bools:
            var = tk.BooleanVar(value=default)
            cb = ttk.Checkbutton(frm, text=label, variable=var)
            cb.grid(row=row, column=0, columnspan=2, sticky="w")
            self.bool_vars[key] = var
            row += 1

        btns = ttk.Frame(frm)
        btns.grid(row=row, column=0, columnspan=2, pady=(8,0), sticky="e")
        ttk.Button(btns, text="Annuler", command=self.destroy).pack(side=tk.RIGHT, padx=4)
        ttk.Button(btns, text="OK", command=self._on_ok).pack(side=tk.RIGHT, padx=4)

        self.bind("<Return>", lambda e: self._on_ok())
        self.bind("<Escape>", lambda e: self.destroy())

    def _on_ok(self):
        name = self.entries["name"].get().strip()
        cmd = self.entries["cmd"].get().strip()
        args_line = self.entries["args"].get().strip()
        cwd = self.entries["cwd"].get().strip() or None
        env_line = self.entries["env"].get().strip()
        wfiles_line = self.entries["watch_files"].get().strip()
        try:
            stop_timeout = int(self.entries["stop_timeout"].get().strip())
        except Exception:
            stop_timeout = STOP_TIMEOUT_SEC

        if not name or not cmd:
            messagebox.showerror("Erreur", "Nom et Commande sont requis.")
            return

        args: List[str] = shlex.split(args_line) if args_line else []
        env: Dict[str, str] = {}
        if env_line:
            for pair in env_line.split(";"):
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    env[k.strip()] = v.strip()
        wfiles: List[str] = [p.strip() for p in wfiles_line.split(";") if p.strip()]

        self.result = {
            "name": name,
            "cmd": cmd,
            "args": args,
            "cwd": cwd,
            "env": env,
            "autostart": bool(self.bool_vars["autostart"].get()),
            "autorestart_on_crash": bool(self.bool_vars["autorestart_on_crash"].get()),
            "restart_on_change": bool(self.bool_vars["restart_on_change"].get()),
            "watch_files": wfiles,
            "shell": bool(self.bool_vars["shell"].get()),
            "stop_timeout": stop_timeout,
        }
        self.destroy()

class LogViewer(tk.Toplevel):
    def __init__(self, parent, log_path: Path):
        super().__init__(parent)
        self.title(f"Log - {log_path.name}")
        self.geometry("900x600")

        self.log_path = log_path
        self.text = tk.Text(self, wrap="none")
        self.text.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        sb_x = ttk.Scrollbar(self, orient="horizontal", command=self.text.xview)
        self.text.configure(xscrollcommand=sb_x.set)
        sb_x.pack(side=tk.BOTTOM, fill=tk.X)

        sb_y = ttk.Scrollbar(self, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=sb_y.set)
        sb_y.pack(side=tk.RIGHT, fill=tk.Y)

        # Toolbar
        tb = ttk.Frame(self)
        tb.pack(side=tk.BOTTOM, fill=tk.X)
        ttk.Button(tb, text="Rafraîchir", command=self.refresh).pack(side=tk.LEFT, padx=4, pady=4)
        ttk.Button(tb, text="Ouvrir dossier", command=self.open_dir).pack(side=tk.LEFT, padx=4, pady=4)
        ttk.Button(tb, text="Fermer", command=self.destroy).pack(side=tk.RIGHT, padx=4, pady=4)

        self.refresh()

    def refresh(self):
        try:
            data = self.log_path.read_text(encoding="utf-8", errors="replace")
            self.text.delete("1.0", tk.END)
            self.text.insert("1.0", data)
            self.text.see(tk.END)
        except Exception as e:
            messagebox.showerror("Erreur", f"Impossible de lire le log: {e}")

    def open_dir(self):
        path = str(self.log_path.parent.absolute())
        if sys.platform.startswith("linux"):
            subprocess.Popen(["xdg-open", path])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        elif os.name == "nt":
            os.startfile(path)  # type: ignore

def ensure_default_config(path: Path):
    if path.exists():
        return
    default = {
        "log_dir": DEFAULT_LOG_DIR,
        "processes": [
            {
                "name": "Exemple Sleep 10",
                "cmd": "/bin/sleep",
                "args": ["10"],
                "cwd": None,
                "env": {},
                "autostart": False,
                "autorestart_on_crash": False,
                "restart_on_change": False,
                "watch_files": [],
                "shell": False,
                "stop_timeout": STOP_TIMEOUT_SEC
            }
        ]
    }
    try:
        with path.open("w", encoding="utf-8") as f:
            json.dump(default, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"Failed to write default config: {e}", file=sys.stderr)

def main():
    # Determine config path
    cfg_path = Path(DEFAULT_CONFIG_FILE)
    # Allow override via CLI
    if len(sys.argv) >= 2:
        cfg_path = Path(sys.argv[1]).expanduser().resolve()

    ensure_default_config(cfg_path)

    app = SupervisorApp(cfg_path)
    app.mainloop()

if __name__ == "__main__":
    main()
