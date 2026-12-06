#!/usr/bin/env python3
"""Lightweight GPU LAN server for InvoiceVision-Child.

Designed for 6 GB VRAM / 8 GB RAM laptops (e.g. RTX 3050 Laptop GPU):
- Keeps small 1B/OCR models ("ocr" LightOnOCR-2-1B + "table_helper" GLM-OCR-Q8_0)
  warm simultaneously (Dual-Small-Slot co-residency, ~2.76 GB weights total) with
  automatic single-slot fallback if co-loading hits VRAM limits.
- Terminates active small models and waits for free VRAM before loading large "qwen" (Qwen3-VL-4B).
- Auto-unloads idle GPU processes so the laptop reclaims full VRAM/RAM.
- Proxies /v1/chat/completions (streaming SSE and standard JSON).
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import http.client
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional


WORKER_VERSION = "2.10.17"
SMALL_CO_RESIDENT_ROLES = ("ocr", "table_helper")
GLM_OCR_MODEL_URL = "https://huggingface.co/ggml-org/GLM-OCR-GGUF/resolve/main/GLM-OCR-Q8_0.gguf"
GLM_OCR_MMPROJ_URL = "https://huggingface.co/ggml-org/GLM-OCR-GGUF/resolve/main/mmproj-GLM-OCR-Q8_0.gguf"


def _probe_machine_specs() -> Dict[str, Any]:
    """Capture local CPU, RAM, and GPU/VRAM specs once at startup for /health telemetry."""
    specs: Dict[str, Any] = {
        "hostName": socket.gethostname(),
        "gpuName": "",
        "vramGb": 0.0,
        "cpuName": platform.processor() or "",
        "ramGb": 0.0,
    }
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                val, _ = winreg.QueryValueEx(k, "ProcessorNameString")
                if str(val or "").strip():
                    specs["cpuName"] = " ".join(str(val).split())
        except Exception:
            pass
        try:
            class _MemStatus(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_uint32),
                    ("dwMemoryLoad", ctypes.c_uint32),
                    ("ullTotalPhys", ctypes.c_uint64),
                    ("ullAvailPhys", ctypes.c_uint64),
                    ("ullTotalPageFile", ctypes.c_uint64),
                    ("ullAvailPageFile", ctypes.c_uint64),
                    ("ullTotalVirtual", ctypes.c_uint64),
                    ("ullAvailVirtual", ctypes.c_uint64),
                    ("sullAvailExtendedVirtual", ctypes.c_uint64),
                ]

            ms = _MemStatus()
            ms.dwLength = ctypes.sizeof(ms)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)) and ms.ullTotalPhys > 0:
                specs["ramGb"] = round(ms.ullTotalPhys / (1024.0 ** 3), 1)
        except Exception:
            pass
    try:
        cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            stderr=subprocess.DEVNULL,
            timeout=3,
            creationflags=cflags,
        ).decode("utf-8", errors="ignore")
        first = next((ln.strip() for ln in out.splitlines() if ln.strip()), "")
        if first and "," in first:
            gname, mem_mb = first.rsplit(",", 1)
            specs["gpuName"] = gname.strip()
            try:
                specs["vramGb"] = round(float(mem_mb.strip()) / 1024.0, 1)
            except Exception:
                pass
    except Exception:
        pass
    return specs


def free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def attach_kill_on_close(pid: int) -> Optional[int]:
    if os.name != "nt" or not pid:
        return None
    try:
        k32 = ctypes.windll.kernel32
        h_job = k32.CreateJobObjectW(None, None)
        if not h_job:
            return None

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.c_uint32),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", ctypes.c_uint32),
                ("SchedulingClass", ctypes.c_uint32),
            ]

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [("ReadOperationCount", ctypes.c_uint64), ("WriteOperationCount", ctypes.c_uint64), ("OtherOperationCount", ctypes.c_uint64), ("ReadTransferCount", ctypes.c_uint64), ("WriteTransferCount", ctypes.c_uint64), ("OtherTransferCount", ctypes.c_uint64)]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x2000
        k32.SetInformationJobObject(h_job, 9, ctypes.byref(info), ctypes.sizeof(info))
        h_proc = k32.OpenProcess(0x1F0FFF, False, int(pid))
        if h_proc:
            k32.AssignProcessToJobObject(h_job, h_proc)
            k32.CloseHandle(h_proc)
        return int(h_job)
    except Exception:
        return None


class SingleSlotGpuSupervisor:
    """Manages GPU llama-server.exe slots with Dual-Small-Slot co-residency ('ocr' + 'table_helper') and exclusive 'qwen'."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.loaded_slots: Dict[str, Dict[str, Any]] = {}
        self.co_residency_enabled: bool = True
        self.active_role: str = ""
        self.active_port: int = 0
        self.active_proc: Optional[subprocess.Popen] = None
        self.active_job: Optional[int] = None
        self.active_log_file = None
        self.last_used: float = time.monotonic()
        self.busy_requests: int = 0
        self.swapping: bool = False
        self.target_role: str = ""
        self.log_dir = Path(args.log_dir).resolve()
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.machine_specs: Dict[str, Any] = _probe_machine_specs()
        self.table_helper_downloading: bool = False
        self.table_helper_download_error: str = ""

    def table_helper_ready(self) -> bool:
        try:
            m = Path(self.args.table_helper_model)
            mm = Path(self.args.table_helper_mmproj)
            return m.is_file() and m.stat().st_size >= 10_000_000 and mm.is_file() and mm.stat().st_size >= 10_000_000
        except Exception:
            return False

    @staticmethod
    def _download_file_atomic(url: str, target: Path, stop_ev: threading.Event) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        curl = shutil.which("curl.exe") or shutil.which("curl")
        curl_ok = False
        if curl:
            try:
                cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                proc = subprocess.Popen(
                    [curl, "-L", "--fail", "--retry", "3", "-C", "-", "-sS", "-o", str(part), url],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    creationflags=cflags,
                )
                while proc.poll() is None:
                    if stop_ev.is_set():
                        proc.terminate()
                        raise InterruptedError("Worker stopping")
                    time.sleep(0.5)
                if proc.returncode == 0 and part.is_file() and part.stat().st_size >= 10_000_000:
                    curl_ok = True
                else:
                    try:
                        part.unlink(missing_ok=True)
                    except Exception:
                        pass
            except Exception:
                try:
                    part.unlink(missing_ok=True)
                except Exception:
                    pass
        if not curl_ok:
            req = urllib.request.Request(url, headers={"User-Agent": f"InvoiceVision-GPUWorker/{WORKER_VERSION}"})
            with urllib.request.urlopen(req, timeout=120) as resp, part.open("wb") as fp:
                while True:
                    if stop_ev.is_set():
                        raise InterruptedError("Worker stopping")
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    fp.write(chunk)
        if not part.is_file() or part.stat().st_size < 10_000_000:
            raise RuntimeError(f"Downloaded file too small: {part}")
        os.replace(part, target)

    def start_table_helper_download_bg(self, stop_ev: threading.Event) -> None:
        if not getattr(self.args, "auto_download_table_helper", True) or self.table_helper_ready():
            return

        def _bg() -> None:
            self.table_helper_downloading = True
            self.table_helper_download_error = ""
            try:
                for target_str, url in (
                    (self.args.table_helper_model, GLM_OCR_MODEL_URL),
                    (self.args.table_helper_mmproj, GLM_OCR_MMPROJ_URL),
                ):
                    if stop_ev.is_set():
                        return
                    target = Path(target_str)
                    if target.is_file() and target.stat().st_size >= 10_000_000:
                        continue
                    print(f"[GPU Worker] Downloading Table Helper asset {target.name}...", flush=True)
                    self._download_file_atomic(url, target, stop_ev)
                    print(f"[GPU Worker] Table Helper asset ready: {target.name}", flush=True)
            except Exception as ex:
                self.table_helper_download_error = str(ex)
                print(f"[GPU Worker] Table Helper background download deferred/failed: {ex}", flush=True)
            finally:
                self.table_helper_downloading = False

        threading.Thread(target=_bg, daemon=True, name="table-helper-dl").start()

    def _sync_legacy_active_locked(self, preferred_role: str = "") -> None:
        with self.state_lock:
            alive_slots = {
                r: sl for r, sl in list(self.loaded_slots.items())
                if sl.get("proc") is not None and sl["proc"].poll() is None and int(sl.get("port") or 0) > 0
            }
            chosen_role = preferred_role if preferred_role in alive_slots else (next(iter(alive_slots)) if alive_slots else "")
            if chosen_role:
                sl = alive_slots[chosen_role]
                self.active_role = chosen_role
                self.active_port = int(sl["port"])
                self.active_proc = sl["proc"]
                self.active_job = sl.get("job")
                self.active_log_file = sl.get("log_file")
            else:
                self.active_role = ""
                self.active_port = 0
                self.active_proc = None
                self.active_job = None
                self.active_log_file = None

    def _stop_slot_locked(self, role: str) -> None:
        with self.state_lock:
            sl = self.loaded_slots.pop(role, None)
        if sl is None:
            return
        proc = sl.get("proc")
        if proc is not None and proc.poll() is None:
            print(f"[GPU Worker] Unloading '{role}' (pid={proc.pid})...", flush=True)
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=4)
                except Exception:
                    pass
        log_fp = sl.get("log_file")
        if log_fp is not None:
            try:
                log_fp.close()
            except Exception:
                pass
        job_h = sl.get("job")
        if job_h is not None and os.name == "nt":
            try:
                ctypes.windll.kernel32.CloseHandle(job_h)
            except Exception:
                pass
        self._sync_legacy_active_locked()

    def _stop_current_locked(self) -> None:
        for role in list(self.loaded_slots.keys()):
            self._stop_slot_locked(role)
        with self.state_lock:
            self.active_proc = None
            self.active_role = ""
            self.active_port = 0
            self.active_job = None
            self.active_log_file = None

    def _role_cmd(self, role: str, port: int, *, coresident: bool = False) -> tuple[list[str], Path]:
        if role == "qwen":
            model = Path(self.args.qwen_model)
            mmproj = Path(self.args.qwen_mmproj)
            ctx_val = int(self.args.qwen_ctx)
            rp = "1.05"
            ngl = str(self.args.qwen_ngl)
        elif role == "table_helper":
            model = Path(self.args.table_helper_model)
            mmproj = Path(self.args.table_helper_mmproj)
            ctx_val = int(self.args.table_helper_ctx)
            if coresident:
                ctx_val = min(ctx_val, 8192)
            rp = "1.05"
            ngl = str(self.args.table_helper_ngl)
        else:
            model = Path(self.args.lighton_model)
            mmproj = Path(self.args.lighton_mmproj)
            ctx_val = int(self.args.ocr_ctx)
            if coresident:
                ctx_val = min(ctx_val, 8192)
            rp = "1.12"
            ngl = str(self.args.ocr_ngl)
        ctx = str(ctx_val)
        if not model.is_file():
            raise FileNotFoundError(f"Model file missing for role={role}: {model}")
        cmd = [
            str(Path(self.args.llama_server)),
            "-m", str(model),
            "--host", "127.0.0.1",
            "--port", str(port),
            "-ngl", ngl,
            "-t", str(self.args.threads),
            "-np", "1",
            "-c", ctx,
            "--temp", "0",
            "--repeat-penalty", rp,
            "-fa", "on",
            "-ctk", "q8_0",
            "-ctv", "q8_0",
            "--no-warmup",
        ]
        if role in ("qwen", "table_helper"):
            cmd.extend(["--cache-reuse", "256"])
        if mmproj.is_file():
            cmd.extend(["--mmproj", str(mmproj)])
        return cmd, model

    def _start_slot_locked(self, norm_role: str, *, coresident: bool) -> int:
        port = free_local_port()
        cmd, model = self._role_cmd(norm_role, port, coresident=coresident)
        log_path = self.log_dir / f"gpu_{norm_role}_{model.stem}.log"
        log_fp = open(log_path, "w", encoding="utf-8", errors="replace")
        tag = "Dual-Small" if coresident else "Single-Slot"
        print(f"[GPU Worker] Loading '{norm_role}' ({model.name}, {tag}) on 127.0.0.1:{port}...", flush=True)
        cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_fp,
            stderr=subprocess.STDOUT,
            creationflags=cflags,
        )
        job_h = attach_kill_on_close(proc.pid)
        slot_rec = {
            "role": norm_role,
            "port": port,
            "proc": proc,
            "job": job_h,
            "log_file": log_fp,
            "last_used": time.monotonic(),
            "coresident": coresident,
        }
        with self.state_lock:
            self.loaded_slots[norm_role] = slot_rec
        self._sync_legacy_active_locked(preferred_role=norm_role)

        deadline = time.time() + 120
        while time.time() < deadline:
            if proc.poll() is not None:
                tail = log_path.read_text(encoding="utf-8", errors="replace")[-1200:]
                rc = proc.returncode
                self._stop_slot_locked(norm_role)
                raise RuntimeError(f"GPU llama-server exited early ({rc}):\n{tail}")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as resp:
                    if resp.status == 200:
                        now = time.monotonic()
                        with self.state_lock:
                            slot_rec["last_used"] = now
                            self.last_used = now
                        print(f"[GPU Worker] '{norm_role}' ready on port {port}.", flush=True)
                        return port
            except Exception:
                pass
            time.sleep(0.35)
        self._stop_slot_locked(norm_role)
        raise TimeoutError(f"GPU llama-server health timeout for role={norm_role}")

    def ensure_role(self, role: str) -> int:
        r_low = str(role or "").strip().lower()
        if r_low in ("qwen", "vision", "text"):
            norm_role = "qwen"
        elif r_low in ("table_helper", "table-helper", "table", "glm_ocr", "glm-ocr"):
            norm_role = "table_helper"
        else:
            norm_role = "ocr"
        with self.lock:
            with self.state_lock:
                now = time.monotonic()
                self.last_used = now
                existing = self.loaded_slots.get(norm_role)
                if (
                    existing is not None
                    and existing.get("proc") is not None
                    and existing["proc"].poll() is None
                    and int(existing.get("port") or 0) > 0
                ):
                    existing["last_used"] = now
                    port_ok = int(existing["port"])
                    self.active_role = norm_role
                    self.active_port = port_ok
                    self.active_proc = existing["proc"]
                    return port_ok
                self.swapping = True
                self.target_role = norm_role
            try:
                # Reap any crashed dead slot records first
                for dead_r in [
                    r for r, sl in list(self.loaded_slots.items())
                    if sl.get("proc") is None or sl["proc"].poll() is not None
                ]:
                    self._stop_slot_locked(dead_r)

                if norm_role in SMALL_CO_RESIDENT_ROLES and self.co_residency_enabled:
                    # Unload large 'qwen' if loaded, keep the sibling small model warm
                    if "qwen" in self.loaded_slots:
                        self._stop_slot_locked("qwen")
                    has_sibling = any(
                        r in self.loaded_slots and r != norm_role
                        for r in SMALL_CO_RESIDENT_ROLES
                    )
                    try:
                        return self._start_slot_locked(norm_role, coresident=has_sibling)
                    except Exception as co_ex:
                        if not has_sibling:
                            raise
                        print(
                            f"[GPU Worker] Co-resident start of '{norm_role}' failed ({co_ex}); "
                            "falling back to single-slot mode.",
                            flush=True,
                        )
                        self.co_residency_enabled = False
                        self._stop_current_locked()
                        return self._start_slot_locked(norm_role, coresident=False)
                else:
                    self._stop_current_locked()
                    return self._start_slot_locked(norm_role, coresident=False)
            finally:
                with self.state_lock:
                    self.swapping = False
                    self.target_role = ""

    def maybe_unload_idle(self, idle_sec: float) -> None:
        if idle_sec <= 0:
            return
        with self.lock:
            now = time.monotonic()
            with self.state_lock:
                if self.busy_requests > 0:
                    return
                stale_roles = [
                    r for r, sl in self.loaded_slots.items()
                    if sl.get("proc") is not None and (now - float(sl.get("last_used") or 0.0)) >= idle_sec
                ]
            for r in stale_roles:
                self._stop_slot_locked(r)

    def status_snapshot(self) -> Dict[str, Any]:
        with self.state_lock:
            proc = self.active_proc
            alive = bool(proc is not None and proc.poll() is None)
            loaded_roles = sorted(
                r for r, sl in list(self.loaded_slots.items())
                if sl.get("proc") is not None and sl["proc"].poll() is None
            )
            snap = {
                "ok": True,
                "workerVersion": WORKER_VERSION,
                "activeRole": self.active_role if alive else (loaded_roles[0] if loaded_roles else ""),
                "activePid": proc.pid if (alive and proc) else None,
                "loadedRoles": loaded_roles,
                "coResident": len(loaded_roles) > 1,
                "coResidencyEnabled": bool(self.co_residency_enabled),
                "busyRequests": self.busy_requests,
                "swapping": self.swapping,
                "targetRole": self.target_role if self.swapping else "",
                "ocrModelReady": Path(self.args.lighton_model).is_file(),
                "qwenModelReady": Path(self.args.qwen_model).is_file() and Path(self.args.qwen_mmproj).is_file(),
                "tableHelperReady": self.table_helper_ready(),
                "tableHelperDownloading": bool(self.table_helper_downloading),
                "tableHelperModel": Path(self.args.table_helper_model).name,
                "tableHelperDownloadError": str(self.table_helper_download_error or ""),
                "llamaServerFound": Path(self.args.llama_server).is_file(),
                "schedulerMode": "role_grouped",
            }
            snap.update(self.machine_specs)
            return snap

    def shutdown(self) -> None:
        with self.lock:
            self._stop_current_locked()


def resolve_defaults() -> Dict[str, Path]:
    script_dir = Path(__file__).resolve().parent
    roots = [
        Path(r"C:\AccountingAutomationHub\InvoiceVisionChild\Runtime"),
        script_dir.parent.parent / "Runtime",
        Path(r"C:\Users\welcome\.gemini\antigravity\scratch\InvoiceOcrLab"),
    ]
    llama_srv: Optional[Path] = None
    models_dir: Optional[Path] = None
    for rt in roots:
        if not rt.exists():
            continue
        ls = rt / "llama_bin" / "llama-server.exe"
        if llama_srv is None and ls.is_file():
            llama_srv = ls
        md = rt / "models"
        if models_dir is None and md.is_dir():
            models_dir = md
    base_rt = Path(r"C:\AccountingAutomationHub\InvoiceVisionChild\Runtime")
    md_eff = models_dir or (base_rt / "models")
    return {
        "llama_server": llama_srv or (base_rt / "llama_bin" / "llama-server.exe"),
        "lighton_model": md_eff / "lightonocr-2-1b" / "LightOnOCR-2-1B-Q8_0.gguf",
        "lighton_mmproj": md_eff / "lightonocr-2-1b" / "mmproj-LightOnOCR-2-1B-f16.gguf",
        "qwen_model": md_eff / "qwen3-vl-4b" / "Qwen3VL-4B-Instruct-Q4_K_M.gguf",
        "qwen_mmproj": md_eff / "qwen3-vl-4b" / "mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf",
        "table_helper_model": md_eff / "glm-ocr" / "GLM-OCR-Q8_0.gguf",
        "table_helper_mmproj": md_eff / "glm-ocr" / "mmproj-GLM-OCR-Q8_0.gguf",
        "log_dir": Path(os.environ.get("LOCALAPPDATA") or script_dir) / "InvoiceVisionChild" / "GpuWorkerLogs",
    }


def _normalize_role_name(role: str) -> str:
    r_low = str(role or "").strip().lower()
    if r_low in ("qwen", "vision", "text"):
        return "qwen"
    if r_low in ("table_helper", "table-helper", "table", "glm_ocr", "glm-ocr"):
        return "table_helper"
    return "ocr"


def _vram_group_for_role(role: str) -> str:
    return "qwen" if _normalize_role_name(role) == "qwen" else "small"


class _GpuRoleScheduler:
    """Groups co-resident 'small' requests (ocr + table_helper) together to eliminate 6GB VRAM swap thrashing,
    while capping consecutive group streaks so 'qwen' requests never starve."""

    def __init__(self, initial_group: str = "small", max_group_streak: int = 6) -> None:
        self._cond = threading.Condition()
        self._busy = False
        self._current_group = initial_group if initial_group in ("small", "qwen") else "small"
        self._active_group = ""
        self._waiters: Dict[str, deque[threading.Event]] = {
            "small": deque(),
            "qwen": deque(),
        }
        self._group_streak = 0
        self._max_group_streak = max(1, int(max_group_streak))

    def _wake_next_locked(self) -> None:
        if self._busy:
            return
        cur = self._current_group
        other = "qwen" if cur == "small" else "small"
        chosen = ""
        if self._waiters[cur] and (not self._waiters[other] or self._group_streak < self._max_group_streak):
            chosen = cur
        elif self._waiters[other]:
            chosen = other
            self._current_group = other
            self._group_streak = 0
        elif self._waiters[cur]:
            chosen = cur
            self._group_streak = 0
        if chosen:
            ev = self._waiters[chosen].popleft()
            self._busy = True
            self._active_group = chosen
            self._group_streak += 1
            ev.set()

    def acquire(self, role: str) -> None:
        grp = _vram_group_for_role(role)
        ev = threading.Event()
        with self._cond:
            self._waiters[grp].append(ev)
            self._wake_next_locked()
        ev.wait()

    def release(self) -> None:
        with self._cond:
            self._busy = False
            self._active_group = ""
            self._wake_next_locked()

    def __enter__(self) -> "_GpuRoleScheduler":
        return self

    @contextlib.contextmanager
    def slot(self, role: str):
        self.acquire(role)
        try:
            yield
        finally:
            self.release()


def main() -> int:
    d = resolve_defaults()
    p = argparse.ArgumentParser(description="InvoiceVision-Child LAN Single-Slot GPU Worker")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8081)
    p.add_argument("--api-key", default=os.environ.get("AAH_GPU_WORKER_KEY", ""))
    p.add_argument("--llama-server", default=str(d["llama_server"]))
    p.add_argument("--lighton-model", default=str(d["lighton_model"]))
    p.add_argument("--lighton-mmproj", default=str(d["lighton_mmproj"]))
    p.add_argument("--qwen-model", default=str(d["qwen_model"]))
    p.add_argument("--qwen-mmproj", default=str(d["qwen_mmproj"]))
    p.add_argument("--table-helper-model", default=str(d["table_helper_model"]))
    p.add_argument("--table-helper-mmproj", default=str(d["table_helper_mmproj"]))
    p.add_argument("--ocr-ctx", type=int, default=12288)
    p.add_argument("--qwen-ctx", type=int, default=8192)
    p.add_argument("--table-helper-ctx", type=int, default=12288)
    p.add_argument("--ocr-ngl", type=int, default=99)
    p.add_argument("--qwen-ngl", type=int, default=99)
    p.add_argument("--table-helper-ngl", type=int, default=99)
    p.add_argument("--auto-download-table-helper", dest="auto_download_table_helper", action="store_true", default=True)
    p.add_argument("--no-auto-download-table-helper", dest="auto_download_table_helper", action="store_false")
    p.add_argument("--threads", type=int, default=8)
    p.add_argument("--idle-unload-sec", type=float, default=300.0)
    p.add_argument("--log-dir", default=str(d["log_dir"]))
    args = p.parse_args()

    log_dir = Path(args.log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    stdio_log_file = None
    if sys.stdout is None or sys.stderr is None:
        stdio_log_file = open(log_dir / "gpu_worker_server.log", "a", encoding="utf-8", errors="replace", buffering=1)
        if sys.stdout is None:
            sys.stdout = stdio_log_file
        if sys.stderr is None:
            sys.stderr = stdio_log_file

    sup = SingleSlotGpuSupervisor(args)
    api_key = str(args.api_key or "").strip()
    stop_ev = threading.Event()
    scheduler = _GpuRoleScheduler(initial_group="small", max_group_streak=6)

    def _idle_reaper() -> None:
        while not stop_ev.wait(10.0):
            sup.maybe_unload_idle(args.idle_unload_sec)

    threading.Thread(target=_idle_reaper, daemon=True).start()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *msg_args: Any) -> None:
            return

        def _check_auth(self) -> bool:
            if not api_key:
                return True
            got = str(self.headers.get("X-API-Key") or "").strip()
            if got == api_key:
                return True
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b'{"ok":false,"error":"unauthorized"}')
            return False

        def do_GET(self) -> None:
            if self.path.split("?")[0] == "/health":
                if not self._check_auth():
                    return
                body = json.dumps(sup.status_snapshot()).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            path_only = self.path.split("?", 1)[0]
            if path_only == "/warmup":
                if not self._check_auth():
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    req_json = json.loads(raw.decode("utf-8")) if raw.strip() else {}
                    role = str((req_json or {}).get("role") or "ocr")
                except Exception:
                    role = "ocr"
                norm_r = _normalize_role_name(role)
                with sup.state_lock:
                    existing = sup.loaded_slots.get(norm_r)
                    already = bool(
                        existing is not None
                        and existing.get("proc") is not None
                        and existing["proc"].poll() is None
                        and int(existing.get("port") or 0) > 0
                    )
                    in_progress = bool(sup.swapping and sup.target_role == norm_r)
                    if already:
                        now = time.monotonic()
                        existing["last_used"] = now
                        sup.last_used = now
                if already:
                    body = json.dumps({"ok": True, "alreadyLoaded": True, "role": norm_r}).encode("utf-8")
                    self.send_response(200)
                else:
                    if not in_progress:
                        def _bg_warm(r_name: str = norm_r) -> None:
                            try:
                                with scheduler.slot(r_name):
                                    sup.ensure_role(r_name)
                            except Exception as wex:
                                print(f"[GPU Worker] Warmup '{r_name}' skipped/failed: {wex}", flush=True)

                        threading.Thread(target=_bg_warm, daemon=True, name=f"warmup-{norm_r}").start()
                    body = json.dumps({"ok": True, "warming": True, "role": norm_r}).encode("utf-8")
                    self.send_response(202)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path_only != "/v1/chat/completions":
                self.send_response(404)
                self.end_headers()
                return
            if not self._check_auth():
                return
            headers_sent = False
            try:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                req_json = json.loads(raw.decode("utf-8"))
                role = str(req_json.pop("model_role", "ocr") or "ocr")
                with scheduler.slot(role):
                    with sup.state_lock:
                        sup.busy_requests += 1
                    try:
                        port = sup.ensure_role(role)
                        is_stream = bool(req_json.get("stream"))
                        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=600)
                        try:
                            conn.request(
                                "POST",
                                "/v1/chat/completions",
                                body=json.dumps(req_json).encode("utf-8"),
                                headers={"Content-Type": "application/json"},
                            )
                            resp = conn.getresponse()
                            try:
                                ctype = resp.getheader("Content-Type") or ("text/event-stream" if is_stream else "application/json")
                                if is_stream:
                                    self.send_response(resp.status)
                                    self.send_header("Content-Type", ctype)
                                    self.send_header("Cache-Control", "no-cache")
                                    self.end_headers()
                                    headers_sent = True
                                    while True:
                                        chunk = resp.read(4096)
                                        if not chunk:
                                            break
                                        self.wfile.write(chunk)
                                        self.wfile.flush()
                                else:
                                    data = resp.read()
                                    self.send_response(resp.status)
                                    self.send_header("Content-Type", ctype)
                                    self.send_header("Content-Length", str(len(data)))
                                    self.end_headers()
                                    headers_sent = True
                                    self.wfile.write(data)
                            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                                return
                        finally:
                            conn.close()
                    finally:
                        with sup.state_lock:
                            sup.busy_requests = max(0, sup.busy_requests - 1)
                            now = time.monotonic()
                            sup.last_used = now
                            r_low = role.strip().lower()
                            norm_r = (
                                "qwen" if r_low in ("qwen", "vision", "text")
                                else ("table_helper" if r_low in ("table_helper", "table-helper", "table", "glm_ocr", "glm-ocr") else "ocr")
                            )
                            if norm_r in sup.loaded_slots:
                                sup.loaded_slots[norm_r]["last_used"] = now
            except Exception as ex:
                if headers_sent:
                    print(f"[GPU Worker] Client stream closed mid-response: {ex}", flush=True)
                    return
                try:
                    err_b = json.dumps({"ok": False, "error": str(ex)}).encode("utf-8")
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err_b)))
                    self.end_headers()
                    self.wfile.write(err_b)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

    try:
        srv = ThreadingHTTPServer((args.host, int(args.port)), Handler)
    except OSError:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{int(args.port)}/health", timeout=2) as resp:
                if resp.status == 200:
                    print(f"[GPU Worker] Already running on port {args.port}; exiting duplicate instance.", flush=True)
                    stop_ev.set()
                    if stdio_log_file is not None:
                        try:
                            stdio_log_file.close()
                        except Exception:
                            pass
                    return 0
        except Exception:
            pass
        raise
    print(f"[GPU Worker] Listening on http://{args.host}:{args.port} (single-GPU-slot mode, idle unload={args.idle_unload_sec}s)", flush=True)
    print(f"[GPU Worker] OCR model  : {args.lighton_model}", flush=True)
    print(f"[GPU Worker] Qwen model : {args.qwen_model}", flush=True)
    print(f"[GPU Worker] TableHelper: {args.table_helper_model}", flush=True)
    sup.start_table_helper_download_bg(stop_ev)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_ev.set()
        srv.server_close()
        sup.shutdown()
        if stdio_log_file is not None:
            try:
                stdio_log_file.close()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
