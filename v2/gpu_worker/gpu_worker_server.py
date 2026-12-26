#!/usr/bin/env python3
"""Lightweight GPU LAN server for InvoiceVision-Child and AAH Bank OCR.

Designed for 6 GB VRAM / 8 GB RAM laptops (e.g. RTX 3050 Laptop GPU):
- Keeps small 1B/OCR models ("ocr" LightOnOCR-2-1B + "table_helper" GLM-OCR-Q8_0)
  warm simultaneously (Dual-Small-Slot co-residency, ~2.76 GB weights total) with
  automatic single-slot fallback if co-loading hits VRAM limits.
- Terminates active models before loading exclusive roles: "qwen" (Qwen3-VL-4B)
  or "bank_ocr" (PaddleOCR-VL-1.6-GGUF for AAH Bank Statement OCR).
- Auto-unloads idle GPU processes so the laptop reclaims full VRAM/RAM.
- Proxies /v1/chat/completions, /bank-ocr/v1/chat/completions (OpenAI-compatible
  for PaddleX llama-cpp-server backend), /v1/models, /bank-ocr/v1/models, /warmup,
  and /health.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import ctypes
import http.client
import json
import os
import platform
import re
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
from typing import Any, Dict, List, Optional, Tuple


WORKER_VERSION = "2.10.50"
_NO_MMAP_FLAG_CACHE: Dict[str, list[str]] = {}

_RAPID_WORKER_LOCK = threading.Lock()
_RAPID_WORKER_INIT_LOCK = threading.Lock()
_RAPID_WORKER_TRIED = False
_RAPID_WORKER_INST: Any = None
_RAPID_WORKER_AVAIL: Optional[bool] = None
_RAPID_WORKER_ORIENT_KEYWORDS = (
    "invoice", "gst", "tax", "total", "amount", "hsn", "date", "cgst", "sgst", "igst",
    "bill", "mrp", "qty", "rate", "rupees", "net", "payable", "pan", "irn", "credit",
    "discount", "taxable", "particulars", "buyer", "seller", "supplier",
)
_RAPID_WORKER_HDR_TOKS = ("taxinvoice", "invoiceno", "billno", "gstin", "supplier", "registeredname", "buyer", "irn")
_RAPID_WORKER_FTR_TOKS = ("amountinwords", "rupees", "netpayable", "grandtotal", "authorised", "authorized", "signature", "terms")


def _is_worker_rapid_ocr_available() -> bool:
    global _RAPID_WORKER_AVAIL
    if _RAPID_WORKER_AVAIL is not None:
        return bool(_RAPID_WORKER_AVAIL)
    try:
        import importlib.util

        has_cv2 = importlib.util.find_spec("cv2") is not None
        has_np = importlib.util.find_spec("numpy") is not None
        has_rapid = importlib.util.find_spec("rapidocr_onnxruntime") is not None
        _RAPID_WORKER_AVAIL = bool(has_cv2 and has_np and has_rapid)
    except Exception:
        _RAPID_WORKER_AVAIL = False
    return bool(_RAPID_WORKER_AVAIL)


def _get_worker_rapid_ocr() -> Any:
    global _RAPID_WORKER_TRIED, _RAPID_WORKER_INST, _RAPID_WORKER_AVAIL
    if not _RAPID_WORKER_TRIED:
        with _RAPID_WORKER_INIT_LOCK:
            if not _RAPID_WORKER_TRIED:
                _RAPID_WORKER_TRIED = True
                try:
                    from rapidocr_onnxruntime import RapidOCR  # type: ignore

                    threads = min(6, max(2, (os.cpu_count() or 8) // 2))
                    try:
                        _RAPID_WORKER_INST = RapidOCR(use_cls=False, intra_op_num_threads=threads, inter_op_num_threads=1)
                    except TypeError:
                        _RAPID_WORKER_INST = RapidOCR()
                    _RAPID_WORKER_AVAIL = True
                except Exception:
                    _RAPID_WORKER_INST = None
                    _RAPID_WORKER_AVAIL = False
    return _RAPID_WORKER_INST


def _score_worker_rapid_boxes(boxes: List[Dict[str, Any]]) -> Tuple[Tuple[int, int, int, int, int, int], int, int, int, float]:
    if not boxes:
        return (0, 0, 0, 0, 0, 0), 0, 0, 0, 0.0
    joined = " ".join(str(b.get("text") or "").lower() for b in boxes)
    kw_hits = sum(1 for k in _RAPID_WORKER_ORIENT_KEYWORDS if k in joined)
    readable = 0
    horiz = 0
    hy: List[float] = []
    fy: List[float] = []
    for b in boxes:
        txt = str(b.get("text") or "")
        alnum = re.sub(r"[^A-Za-z0-9]", "", txt)
        if len(alnum) >= 3 and (len(re.findall(r"[A-Za-z]", txt)) >= 2 or re.search(r"\d+\.\d{2}", txt)):
            readable += 1
        if (float(b["x2"]) - float(b["x1"])) > (float(b["y2"]) - float(b["y1"])) * 1.1:
            horiz += 1
        tn = alnum.lower()
        cy = 0.5 * (float(b["y1"]) + float(b["y2"]))
        is_h = any(t in tn for t in _RAPID_WORKER_HDR_TOKS)
        is_f = any(t in tn for t in _RAPID_WORKER_FTR_TOKS)
        if is_h and not is_f:
            hy.append(cy)
        elif is_f and not is_h:
            fy.append(cy)
    horiz_ratio = float(horiz) / float(max(1, len(boxes)))
    upright_bonus = 0
    if hy and fy:
        hm, fm = sum(hy) / len(hy), sum(fy) / len(fy)
        if hm < fm - 0.08:
            upright_bonus = 3
        elif hm > fm + 0.08:
            upright_bonus = -3
    elif hy:
        upright_bonus = 1 if (sum(hy) / len(hy)) < 0.45 else -1
    elif fy:
        upright_bonus = 1 if (sum(fy) / len(fy)) > 0.55 else -1
    score = (
        1 if kw_hits >= 2 else 0,
        upright_bonus if kw_hits >= 2 else 0,
        1 if horiz_ratio >= 0.55 else 0,
        kw_hits,
        readable,
        len(boxes),
    )
    return score, kw_hits, readable, upright_bonus, horiz_ratio


def _worker_reading_box_to_image(u1: float, v1: float, u2: float, v2: float, orient: str) -> Tuple[float, float, float, float]:
    if orient == "90_cw":
        x1, y1, x2, y2 = 1.0 - v2, u1, 1.0 - v1, u2
    elif orient == "90_ccw":
        x1, y1, x2, y2 = v1, 1.0 - u2, v2, 1.0 - u1
    elif orient == "180":
        x1, y1, x2, y2 = 1.0 - u2, 1.0 - v2, 1.0 - u1, 1.0 - v1
    else:
        x1, y1, x2, y2 = u1, v1, u2, v2
    x1 = round(max(0.0, min(1.0, x1)), 4)
    y1 = round(max(0.0, min(1.0, y1)), 4)
    x2 = round(max(x1, min(1.0, x2)), 4)
    y2 = round(max(y1, min(1.0, y2)), 4)
    return (x1, y1, x2, y2)


def _run_worker_rapid_boxes(im_bgr: Any, max_dim_limit: int = 1600) -> List[Dict[str, Any]]:
    import cv2  # type: ignore

    ocr = _get_worker_rapid_ocr()
    boxes_out: List[Dict[str, Any]] = []
    if ocr is None or im_bgr is None or getattr(im_bgr, "size", 0) == 0:
        return boxes_out
    ih, iw = im_bgr.shape[:2]
    det_img = im_bgr
    limit = max(480, int(max_dim_limit or 1600))
    if max(ih, iw) > limit:
        scale = float(limit) / float(max(ih, iw))
        det_img = cv2.resize(im_bgr, (max(1, int(iw * scale)), max(1, int(ih * scale))), interpolation=cv2.INTER_AREA)
    with _RAPID_WORKER_LOCK:
        res, _ = ocr(det_img)
    if res:
        dh, dw = det_img.shape[:2]
        for item in res:
            if not item or len(item) < 2:
                continue
            poly, txt = item[0], str(item[1] or "").strip()
            if not txt or not poly:
                continue
            xs = [float(pt[0]) / max(1, dw) for pt in poly]
            ys = [float(pt[1]) / max(1, dh) for pt in poly]
            boxes_out.append({
                "x1": round(max(0.0, min(xs)), 4),
                "y1": round(max(0.0, min(ys)), 4),
                "x2": round(min(1.0, max(xs)), 4),
                "y2": round(min(1.0, max(ys)), 4),
                "text": txt,
            })
    return boxes_out


def _detect_worker_rapid_boxes_with_orient(
    img_bytes: bytes,
    *,
    known_upright: bool = False,
    max_dim_limit: int = 1600,
) -> Dict[str, Any]:
    import cv2  # type: ignore
    import numpy as np  # type: ignore

    t0 = time.perf_counter()
    arr = np.frombuffer(img_bytes, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None or img.size == 0:
        return {"ok": False, "error": "invalid_image"}
    h, w = img.shape[:2]
    b0 = _run_worker_rapid_boxes(img, max_dim_limit=max_dim_limit)
    sc0, kw0, read0, up0, hr0 = _score_worker_rapid_boxes(b0)
    best_orient = "0"
    best_boxes = b0
    best_score = sc0

    skip_rot_probe = bool(
        (kw0 >= 3 and read0 >= 20 and up0 >= 0 and hr0 >= 0.55)
        or (known_upright and up0 >= 0 and (kw0 >= 2 or (read0 >= 8 and hr0 >= 0.45)))
    )
    if not skip_rot_probe:
        cand_list = (
            (("90_ccw", cv2.ROTATE_90_CLOCKWISE), ("90_cw", cv2.ROTATE_90_COUNTERCLOCKWISE), ("180", cv2.ROTATE_180))
            if w > h
            else (("180", cv2.ROTATE_180), ("90_ccw", cv2.ROTATE_90_CLOCKWISE), ("90_cw", cv2.ROTATE_90_COUNTERCLOCKWISE))
        )
        best_rot_im = None
        use_fast_probe = max(h, w) > 1050
        for cand_orient, rot_code in cand_list:
            rot_im = cv2.rotate(img, rot_code)
            bc = _run_worker_rapid_boxes(rot_im, max_dim_limit=960) if use_fast_probe else _run_worker_rapid_boxes(rot_im, max_dim_limit=max_dim_limit)
            scc, kwc, readc, upc, hrc = _score_worker_rapid_boxes(bc)
            if scc > best_score:
                best_score = scc
                best_orient = cand_orient
                best_boxes = bc
                best_rot_im = rot_im
            if kwc >= 3 and readc >= 20 and upc >= 1 and hrc >= 0.60:
                break
        if best_rot_im is not None and use_fast_probe:
            full_bc = _run_worker_rapid_boxes(best_rot_im, max_dim_limit=max_dim_limit)
            if full_bc:
                best_boxes = full_bc

    if best_orient != "0" and best_boxes:
        boxes_out = []
        for b in best_boxes:
            x1, y1, x2, y2 = _worker_reading_box_to_image(float(b["x1"]), float(b["y1"]), float(b["x2"]), float(b["y2"]), best_orient)
            boxes_out.append({"x1": x1, "y1": y1, "x2": x2, "y2": y2, "text": b["text"]})
    else:
        boxes_out = best_boxes

    return {
        "ok": True,
        "w": int(w),
        "h": int(h),
        "orient": best_orient,
        "boxes": boxes_out,
        "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 1),
    }


def _detect_no_mmap_args(llama_server_path: str) -> list[str]:
    """Probe llama-server --help once to pick the supported no-mmap flag (-lm none vs --no-mmap)."""
    key = str(llama_server_path or "").strip()
    if key in _NO_MMAP_FLAG_CACHE:
        return list(_NO_MMAP_FLAG_CACHE[key])
    p = Path(key) if key else None
    if p is None or not p.is_file():
        return ["-lm", "none"]
    try:
        cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        out = subprocess.check_output(
            [str(p), "--help"],
            stderr=subprocess.STDOUT,
            timeout=5,
            creationflags=cflags,
        ).decode("utf-8", errors="ignore")
        if "--load-mode" in out or "-lm," in out:
            flags = ["-lm", "none"]
        elif "--no-mmap" in out:
            flags = ["--no-mmap"]
        else:
            flags = []
    except Exception:
        flags = []
    _NO_MMAP_FLAG_CACHE[key] = list(flags)
    return list(flags)


def _resolve_ocr_parallel_slots(vram_gb: float, requested: int = 0) -> int:
    """Resolve concurrent continuous-batching decode slots (-np) for LightOnOCR-2-1B.

    v2.10.35: Cap <=6.5 GB laptop GPUs (e.g. RTX 3050 6 GB with ~1 GB Windows DWM overhead) to
    2 parallel slots so LightOnOCR + vision encoder + KV cache stay 100% inside dedicated GDDR6
    VRAM instead of spilling into slow PCIe shared system RAM (10-23 t/s).
    """
    if int(requested or 0) > 0:
        return max(1, min(16, int(requested)))
    vram = float(vram_gb or 0.0)
    if vram >= 15.0:
        return 6
    if vram >= 11.0:
        return 5
    if vram >= 7.5:
        return 4
    if vram >= 3.5:
        return 2
    return 1


def _resolve_bank_ocr_parallel_slots(vram_gb: float, requested: int = 0) -> int:
    """Resolve concurrent continuous-batching decode slots (-np) for PaddleOCR-VL-1.6-GGUF."""
    if int(requested or 0) > 0:
        return max(1, min(16, int(requested)))
    vram = float(vram_gb or 0.0)
    if vram >= 15.0:
        return 8
    if vram >= 11.0:
        return 6
    if vram >= 7.5:
        return 4
    if vram >= 5.5:
        return 3
    if vram >= 3.5:
        return 2
    return 1
SMALL_CO_RESIDENT_ROLES = ("ocr", "table_helper")
FAST_CO_RESIDENT_ROLES = ("ocr_fast", "table_helper_fast", "qwen_fast")
FAST_SLOT2_ROLES = ("table_helper_fast", "qwen_fast")
GLM_OCR_MODEL_URL = "https://huggingface.co/ggml-org/GLM-OCR-GGUF/resolve/main/GLM-OCR-Q8_0.gguf"
GLM_OCR_MMPROJ_URL = "https://huggingface.co/ggml-org/GLM-OCR-GGUF/resolve/main/mmproj-GLM-OCR-Q8_0.gguf"
PADDLE_BANK_OCR_MODEL_URL = "https://huggingface.co/PaddlePaddle/PaddleOCR-VL-1.6-GGUF/resolve/main/PaddleOCR-VL-1.6-GGUF.gguf"
PADDLE_BANK_OCR_MMPROJ_URL = "https://huggingface.co/PaddlePaddle/PaddleOCR-VL-1.6-GGUF/resolve/main/PaddleOCR-VL-1.6-GGUF-mmproj.gguf"
# v2.10.50: Quantized co-resident Fast Tier assets (stored alongside existing full-weight models, never replacing them)
LIGHTON_MMPROJ_Q8_URL = "https://huggingface.co/staghado/LightOnOCR-2-1B-Q4_K_M-GGUF/resolve/main/mmproj-LightOnOCR-2-1B-Q8_0.gguf"
GLM_OCR_Q4_MODEL_URL = "https://huggingface.co/mradermacher/GLM-OCR-GGUF/resolve/main/GLM-OCR.Q4_K_M.gguf"
QWEN2B_MODEL_URL = "https://huggingface.co/Qwen/Qwen3-VL-2B-Instruct-GGUF/resolve/main/Qwen3VL-2B-Instruct-Q4_K_M.gguf"
QWEN2B_MMPROJ_URL = "https://huggingface.co/Qwen/Qwen3-VL-2B-Instruct-GGUF/resolve/main/mmproj-Qwen3VL-2B-Instruct-Q8_0.gguf"


def _probe_machine_specs() -> Dict[str, Any]:
    """Capture local CPU, RAM, and GPU/VRAM specs once at startup for /health telemetry."""
    specs: Dict[str, Any] = {
        "hostName": socket.gethostname(),
        "gpuName": "",
        "vramGb": 0.0,
        "gpuBackend": "none",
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
            specs["gpuBackend"] = "cuda"
            try:
                specs["vramGb"] = round(float(mem_mb.strip()) / 1024.0, 1)
            except Exception:
                pass
    except Exception:
        pass
    if not specs["gpuName"] and os.name == "nt":
        # Fallback: detect discrete Vulkan/DirectX GPU (e.g. AMD Radeon RX) when nvidia-smi is absent
        try:
            cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            ps_cmd = (
                "Get-CimInstance Win32_VideoController | "
                "Where-Object { $_.AdapterRAM -gt 2147483648 -and $_.Name -notmatch 'Basic Display|Microsoft' } | "
                "Sort-Object AdapterRAM -Descending | Select-Object -First 1 Name,AdapterRAM | ConvertTo-Json -Compress"
            )
            out_vk = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                stderr=subprocess.DEVNULL,
                timeout=3,
                creationflags=cflags,
            ).decode("utf-8", errors="ignore").strip()
            if out_vk.startswith("{"):
                vj = json.loads(out_vk)
                vname = str(vj.get("Name") or "").strip()
                vram_b = float(vj.get("AdapterRAM") or 0.0)
                if vname and vram_b >= 2.0 * (1024.0 ** 3):
                    specs["gpuName"] = vname
                    specs["vramGb"] = round(vram_b / (1024.0 ** 3), 1)
                    specs["gpuBackend"] = "vulkan"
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
        self.role_cond = threading.Condition(self.state_lock)
        self.loaded_slots: Dict[str, Dict[str, Any]] = {}
        self.role_in_flight: Dict[str, int] = {}
        self.co_residency_enabled: bool = True
        self.active_role: str = ""
        self.active_port: int = 0
        self.active_proc: Optional[subprocess.Popen] = None
        self.active_job: Optional[int] = None
        self.active_log_file = None
        self.active_role_since: float = time.monotonic()
        self.last_used: float = time.monotonic()
        self.busy_requests: int = 0
        self.swapping: bool = False
        self.target_role: str = ""
        self.scheduler: Optional["_GpuRoleScheduler"] = None
        self.log_dir = Path(args.log_dir).resolve()
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.machine_specs: Dict[str, Any] = _probe_machine_specs()
        _vram_gb = float(self.machine_specs.get("vramGb") or 0.0)
        # v2.10.31: On <=6.5 GB VRAM GPUs (e.g. RTX 3050 6 GB), running legacy LightOnOCR (-np 3) + GLM-OCR-Q8
        # simultaneously overflows dedicated VRAM into slow Windows WDDM shared RAM (45-65s/page).
        # Keep legacy Dual-Small co-residency enabled only on >=7.5 GB GPUs (or unknown 0.0 test environments).
        self.co_residency_enabled = (_vram_gb <= 0.0) or (_vram_gb >= 7.5)
        # v2.10.50: Quantized Fast Tier (LightOnOCR Q8+Q8mmproj ~1.84GB + GLM-OCR Q4 ~1.38GB / Qwen3-VL-2B Q4 ~1.88GB)
        # fits 2 models simultaneously inside 6.0 GB VRAM (~3.22-3.72 GB total) with >=1.5 GB headroom!
        self.fast_co_residency_enabled = (_vram_gb <= 0.0) or (_vram_gb >= 5.5)
        self.fast_max_resident_slots = 3 if (_vram_gb <= 0.0 or _vram_gb >= 7.5) else 2
        self.ocr_parallel_slots: int = _resolve_ocr_parallel_slots(
            float(self.machine_specs.get("vramGb") or 0.0),
            int(getattr(self.args, "ocr_parallel", 0) or 0),
        )
        self.bank_ocr_parallel_slots: int = _resolve_bank_ocr_parallel_slots(
            float(self.machine_specs.get("vramGb") or 0.0),
            int(getattr(self.args, "bank_ocr_parallel", 0) or 0),
        )
        self.table_helper_downloading: bool = False
        self.table_helper_download_error: str = ""
        self.bank_ocr_downloading: bool = False
        self.bank_ocr_download_error: str = ""
        self.fast_tier_downloading: bool = False
        self.fast_tier_download_current: str = ""
        self.fast_tier_download_error: str = ""
        self._live_vram_used_mb: int = 0
        self._live_vram_free_mb: int = 0
        self._live_vram_total_mb: int = 0
        self._disable_no_mmap_flag: bool = False

    def _resolve_ocr_ctx(self, slots: Optional[int] = None, *, coresident: bool = False) -> int:
        eff_slots = max(1, int(slots if slots is not None else self.ocr_parallel_slots))
        req_ctx = int(getattr(self.args, "ocr_ctx", 0) or 0)
        if eff_slots <= 1:
            base = req_ctx if req_ctx > 0 else 12288
            return min(base, 8192) if coresident else base
        vram = float(self.machine_specs.get("vramGb") or 0.0)
        if 0.0 < vram <= 6.5:
            per_slot = 5120 if coresident else 7168
        else:
            per_slot = 8192
        target = eff_slots * per_slot
        if coresident:
            return target
        return max(req_ctx, target) if req_ctx > 0 else target

    def _resolve_qwen_ctx(self) -> int:
        req_ctx = int(getattr(self.args, "qwen_ctx", 0) or 0)
        if req_ctx > 0:
            return req_ctx
        vram = float(self.machine_specs.get("vramGb") or 0.0)
        if 0.0 < vram <= 6.5:
            return 5120
        return 8192

    def _should_use_no_mmap(self) -> bool:
        ram = float(self.machine_specs.get("ramGb") or 0.0)
        return 0.0 < ram <= 10.0

    def _resolve_no_mmap_args(self) -> list[str]:
        if self._disable_no_mmap_flag or not self._should_use_no_mmap():
            return []
        return _detect_no_mmap_args(str(self.args.llama_server))

    def _resolve_bank_ocr_ctx(self, slots: Optional[int] = None) -> int:
        eff_slots = max(1, int(slots if slots is not None else self.bank_ocr_parallel_slots))
        req_ctx = int(getattr(self.args, "bank_ocr_ctx", 0) or 0)
        if req_ctx <= 0:
            return max(16384, eff_slots * 8192)
        if eff_slots > 1:
            return max(req_ctx, eff_slots * 8192)
        return req_ctx

    def table_helper_ready(self) -> bool:
        try:
            m = Path(self.args.table_helper_model)
            mm = Path(self.args.table_helper_mmproj)
            return m.is_file() and m.stat().st_size >= 10_000_000 and mm.is_file() and mm.stat().st_size >= 10_000_000
        except Exception:
            return False

    def bank_ocr_ready(self) -> bool:
        try:
            bm = str(getattr(self.args, "bank_ocr_model", "") or "")
            bmm = str(getattr(self.args, "bank_ocr_mmproj", "") or "")
            if not bm or not bmm:
                return False
            m = Path(bm)
            mm = Path(bmm)
            return m.is_file() and m.stat().st_size >= 10_000_000 and mm.is_file() and mm.stat().st_size >= 10_000_000
        except Exception:
            return False

    def _fast_tier_paths(self) -> Dict[str, Path]:
        lo_m = Path(str(getattr(self.args, "lighton_model", "") or ""))
        th_mm = Path(str(getattr(self.args, "table_helper_mmproj", "") or ""))
        models_dir = lo_m.parent.parent if lo_m.parent.name else Path(r"C:\AccountingAutomationHub\InvoiceVisionChild\Runtime\models")
        return {
            "lighton_model": lo_m,
            "lighton_mmproj_fast": Path(str(getattr(self.args, "lighton_mmproj_fast", "") or (lo_m.parent / "mmproj-LightOnOCR-2-1B-Q8_0.gguf"))),
            "table_helper_fast_model": Path(str(getattr(self.args, "table_helper_fast_model", "") or (th_mm.parent / "GLM-OCR-Q4_K_M.gguf"))),
            "table_helper_mmproj": th_mm,
            "qwen_fast_model": Path(str(getattr(self.args, "qwen_fast_model", "") or (models_dir / "qwen3-vl-2b" / "Qwen3VL-2B-Instruct-Q4_K_M.gguf"))),
            "qwen_fast_mmproj": Path(str(getattr(self.args, "qwen_fast_mmproj", "") or (models_dir / "qwen3-vl-2b" / "mmproj-Qwen3VL-2B-Instruct-Q8_0.gguf"))),
        }

    def ocr_fast_ready(self) -> bool:
        try:
            fp = self._fast_tier_paths()
            return (
                fp["lighton_model"].is_file() and fp["lighton_model"].stat().st_size >= 10_000_000
                and fp["lighton_mmproj_fast"].is_file() and fp["lighton_mmproj_fast"].stat().st_size >= 10_000_000
            )
        except Exception:
            return False

    def table_helper_fast_ready(self) -> bool:
        try:
            fp = self._fast_tier_paths()
            return (
                fp["table_helper_fast_model"].is_file() and fp["table_helper_fast_model"].stat().st_size >= 10_000_000
                and fp["table_helper_mmproj"].is_file() and fp["table_helper_mmproj"].stat().st_size >= 10_000_000
            )
        except Exception:
            return False

    def qwen_fast_ready(self) -> bool:
        try:
            fp = self._fast_tier_paths()
            return (
                fp["qwen_fast_model"].is_file() and fp["qwen_fast_model"].stat().st_size >= 10_000_000
                and fp["qwen_fast_mmproj"].is_file() and fp["qwen_fast_mmproj"].stat().st_size >= 10_000_000
            )
        except Exception:
            return False

    def fast_tier_ready(self) -> bool:
        return self.ocr_fast_ready() and self.table_helper_fast_ready() and self.qwen_fast_ready()

    def fast_tier_files_status(self) -> Dict[str, Dict[str, Any]]:
        fp = self._fast_tier_paths()
        out: Dict[str, Dict[str, Any]] = {}
        for k in ("lighton_mmproj_fast", "table_helper_fast_model", "qwen_fast_model", "qwen_fast_mmproj"):
            p = fp[k]
            part = p.with_name(p.name + ".part")
            sz = 0
            ready = False
            try:
                if p.is_file():
                    sz = p.stat().st_size
                    ready = sz >= 10_000_000
                elif part.is_file():
                    sz = part.stat().st_size
            except Exception:
                pass
            out[k] = {"file": p.name, "ready": ready, "sizeMb": round(sz / 1048576.0, 1)}
        return out

    def refresh_live_vram(self) -> None:
        if str(self.machine_specs.get("gpuBackend") or "") != "cuda":
            return
        try:
            cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            out = subprocess.check_output(
                ["nvidia-smi", "--query-gpu=memory.used,memory.free,memory.total", "--format=csv,noheader,nounits"],
                stderr=subprocess.DEVNULL,
                timeout=2,
                creationflags=cflags,
            ).decode("utf-8", errors="ignore")
            first = next((ln.strip() for ln in out.splitlines() if ln.strip()), "")
            parts = [x.strip() for x in first.split(",")]
            if len(parts) == 3:
                used_mb, free_mb, tot_mb = int(float(parts[0])), int(float(parts[1])), int(float(parts[2]))
                with self.state_lock:
                    self._live_vram_used_mb = used_mb
                    self._live_vram_free_mb = free_mb
                    self._live_vram_total_mb = tot_mb
        except Exception:
            pass

    def start_fast_tier_download_bg(self, stop_ev: threading.Event) -> None:
        if not getattr(self.args, "auto_download_fast_tier", True) or self.fast_tier_ready():
            return

        def _bg() -> None:
            self.fast_tier_downloading = True
            self.fast_tier_download_error = ""
            fp = self._fast_tier_paths()
            targets = (
                (fp["lighton_mmproj_fast"], LIGHTON_MMPROJ_Q8_URL),
                (fp["table_helper_fast_model"], GLM_OCR_Q4_MODEL_URL),
                (fp["qwen_fast_model"], QWEN2B_MODEL_URL),
                (fp["qwen_fast_mmproj"], QWEN2B_MMPROJ_URL),
            )
            try:
                for target, url in targets:
                    if stop_ev.is_set():
                        return
                    if target.is_file() and target.stat().st_size >= 10_000_000:
                        continue
                    self.fast_tier_download_current = target.name
                    print(f"[GPU Worker] Downloading Fast-Tier asset {target.name}...", flush=True)
                    self._download_file_atomic(url, target, stop_ev)
                    print(f"[GPU Worker] Fast-Tier asset ready: {target.name}", flush=True)
            except Exception as ex:
                self.fast_tier_download_error = str(ex)
                print(f"[GPU Worker] Fast-Tier background download deferred/failed: {ex}", flush=True)
            finally:
                self.fast_tier_download_current = ""
                self.fast_tier_downloading = False

        threading.Thread(target=_bg, daemon=True, name="fast-tier-dl").start()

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

    def start_bank_ocr_download_bg(self, stop_ev: threading.Event) -> None:
        if not getattr(self.args, "auto_download_bank_ocr", True) or self.bank_ocr_ready():
            return

        def _bg() -> None:
            self.bank_ocr_downloading = True
            self.bank_ocr_download_error = ""
            try:
                for target_str, url in (
                    (self.args.bank_ocr_model, PADDLE_BANK_OCR_MODEL_URL),
                    (self.args.bank_ocr_mmproj, PADDLE_BANK_OCR_MMPROJ_URL),
                ):
                    if stop_ev.is_set():
                        return
                    target = Path(target_str)
                    if target.is_file() and target.stat().st_size >= 10_000_000:
                        continue
                    print(f"[GPU Worker] Downloading Bank OCR asset {target.name}...", flush=True)
                    self._download_file_atomic(url, target, stop_ev)
                    print(f"[GPU Worker] Bank OCR asset ready: {target.name}", flush=True)
            except Exception as ex:
                self.bank_ocr_download_error = str(ex)
                print(f"[GPU Worker] Bank OCR background download deferred/failed: {ex}", flush=True)
            finally:
                self.bank_ocr_downloading = False

        threading.Thread(target=_bg, daemon=True, name="bank-ocr-dl").start()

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
        if role == "bank_ocr":
            model = Path(self.args.bank_ocr_model)
            mmproj = Path(self.args.bank_ocr_mmproj)
            slots = max(1, int(self.bank_ocr_parallel_slots))
            ctx_val = self._resolve_bank_ocr_ctx(slots)
            ngl = str(self.args.bank_ocr_ngl)
            if not model.is_file():
                raise FileNotFoundError(f"Model file missing for role=bank_ocr: {model}")
            cmd = [
                str(Path(self.args.llama_server)),
                "-m", str(model),
                "--host", "127.0.0.1",
                "--port", str(port),
                "-ngl", ngl,
                "-t", str(self.args.threads),
                "-np", str(slots),
                "-c", str(ctx_val),
                "--temp", "0",
                "-fa", "on",
                "-ctk", "q8_0",
                "-ctv", "q8_0",
                "--no-warmup",
            ]
            if mmproj.is_file():
                cmd.extend(["--mmproj", str(mmproj)])
            return cmd, model
        if role == "ocr_fast":
            fp = self._fast_tier_paths()
            model = fp["lighton_model"]
            mmproj = fp["lighton_mmproj_fast"]
            slots = max(1, int(self.ocr_parallel_slots))
            vram = float(self.machine_specs.get("vramGb") or 0.0)
            per_slot = 5120 if (0.0 < vram <= 6.5) else 8192
            ctx_val = slots * per_slot
            rp = "1.0"
            ngl = str(self.args.ocr_ngl)
        elif role == "table_helper_fast":
            fp = self._fast_tier_paths()
            model = fp["table_helper_fast_model"]
            mmproj = fp["table_helper_mmproj"]
            slots = 1
            vram = float(self.machine_specs.get("vramGb") or 0.0)
            ctx_val = 6144 if (0.0 < vram <= 6.5) else 8192
            rp = "1.05"
            ngl = str(self.args.table_helper_ngl)
        elif role == "qwen_fast":
            fp = self._fast_tier_paths()
            model = fp["qwen_fast_model"]
            mmproj = fp["qwen_fast_mmproj"]
            slots = 1
            vram = float(self.machine_specs.get("vramGb") or 0.0)
            ctx_val = 4096 if (0.0 < vram <= 6.5) else 8192
            rp = "1.05"
            ngl = str(self.args.qwen_ngl)
        elif role == "qwen":
            model = Path(self.args.qwen_model)
            mmproj = Path(self.args.qwen_mmproj)
            slots = 1
            ctx_val = self._resolve_qwen_ctx()
            rp = "1.05"
            ngl = str(self.args.qwen_ngl)
        elif role == "table_helper":
            model = Path(self.args.table_helper_model)
            mmproj = Path(self.args.table_helper_mmproj)
            slots = 1
            ctx_val = int(self.args.table_helper_ctx)
            vram = float(self.machine_specs.get("vramGb") or 0.0)
            if coresident or (0.0 < vram <= 6.5):
                ctx_val = min(ctx_val, 8192)
            rp = "1.05"
            ngl = str(self.args.table_helper_ngl)
        else:
            model = Path(self.args.lighton_model)
            mmproj = Path(self.args.lighton_mmproj)
            slots = max(1, int(self.ocr_parallel_slots))
            ctx_val = self._resolve_ocr_ctx(slots, coresident=coresident)
            # v2.10.46: Never penalize repeated HTML table tokens (<td>, 0.00, 9.00, HSNs);
            # runaway loops are caught safely by the linear O(N) stream repetition detector.
            rp = "1.0"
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
            "-np", str(slots),
            "-c", ctx,
            "--temp", "0",
            "--repeat-penalty", rp,
            "-fa", "on",
            "-ctk", "q8_0",
            "-ctv", "q8_0",
            "--no-warmup",
        ]
        if role in ("qwen", "qwen_fast"):
            cmd.extend(self._resolve_no_mmap_args())
        if role in ("qwen", "table_helper", "qwen_fast", "table_helper_fast"):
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
            self.active_role_since = time.monotonic()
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
        norm_role = _normalize_role_name(role)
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
                    if self.active_role != norm_role:
                        self.active_role_since = now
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

                if norm_role in FAST_CO_RESIDENT_ROLES and self.fast_co_residency_enabled:
                    # Unload any legacy / exclusive non-fast roles first (bank_ocr, ocr, table_helper, qwen)
                    for non_fast_r in [
                        r for r in list(self.loaded_slots.keys())
                        if r not in FAST_CO_RESIDENT_ROLES
                    ]:
                        self._stop_slot_locked(non_fast_r)
                    # On 6 GB GPUs (max 2 resident fast slots): keep 'ocr_fast' pinned in Slot 1,
                    # and swap only Slot 2 ('table_helper_fast' <-> 'qwen_fast')!
                    if self.fast_max_resident_slots <= 2:
                        if norm_role in FAST_SLOT2_ROLES:
                            evict_list = [r for r in FAST_SLOT2_ROLES if r != norm_role and r in self.loaded_slots]
                        else:
                            # Loading 'ocr_fast': keep at most 1 Slot-2 sibling warm
                            loaded_s2 = [r for r in FAST_SLOT2_ROLES if r in self.loaded_slots]
                            evict_list = sorted(
                                loaded_s2,
                                key=lambda r: float((self.loaded_slots.get(r) or {}).get("last_used") or 0.0),
                            )[:-1] if len(loaded_s2) > 1 else []
                        for ev_r in evict_list:
                            drain_deadline = time.monotonic() + 60.0
                            with self.state_lock:
                                while self.role_in_flight.get(ev_r, 0) > 0 and time.monotonic() < drain_deadline:
                                    self.role_cond.wait(timeout=0.5)
                            self._stop_slot_locked(ev_r)
                    has_sibling = any(
                        r in self.loaded_slots and r != norm_role
                        for r in FAST_CO_RESIDENT_ROLES
                    )
                    try:
                        p_fast = self._start_slot_locked(norm_role, coresident=has_sibling)
                        self.refresh_live_vram()
                        return p_fast
                    except Exception as co_ex:
                        if norm_role == "ocr_fast" and int(self.ocr_parallel_slots) > 1:
                            print(
                                f"[GPU Worker] Multi-slot ocr_fast start (-np {self.ocr_parallel_slots}) failed ({co_ex}); "
                                "falling back to -np 1.",
                                flush=True,
                            )
                            self.ocr_parallel_slots = 1
                            if self.scheduler is not None:
                                self.scheduler.set_group_concurrency("fast", 2)
                                self.scheduler.set_group_concurrency("small", 1)
                            self._stop_slot_locked("ocr_fast")
                            try:
                                p_fast = self._start_slot_locked("ocr_fast", coresident=has_sibling)
                                self.refresh_live_vram()
                                return p_fast
                            except Exception as single_ex:
                                co_ex = single_ex
                        if not has_sibling:
                            raise co_ex
                        print(
                            f"[GPU Worker] Co-resident fast start of '{norm_role}' failed ({co_ex}); "
                            "falling back to single-slot fast mode.",
                            flush=True,
                        )
                        drain_deadline = time.monotonic() + 60.0
                        with self.state_lock:
                            while any(
                                cnt > 0 for r, cnt in self.role_in_flight.items() if r != norm_role
                            ) and time.monotonic() < drain_deadline:
                                self.role_cond.wait(timeout=0.5)
                        self.fast_co_residency_enabled = False
                        self._stop_current_locked()
                        p_fast = self._start_slot_locked(norm_role, coresident=False)
                        self.refresh_live_vram()
                        return p_fast
                elif norm_role in SMALL_CO_RESIDENT_ROLES and self.co_residency_enabled:
                    # Unload any exclusive slot ('qwen', 'bank_ocr', etc.), keep sibling small model warm
                    for exclusive_r in [
                        r for r in list(self.loaded_slots.keys())
                        if r not in SMALL_CO_RESIDENT_ROLES
                    ]:
                        self._stop_slot_locked(exclusive_r)
                    has_sibling = any(
                        r in self.loaded_slots and r != norm_role
                        for r in SMALL_CO_RESIDENT_ROLES
                    )
                    try:
                        return self._start_slot_locked(norm_role, coresident=has_sibling)
                    except Exception as co_ex:
                        if norm_role == "ocr" and int(self.ocr_parallel_slots) > 1:
                            print(
                                f"[GPU Worker] Multi-slot ocr start (-np {self.ocr_parallel_slots}) failed ({co_ex}); "
                                "falling back to -np 1.",
                                flush=True,
                            )
                            self.ocr_parallel_slots = 1
                            if self.scheduler is not None:
                                self.scheduler.set_group_concurrency("small", 1)
                            self._stop_slot_locked("ocr")
                            try:
                                return self._start_slot_locked("ocr", coresident=has_sibling)
                            except Exception as single_ex:
                                co_ex = single_ex
                        if not has_sibling:
                            raise co_ex
                        print(
                            f"[GPU Worker] Co-resident start of '{norm_role}' failed ({co_ex}); "
                            "falling back to single-slot mode.",
                            flush=True,
                        )
                        # Wait for any sibling 'small' request in-flight before unloading sibling slot
                        drain_deadline = time.monotonic() + 60.0
                        with self.state_lock:
                            while any(
                                cnt > 0 for r, cnt in self.role_in_flight.items() if r != norm_role
                            ) and time.monotonic() < drain_deadline:
                                self.role_cond.wait(timeout=0.5)
                        self.co_residency_enabled = False
                        self._stop_current_locked()
                        return self._start_slot_locked(norm_role, coresident=False)
                else:
                    self._stop_current_locked()
                    try:
                        return self._start_slot_locked(norm_role, coresident=False)
                    except Exception as ex:
                        if norm_role == "ocr" and int(self.ocr_parallel_slots) > 1:
                            print(
                                f"[GPU Worker] Multi-slot ocr start (-np {self.ocr_parallel_slots}) failed ({ex}); "
                                "falling back to -np 1.",
                                flush=True,
                            )
                            self.ocr_parallel_slots = 1
                            if self.scheduler is not None:
                                self.scheduler.set_group_concurrency("small", 1)
                            self._stop_current_locked()
                            return self._start_slot_locked(norm_role, coresident=False)
                        if norm_role == "bank_ocr" and int(self.bank_ocr_parallel_slots) > 1:
                            print(
                                f"[GPU Worker] Multi-slot bank_ocr start (-np {self.bank_ocr_parallel_slots}) failed ({ex}); "
                                "falling back to -np 1.",
                                flush=True,
                            )
                            self.bank_ocr_parallel_slots = 1
                            if self.scheduler is not None:
                                self.scheduler.set_group_concurrency("bank_ocr", 1)
                            self._stop_current_locked()
                            return self._start_slot_locked(norm_role, coresident=False)
                        if norm_role == "qwen" and not self._disable_no_mmap_flag and any(
                            tok in str(ex).lower() for tok in ("invalid argument", "--no-mmap", "--load-mode", "-lm")
                        ):
                            print(
                                f"[GPU Worker] 'qwen' start rejected load-mode flag ({ex}); "
                                "retrying with default llama-server load mode.",
                                flush=True,
                            )
                            self._disable_no_mmap_flag = True
                            self._stop_current_locked()
                            return self._start_slot_locked(norm_role, coresident=False)
                        raise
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
        q_snap = (
            self.scheduler.queue_depth_snapshot()
            if self.scheduler is not None and hasattr(self.scheduler, "queue_depth_snapshot")
            else {"total": 0, "small": 0, "table_helper": 0, "qwen": 0, "bank_ocr": 0}
        )
        with self.state_lock:
            proc = self.active_proc
            alive = bool(proc is not None and proc.poll() is None)
            loaded_roles = sorted(
                r for r, sl in list(self.loaded_slots.items())
                if sl.get("proc") is not None and sl["proc"].poll() is None
            )
            vram_gb = float(self.machine_specs.get("vramGb") or 0.0)
            tier_score = round(
                vram_gb * 12.0 + (25.0 if self.co_residency_enabled else 0.0) + int(self.ocr_parallel_slots) * 6.0,
                1,
            )
            active_elapsed = round(max(0.0, time.monotonic() - float(self.active_role_since or time.monotonic())), 1) if alive else 0.0
            snap = {
                "ok": True,
                "workerVersion": WORKER_VERSION,
                "activeRole": self.active_role if alive else (loaded_roles[0] if loaded_roles else ""),
                "activeRoleElapsedSec": active_elapsed,
                "activePid": proc.pid if (alive and proc) else None,
                "loadedRoles": loaded_roles,
                "coResident": len(loaded_roles) > 1,
                "coResidencyEnabled": bool(self.co_residency_enabled),
                "fastCoResidencyEnabled": bool(self.fast_co_residency_enabled),
                "fastMaxResidentSlots": int(self.fast_max_resident_slots),
                "fastTierReady": self.fast_tier_ready(),
                "ocrFastReady": self.ocr_fast_ready(),
                "tableHelperFastReady": self.table_helper_fast_ready(),
                "qwenFastReady": self.qwen_fast_ready(),
                "fastTierDownloading": bool(self.fast_tier_downloading),
                "fastTierDownloadCurrent": str(self.fast_tier_download_current or ""),
                "fastTierDownloadError": str(self.fast_tier_download_error or ""),
                "fastTierFiles": self.fast_tier_files_status(),
                "vramUsedMb": int(self._live_vram_used_mb),
                "vramFreeMb": int(self._live_vram_free_mb),
                "vramTotalMb": int(self._live_vram_total_mb),
                "busyRequests": self.busy_requests,
                "queueDepth": int(q_snap.get("total", 0)),
                "queueByGroup": q_snap,
                "gpuTierScore": tier_score,
                "swapping": self.swapping,
                "targetRole": self.target_role if self.swapping else "",
                "ocrModelReady": Path(self.args.lighton_model).is_file(),
                "ocrParallelSlots": int(self.ocr_parallel_slots),
                "ocrContextTokens": int(self._resolve_ocr_ctx()),
                "qwenModelReady": Path(self.args.qwen_model).is_file() and Path(self.args.qwen_mmproj).is_file(),
                "qwenContextTokens": int(self._resolve_qwen_ctx()),
                "tableHelperReady": self.table_helper_ready(),
                "tableHelperDownloading": bool(self.table_helper_downloading),
                "tableHelperModel": Path(self.args.table_helper_model).name,
                "tableHelperDownloadError": str(self.table_helper_download_error or ""),
                "bankOcrModelReady": self.bank_ocr_ready(),
                "bankOcrDownloading": bool(self.bank_ocr_downloading),
                "bankOcrModel": Path(str(getattr(self.args, "bank_ocr_model", "") or "PaddleOCR-VL-1.6-GGUF.gguf")).name,
                "bankOcrDownloadError": str(self.bank_ocr_download_error or ""),
                "bankOcrParallelSlots": int(self.bank_ocr_parallel_slots),
                "bankOcrContextTokens": int(self._resolve_bank_ocr_ctx()),
                "supportedRoles": ["ocr", "table_helper", "qwen", "bank_ocr", "ocr_fast", "table_helper_fast", "qwen_fast"],
                "rapidOcrReady": _is_worker_rapid_ocr_available(),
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
    bank_model = md_eff / "paddleocr-vl-1.6" / "PaddleOCR-VL-1.6-GGUF.gguf"
    bank_mmproj = md_eff / "paddleocr-vl-1.6" / "PaddleOCR-VL-1.6-GGUF-mmproj.gguf"
    if not (bank_model.is_file() and bank_mmproj.is_file()):
        protected_root = Path(r"C:\ProgramData\AAH-BankOCR-Protected\versions")
        if protected_root.is_dir():
            for ver_dir in sorted(protected_root.iterdir(), reverse=True):
                cand_m = ver_dir / "_llama_models" / "PaddleOCR-VL-1.6-GGUF.gguf"
                cand_mm = ver_dir / "_llama_models" / "PaddleOCR-VL-1.6-GGUF-mmproj.gguf"
                try:
                    if (
                        cand_m.is_file()
                        and cand_m.stat().st_size >= 10_000_000
                        and cand_mm.is_file()
                        and cand_mm.stat().st_size >= 10_000_000
                    ):
                        bank_model = cand_m
                        bank_mmproj = cand_mm
                        break
                except Exception:
                    continue
    return {
        "llama_server": llama_srv or (base_rt / "llama_bin" / "llama-server.exe"),
        "lighton_model": md_eff / "lightonocr-2-1b" / "LightOnOCR-2-1B-Q8_0.gguf",
        "lighton_mmproj": md_eff / "lightonocr-2-1b" / "mmproj-LightOnOCR-2-1B-f16.gguf",
        "lighton_mmproj_fast": md_eff / "lightonocr-2-1b" / "mmproj-LightOnOCR-2-1B-Q8_0.gguf",
        "qwen_model": md_eff / "qwen3-vl-4b" / "Qwen3VL-4B-Instruct-Q4_K_M.gguf",
        "qwen_mmproj": md_eff / "qwen3-vl-4b" / "mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf",
        "qwen_fast_model": md_eff / "qwen3-vl-2b" / "Qwen3VL-2B-Instruct-Q4_K_M.gguf",
        "qwen_fast_mmproj": md_eff / "qwen3-vl-2b" / "mmproj-Qwen3VL-2B-Instruct-Q8_0.gguf",
        "table_helper_model": md_eff / "glm-ocr" / "GLM-OCR-Q8_0.gguf",
        "table_helper_fast_model": md_eff / "glm-ocr" / "GLM-OCR-Q4_K_M.gguf",
        "table_helper_mmproj": md_eff / "glm-ocr" / "mmproj-GLM-OCR-Q8_0.gguf",
        "bank_ocr_model": bank_model,
        "bank_ocr_mmproj": bank_mmproj,
        "log_dir": Path(os.environ.get("LOCALAPPDATA") or script_dir) / "InvoiceVisionChild" / "GpuWorkerLogs",
    }


def _normalize_role_name(role: str) -> str:
    r_low = str(role or "").strip().lower()
    if r_low in ("bank_ocr", "bank-ocr", "bank", "paddleocr", "paddleocr-vl", "paddleocr-vl-1.6", "paddleocr-vl-1.6-gguf"):
        return "bank_ocr"
    if "paddleocr" in r_low or r_low.startswith("bank_ocr") or r_low.startswith("bank-ocr"):
        return "bank_ocr"
    if r_low in ("ocr_fast", "ocr-fast", "lighton_fast", "lighton-fast"):
        return "ocr_fast"
    if r_low in ("table_helper_fast", "table-helper-fast", "table_fast", "glm_fast", "glm-fast"):
        return "table_helper_fast"
    if r_low in ("qwen_fast", "qwen-fast", "qwen2b", "qwen-2b", "qwen3-vl-2b"):
        return "qwen_fast"
    if r_low in ("qwen", "vision", "text"):
        return "qwen"
    if r_low in ("table_helper", "table-helper", "table", "glm_ocr", "glm-ocr"):
        return "table_helper"
    return "ocr"


def _vram_group_for_role(role: str, *, co_resident_small: bool = True, co_resident_fast: bool = True) -> str:
    norm = _normalize_role_name(role)
    if norm in FAST_CO_RESIDENT_ROLES:
        if co_resident_fast:
            return "fast"
        return norm
    if norm == "qwen":
        return "qwen"
    if norm == "bank_ocr":
        return "bank_ocr"
    if norm == "table_helper" and not co_resident_small:
        return "table_helper"
    return "small"


class _GpuRoleScheduler:
    """Groups co-resident 'small' requests (ocr + table_helper on >=7.5GB GPUs) together,
    groups quantized 2-slot co-resident 'fast' requests (ocr_fast + table_helper_fast/qwen_fast on >=5.5GB GPUs),
    separates legacy 'ocr' ('small') and 'table_helper' into dedicated VRAM batches on <=6.5GB GPUs
    to prevent WDDM shared-RAM thrashing, allows up to `bank_ocr_parallel` concurrent requests,
    and cycles fairly across exclusive groups so no role starves."""

    _GROUPS = ("fast", "small", "table_helper", "qwen", "bank_ocr", "ocr_fast", "table_helper_fast", "qwen_fast")

    def __init__(
        self,
        initial_group: str = "small",
        max_group_streak: int = 6,
        bank_ocr_parallel: int = 1,
        ocr_parallel: int = 1,
        co_resident_small: bool = True,
        co_resident_fast: bool = True,
        fast_max_slots: int = 2,
    ) -> None:
        self._cond = threading.Condition()
        self._active_count = 0
        self._current_group = initial_group if initial_group in self._GROUPS else "small"
        self._active_group = ""
        self._co_resident_small = bool(co_resident_small)
        self._co_resident_fast = bool(co_resident_fast)
        self._waiters: Dict[str, deque[threading.Event]] = {
            g: deque() for g in self._GROUPS
        }
        ocr_p = max(1, min(16, int(ocr_parallel or 1)))
        slot2_p = 2 if int(fast_max_slots or 2) >= 3 else 1
        self._group_concurrency: Dict[str, int] = {
            "fast": ocr_p + slot2_p,
            "small": ocr_p,
            "table_helper": 1,
            "qwen": 1,
            "bank_ocr": max(1, min(16, int(bank_ocr_parallel or 1))),
            "ocr_fast": ocr_p,
            "table_helper_fast": 1,
            "qwen_fast": 1,
        }
        # Per-subslot semaphores inside 'fast' group so ocr_fast (Slot 1) runs in parallel
        # with table_helper_fast/qwen_fast (Slot 2) without starvation or Slot-2 collision!
        self._fast_ocr_sem = threading.Semaphore(ocr_p)
        self._fast_slot2_sem = threading.Semaphore(slot2_p)
        self._group_streak = 0
        self._max_group_streak = max(1, int(max_group_streak))

    def set_group_concurrency(self, group: str, limit: int) -> None:
        if group not in self._group_concurrency:
            return
        with self._cond:
            self._group_concurrency[group] = max(1, min(16, int(limit or 1)))
            self._wake_next_locked()

    @property
    def _busy(self) -> bool:
        return self._active_count > 0

    def queue_depth_snapshot(self) -> Dict[str, int]:
        with self._cond:
            by_g = {g: len(self._waiters[g]) for g in self._GROUPS}
            by_g["total"] = sum(by_g.values())
            return by_g

    def _next_other_with_waiters(self, cur: str) -> str:
        idx = self._GROUPS.index(cur)
        for offset in range(1, len(self._GROUPS)):
            cand = self._GROUPS[(idx + offset) % len(self._GROUPS)]
            if self._waiters[cand]:
                return cand
        return ""

    def _wake_next_locked(self) -> None:
        if self._active_count == 0:
            cur = self._current_group
            other = self._next_other_with_waiters(cur)
            chosen = ""
            cur_conc = self._group_concurrency.get(cur, 1)
            # v2.10.33/38: Cap exclusive 'qwen' streak to 1 when faster OCR/table work is waiting so
            # back-to-back Qwen escalations never starve fast LightOnOCR bills.
            if cur == "qwen":
                streak_cap = 1
            elif cur in ("bank_ocr", "small", "fast") and cur_conc > 1:
                streak_cap = max(self._max_group_streak, cur_conc * 4)
            else:
                streak_cap = self._max_group_streak
            if self._waiters[cur] and (not other or self._group_streak < streak_cap):
                chosen = cur
            elif other:
                chosen = other
                self._current_group = other
                self._group_streak = 0
            elif self._waiters[cur]:
                chosen = cur
                self._group_streak = 0
            if not chosen:
                self._active_group = ""
                return
            self._active_group = chosen

        grp = self._active_group
        if not grp:
            return
        max_conc = self._group_concurrency.get(grp, 1)
        other = self._next_other_with_waiters(grp)
        if grp == "qwen":
            streak_cap = 1
        elif grp in ("bank_ocr", "small", "fast") and max_conc > 1:
            streak_cap = max(self._max_group_streak, max_conc * 4)
        else:
            streak_cap = self._max_group_streak
        while (
            self._active_count < max_conc
            and self._waiters[grp]
            and (not other or self._group_streak < streak_cap)
        ):
            ev = self._waiters[grp].popleft()
            self._active_count += 1
            self._group_streak += 1
            ev.set()

    def acquire(self, role: str) -> None:
        grp = _vram_group_for_role(
            role,
            co_resident_small=self._co_resident_small,
            co_resident_fast=self._co_resident_fast,
        )
        ev = threading.Event()
        with self._cond:
            self._waiters[grp].append(ev)
            self._wake_next_locked()
        ev.wait()

    def release(self) -> None:
        with self._cond:
            self._active_count = max(0, self._active_count - 1)
            if self._active_count == 0:
                self._active_group = ""
            self._wake_next_locked()

    def __enter__(self) -> "_GpuRoleScheduler":
        return self

    @contextlib.contextmanager
    def slot(self, role: str):
        norm = _normalize_role_name(role)
        sub_sem: Optional[threading.Semaphore] = None
        if self._co_resident_fast and norm in FAST_CO_RESIDENT_ROLES:
            sub_sem = self._fast_ocr_sem if norm == "ocr_fast" else self._fast_slot2_sem
        if sub_sem is not None:
            sub_sem.acquire()
        try:
            self.acquire(role)
            try:
                yield
            finally:
                self.release()
        finally:
            if sub_sem is not None:
                sub_sem.release()


def create_handler_class(
    sup: SingleSlotGpuSupervisor,
    scheduler: _GpuRoleScheduler,
    api_key: str,
):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *msg_args: Any) -> None:
            return

        def _check_auth(self) -> bool:
            if not api_key:
                return True
            got = str(self.headers.get("X-API-Key") or "").strip()
            if got == api_key:
                return True
            auth = str(self.headers.get("Authorization") or "").strip()
            if auth.lower().startswith("bearer ") and auth[7:].strip() == api_key:
                return True
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b'{"ok":false,"error":"unauthorized"}')
            return False

        def _send_json(self, status_code: int, payload: Dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            path_only = self.path.split("?", 1)[0]
            if path_only == "/health":
                if not self._check_auth():
                    return
                self._send_json(200, sup.status_snapshot())
                return
            if path_only in ("/bank-ocr/v1/models", "/v1/bank-ocr/models"):
                if not self._check_auth():
                    return
                if not sup.bank_ocr_ready():
                    err = "bank_ocr_model_downloading" if sup.bank_ocr_downloading else "bank_ocr_model_missing"
                    self._send_json(503, {"ok": False, "error": err})
                    return
                model_id = Path(sup.args.bank_ocr_model).stem or "PaddleOCR-VL-1.6-GGUF"
                self._send_json(200, {
                    "object": "list",
                    "data": [{"id": model_id, "object": "model", "owned_by": "aah-gpu-worker"}],
                })
                return
            if path_only == "/v1/models":
                if not self._check_auth():
                    return
                items = []
                if sup.bank_ocr_ready():
                    items.append({"id": Path(sup.args.bank_ocr_model).stem or "PaddleOCR-VL-1.6-GGUF", "object": "model", "owned_by": "aah-gpu-worker", "role": "bank_ocr"})
                if Path(sup.args.lighton_model).is_file():
                    items.append({"id": Path(sup.args.lighton_model).stem, "object": "model", "owned_by": "aah-gpu-worker", "role": "ocr"})
                if sup.table_helper_ready():
                    items.append({"id": Path(sup.args.table_helper_model).stem, "object": "model", "owned_by": "aah-gpu-worker", "role": "table_helper"})
                if Path(sup.args.qwen_model).is_file():
                    items.append({"id": Path(sup.args.qwen_model).stem, "object": "model", "owned_by": "aah-gpu-worker", "role": "qwen"})
                if sup.ocr_fast_ready():
                    items.append({"id": Path(sup.args.lighton_model).stem + "-fast", "object": "model", "owned_by": "aah-gpu-worker", "role": "ocr_fast"})
                if sup.table_helper_fast_ready():
                    items.append({"id": sup._fast_tier_paths()["table_helper_fast_model"].stem, "object": "model", "owned_by": "aah-gpu-worker", "role": "table_helper_fast"})
                if sup.qwen_fast_ready():
                    items.append({"id": sup._fast_tier_paths()["qwen_fast_model"].stem, "object": "model", "owned_by": "aah-gpu-worker", "role": "qwen_fast"})
                self._send_json(200, {"object": "list", "data": items})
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
                if norm_r == "bank_ocr" and not sup.bank_ocr_ready():
                    self._send_json(503, {"ok": False, "role": norm_r, "downloading": bool(sup.bank_ocr_downloading), "error": "bank_ocr_model_not_ready"})
                    return
                if norm_r == "ocr_fast" and not sup.ocr_fast_ready():
                    self._send_json(503, {"ok": False, "role": norm_r, "downloading": bool(sup.fast_tier_downloading), "error": "ocr_fast_model_not_ready"})
                    return
                if norm_r == "table_helper_fast" and not sup.table_helper_fast_ready():
                    self._send_json(503, {"ok": False, "role": norm_r, "downloading": bool(sup.fast_tier_downloading), "error": "table_helper_fast_model_not_ready"})
                    return
                if norm_r == "qwen_fast" and not sup.qwen_fast_ready():
                    self._send_json(503, {"ok": False, "role": norm_r, "downloading": bool(sup.fast_tier_downloading), "error": "qwen_fast_model_not_ready"})
                    return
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
                    self._send_json(200, {"ok": True, "alreadyLoaded": True, "role": norm_r})
                else:
                    if not in_progress:
                        def _bg_warm(r_name: str = norm_r) -> None:
                            try:
                                with scheduler.slot(r_name):
                                    sup.ensure_role(r_name)
                            except Exception as wex:
                                print(f"[GPU Worker] Warmup '{r_name}' skipped/failed: {wex}", flush=True)

                        threading.Thread(target=_bg_warm, daemon=True, name=f"warmup-{norm_r}").start()
                    self._send_json(202, {"ok": True, "warming": True, "role": norm_r})
                return
            if path_only == "/v1/rapidocr/boxes":
                if not self._check_auth():
                    return
                if not _is_worker_rapid_ocr_available():
                    self._send_json(503, {"ok": False, "error": "rapidocr_not_installed"})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    req_json = json.loads(raw.decode("utf-8"))
                    b64 = str((req_json or {}).get("imageBase64") or "").strip()
                    if not b64:
                        self._send_json(400, {"ok": False, "error": "missing_imageBase64"})
                        return
                    img_bytes = base64.b64decode(b64)
                    known_up = bool((req_json or {}).get("knownUpright"))
                    max_dim = int((req_json or {}).get("maxDimLimit") or 1600)
                    res = _detect_worker_rapid_boxes_with_orient(
                        img_bytes,
                        known_upright=known_up,
                        max_dim_limit=max_dim,
                    )
                    self._send_json(200 if res.get("ok") else 400, res)
                except Exception as rex:
                    self._send_json(500, {"ok": False, "error": str(rex)})
                return
            is_bank_ocr_route = path_only in ("/bank-ocr/v1/chat/completions", "/v1/bank-ocr/chat/completions")
            if not is_bank_ocr_route and path_only != "/v1/chat/completions":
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
                explicit_role = req_json.pop("model_role", None)
                if is_bank_ocr_route:
                    role = "bank_ocr"
                elif explicit_role:
                    role = str(explicit_role)
                else:
                    model_hint = str(req_json.get("model") or "").strip().lower()
                    role = "bank_ocr" if ("paddleocr" in model_hint or "bank_ocr" in model_hint or "bank-ocr" in model_hint) else "ocr"
                norm_r = _normalize_role_name(role)
                if norm_r == "ocr_fast" and not sup.ocr_fast_ready():
                    self._send_json(503, {"ok": False, "role": norm_r, "downloading": bool(sup.fast_tier_downloading), "error": "ocr_fast_model_not_ready"})
                    return
                if norm_r == "table_helper_fast" and not sup.table_helper_fast_ready():
                    self._send_json(503, {"ok": False, "role": norm_r, "downloading": bool(sup.fast_tier_downloading), "error": "table_helper_fast_model_not_ready"})
                    return
                if norm_r == "qwen_fast" and not sup.qwen_fast_ready():
                    self._send_json(503, {"ok": False, "role": norm_r, "downloading": bool(sup.fast_tier_downloading), "error": "qwen_fast_model_not_ready"})
                    return
                with scheduler.slot(norm_r):
                    with sup.state_lock:
                        sup.busy_requests += 1
                        sup.role_in_flight[norm_r] = sup.role_in_flight.get(norm_r, 0) + 1
                    try:
                        port = sup.ensure_role(norm_r)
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
                            sup.role_in_flight[norm_r] = max(0, sup.role_in_flight.get(norm_r, 0) - 1)
                            now = time.monotonic()
                            sup.last_used = now
                            if norm_r in sup.loaded_slots:
                                sup.loaded_slots[norm_r]["last_used"] = now
                            sup.role_cond.notify_all()
            except Exception as ex:
                if headers_sent:
                    print(f"[GPU Worker] Client stream closed mid-response: {ex}", flush=True)
                    return
                try:
                    self._send_json(500, {"ok": False, "error": str(ex)})
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

    return Handler


def main() -> int:
    d = resolve_defaults()
    p = argparse.ArgumentParser(description="InvoiceVision-Child + AAH Bank OCR LAN Single-Slot GPU Worker")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8081)
    p.add_argument("--api-key", default=os.environ.get("AAH_GPU_WORKER_KEY", ""))
    p.add_argument("--llama-server", default=str(d["llama_server"]))
    p.add_argument("--lighton-model", default=str(d["lighton_model"]))
    p.add_argument("--lighton-mmproj", default=str(d["lighton_mmproj"]))
    p.add_argument("--lighton-mmproj-fast", default=str(d["lighton_mmproj_fast"]))
    p.add_argument("--qwen-model", default=str(d["qwen_model"]))
    p.add_argument("--qwen-mmproj", default=str(d["qwen_mmproj"]))
    p.add_argument("--qwen-fast-model", default=str(d["qwen_fast_model"]))
    p.add_argument("--qwen-fast-mmproj", default=str(d["qwen_fast_mmproj"]))
    p.add_argument("--table-helper-model", default=str(d["table_helper_model"]))
    p.add_argument("--table-helper-fast-model", default=str(d["table_helper_fast_model"]))
    p.add_argument("--table-helper-mmproj", default=str(d["table_helper_mmproj"]))
    p.add_argument("--bank-ocr-model", default=str(d["bank_ocr_model"]))
    p.add_argument("--bank-ocr-mmproj", default=str(d["bank_ocr_mmproj"]))
    p.add_argument("--ocr-ctx", type=int, default=0)
    p.add_argument("--ocr-parallel", type=int, default=0)
    p.add_argument("--qwen-ctx", type=int, default=0)
    p.add_argument("--table-helper-ctx", type=int, default=12288)
    p.add_argument("--bank-ocr-ctx", type=int, default=0)
    p.add_argument("--bank-ocr-parallel", type=int, default=0)
    p.add_argument("--ocr-ngl", type=int, default=99)
    p.add_argument("--qwen-ngl", type=int, default=99)
    p.add_argument("--table-helper-ngl", type=int, default=99)
    p.add_argument("--bank-ocr-ngl", type=int, default=99)
    p.add_argument("--auto-download-table-helper", dest="auto_download_table_helper", action="store_true", default=True)
    p.add_argument("--no-auto-download-table-helper", dest="auto_download_table_helper", action="store_false")
    p.add_argument("--auto-download-bank-ocr", dest="auto_download_bank_ocr", action="store_true", default=True)
    p.add_argument("--no-auto-download-bank-ocr", dest="auto_download_bank_ocr", action="store_false")
    p.add_argument("--auto-download-fast-tier", dest="auto_download_fast_tier", action="store_true", default=True)
    p.add_argument("--no-auto-download-fast-tier", dest="auto_download_fast_tier", action="store_false")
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
    scheduler = _GpuRoleScheduler(
        initial_group="small",
        max_group_streak=6,
        bank_ocr_parallel=sup.bank_ocr_parallel_slots,
        ocr_parallel=sup.ocr_parallel_slots,
        co_resident_small=sup.co_residency_enabled,
        co_resident_fast=sup.fast_co_residency_enabled,
        fast_max_slots=sup.fast_max_resident_slots,
    )
    sup.scheduler = scheduler
    sup.refresh_live_vram()

    def _idle_reaper() -> None:
        while not stop_ev.wait(5.0):
            sup.maybe_unload_idle(args.idle_unload_sec)
            sup.refresh_live_vram()

    threading.Thread(target=_idle_reaper, daemon=True).start()
    Handler = create_handler_class(sup, scheduler, api_key)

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
    print(f"[GPU Worker] Listening on http://{args.host}:{args.port} (unified InvoiceVision + BankOCR GPU mode, idle unload={args.idle_unload_sec}s)", flush=True)
    print(f"[GPU Worker] OCR model  : {args.lighton_model} (parallelSlots={sup.ocr_parallel_slots}, ctx={sup._resolve_ocr_ctx()})", flush=True)
    print(f"[GPU Worker] Qwen model : {args.qwen_model} (ctx={sup._resolve_qwen_ctx()}, loadModeArgs={sup._resolve_no_mmap_args()})", flush=True)
    print(f"[GPU Worker] TableHelper: {args.table_helper_model}", flush=True)
    print(f"[GPU Worker] Bank OCR   : {args.bank_ocr_model} (parallelSlots={sup.bank_ocr_parallel_slots}, ctx={sup._resolve_bank_ocr_ctx()})", flush=True)
    sup.start_table_helper_download_bg(stop_ev)
    sup.start_bank_ocr_download_bg(stop_ev)
    sup.start_fast_tier_download_bg(stop_ev)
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
