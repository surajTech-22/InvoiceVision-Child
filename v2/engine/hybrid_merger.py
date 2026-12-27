from __future__ import annotations

import base64
import ctypes
import difflib
import json
import os
import re
import socket
import subprocess
import threading
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from table_verifier import verify_and_repair_table_html


def _attach_kill_on_close_job(pid: int) -> Optional[int]:
    """Attach a Windows Job Object with KILL_ON_JOB_CLOSE so child llama-server dies if parent exits/crashes."""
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
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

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
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        k32.SetInformationJobObject(h_job, 9, ctypes.byref(info), ctypes.sizeof(info))
        h_proc = k32.OpenProcess(0x1F0FFF, False, int(pid))
        if h_proc:
            k32.AssignProcessToJobObject(h_job, h_proc)
            k32.CloseHandle(h_proc)
        return int(h_job)
    except Exception:
        return None

import requests
import cv2
from gst_math import (
    _party_similarity,
    audit_invoice_math,
    clean_party_name_candidate,
    enforce_post_extraction_ground_rules,
    independent_cross_verify_invoice,
    is_suspicious_party_name,
    is_valid_gstin,
    repair_gstin,
    round2,
)
from gst_parser import (
    _clean_party_name,
    clean_num,
    extract_amount_in_words,
    normalize_canonical_dict,
    normalize_date,
    parse_document_text_to_canonical,
)
from preprocess import crop_footer_strip, crop_header_strip, crop_table_region, resize_max_side
from supplier_memory import apply_supplier_memory, build_few_shot_prompt_hint

QWEN_INVOICE_JSON_PROMPT = """Extract all fields from this Indian GST Tax Invoice accurately as a single valid JSON object ONLY (no markdown explanation).
Use exact numbers printed on the bill (do not guess). If Taxable per line is omitted, capture gross/discount/cgst/sgst/lineTotal accurately.
IMPORTANT DATE RULE: Indian GST invoices ALWAYS print dates in DD/MM/YYYY (day first, month second, e.g. 05/08/2026 or 5-8-2026 means 5 August 2026 -> "2026-08-05", NEVER US MM/DD/YYYY).
Schema:
{
  "seller": {"name": "...", "gstin": "15-char GSTIN"},
  "buyer": {"name": "...", "gstin": "15-char GSTIN"},
  "documentType": "Tax Invoice",
  "placeOfSupply": "...",
  "invoiceNumber": "...",
  "invoiceDate": "YYYY-MM-DD (convert printed DD/MM/YYYY to YYYY-MM-DD without swapping day and month)",
  "taxableTotal": 0.0,
  "cgstTotal": 0.0,
  "sgstTotal": 0.0,
  "igstTotal": 0.0,
  "creditNoteTotal": 0.0,
  "roundOff": 0.0,
  "invoiceTotal": 0.0,
  "rows": [
    {
      "description": "...",
      "hsnSac": "...",
      "quantity": 0.0,
      "unit": "",
      "rate": 0.0,
      "discount": 0.0,
      "taxable": 0.0,
      "gstRate": 0.0,
      "cgst": 0.0,
      "sgst": 0.0,
      "igst": 0.0,
      "lineTotal": 0.0
    }
  ]
}"""


QWEN_INVOICE_JSON_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "required": [
        "seller", "buyer", "documentType", "placeOfSupply", "invoiceNumber", "invoiceDate",
        "taxableTotal", "cgstTotal", "sgstTotal", "igstTotal", "creditNoteTotal", "roundOff", "invoiceTotal", "rows"
    ],
    "properties": {
        "seller": {
            "type": "object",
            "required": ["name", "gstin"],
            "properties": {"name": {"type": "string"}, "gstin": {"type": "string"}},
        },
        "buyer": {
            "type": "object",
            "required": ["name", "gstin"],
            "properties": {"name": {"type": "string"}, "gstin": {"type": "string"}},
        },
        "documentType": {"type": "string"},
        "placeOfSupply": {"type": "string"},
        "invoiceNumber": {"type": "string"},
        "invoiceDate": {"type": "string"},
        "taxableTotal": {"type": "number"},
        "cgstTotal": {"type": "number"},
        "sgstTotal": {"type": "number"},
        "igstTotal": {"type": "number"},
        "creditNoteTotal": {"type": "number"},
        "roundOff": {"type": "number"},
        "invoiceTotal": {"type": "number"},
        "rows": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["description", "hsnSac", "quantity", "unit", "rate", "discount", "taxable", "gstRate", "cgst", "sgst", "igst", "lineTotal"],
                "properties": {
                    "description": {"type": "string"},
                    "hsnSac": {"type": "string"},
                    "quantity": {"type": "number"},
                    "unit": {"type": "string"},
                    "rate": {"type": "number"},
                    "discount": {"type": "number"},
                    "taxable": {"type": "number"},
                    "gstRate": {"type": "number"},
                    "cgst": {"type": "number"},
                    "sgst": {"type": "number"},
                    "igst": {"type": "number"},
                    "lineTotal": {"type": "number"},
                },
            },
        },
    },
}


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


_MONTH_SHORT_NAMES = {
    1: "jan", 2: "feb", 3: "mar", 4: "apr", 5: "may", 6: "jun",
    7: "jul", 8: "aug", 9: "sep", 10: "oct", 11: "nov", 12: "dec",
}


def _is_date_grounded_in_text(iso_date: str, raw_text: str) -> bool:
    """Verify an AI-proposed YYYY-MM-DD invoiceDate actually appears in the LightOnOCR source text (not Qwen JSON)."""
    dt_s = str(iso_date or "").strip()
    if not dt_s or len(dt_s) != 10 or dt_s[4] != "-" or dt_s[7] != "-":
        return False
    src = str(raw_text or "")
    for sep in ("===== QWEN3-VL-4B", "===== PHONE ML KIT"):
        idx = src.find(sep)
        if idx >= 0:
            src = src[:idx]
    if not src.strip():
        return False
    try:
        from datetime import datetime as _dt_cls2

        y, m, d = int(dt_s[:4]), int(dt_s[5:7]), int(dt_s[8:10])
        if not (2017 <= y <= max(_dt_cls2.now().year, 2026) + 2) or not (1 <= m <= 12) or not (1 <= d <= 31):
            return False
        y2 = f"{y % 100:02d}"
        mon_abbr = ["", "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"][m]
        raw_low = src.lower()
        pats = (
            f"{y:04d}-{m:02d}-{d:02d}",
            f"{d:02d}/{m:02d}/{y:04d}",
            f"{d:02d}-{m:02d}-{y:04d}",
            f"{d:02d}.{m:02d}.{y:04d}",
            f"{d}/{m}/{y:04d}",
            f"{d}-{m}-{y:04d}",
            f"{d}.{m}.{y:04d}",
            f"{d:02d}/{m:02d}/{y2}",
            f"{d:02d}-{m:02d}-{y2}",
            f"{d:02d}.{m:02d}.{y2}",
            f"{d}/{m}/{y2}",
            f"{d}-{m}-{y2}",
            f"{d:02d}-{mon_abbr}-{y:04d}",
            f"{d:02d}/{mon_abbr}/{y:04d}",
            f"{d}-{mon_abbr}-{y:04d}",
            f"{d}/{mon_abbr}/{y:04d}",
            f"{d:02d} {mon_abbr} {y:04d}",
            f"{d} {mon_abbr} {y:04d}",
            f"{d:02d}-{mon_abbr}-{y2}",
            f"{d}-{mon_abbr}-{y2}",
            f"{d:02d} {mon_abbr} {y2}",
        )
        return any(p in raw_low for p in pats)
    except Exception:
        return False


def _is_sparse_continuation_html(raw_text: str, canon: Optional[Dict[str, Any]] = None) -> bool:
    """Detect date-less continuation Page 2+ scans where vision LLMs tend to hallucinate a date."""
    src = str(raw_text or "")
    for sep in ("===== QWEN3-VL-4B", "===== PHONE ML KIT"):
        idx = src.find(sep)
        if idx >= 0:
            src = src[:idx]
    if not src.strip():
        return False
    # If an explicit invoice/bill date label is printed in LightOnOCR text, it's NOT a date-less continuation page.
    if re.search(r"\b(?:invoice|bill)\s*date\b|\bdated\s*[:\-]", src, re.IGNORECASE):
        return False
    if re.search(r"\b(?:page\s*)?[2-9]\s*(?:of|/)\s*[2-9]\b", src, re.IGNORECASE):
        return True
    m_sl = re.search(r"<tbody[^>]*>\s*<tr[^>]*>\s*<td[^>]*>\s*(\d{1,3})\s*\.?\s*</td>", src, re.IGNORECASE)
    if m_sl and 2 <= int(m_sl.group(1)) <= 500:
        return True
    rows = list((canon or {}).get("rows") or [])
    s_gstin = str(((canon or {}).get("seller") or {}).get("gstin") or "").strip()
    if len(rows) <= 1 and not s_gstin:
        return True
    # Sparse Page 2 with no printed Seller GSTIN in raw text and no Date label
    if not re.search(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][0-9A-Z]Z[0-9A-Z]\b", src) and not re.search(r"\bdate\s*[:\-]", src, re.IGNORECASE):
        return True
    return False


def _guard_indian_ddmm_date(cand_date: str, raw_text: str) -> str:
    """Prevent LLM US MM/DD/YYYY day-month swaps against printed Indian DD/MM/YYYY dates."""
    iso = normalize_date(str(cand_date or "").strip())
    if not iso or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", iso) or not str(raw_text or "").strip():
        return iso
    y_s, m_s, d_s = iso.split("-")
    y, mo, d = int(y_s), int(m_s), int(d_s)
    if not (1 <= mo <= 12 and 1 <= d <= 12) or mo == d:
        return iso
    yr_pat = rf"(?:{y:04d}|{y % 100:02d})"
    # Exact Indian DD/MM match for cand_iso (day=d, month=mo)
    exact_num_re = re.compile(rf"(?<!\d)0?{d}[./-]0?{mo}[./-]{yr_pat}(?!\d)")
    exact_mon = _MONTH_SHORT_NAMES[mo]
    exact_txt_re = re.compile(rf"(?<!\d)0?{d}[-\s/]+{exact_mon}[a-z]*[-\s/]+{yr_pat}\b", re.IGNORECASE)
    if exact_num_re.search(raw_text) or exact_txt_re.search(raw_text):
        return iso
    # Swapped check: raw_text explicitly prints DD=mo, MM=d (e.g. "05-08-2026" when LLM returned "2026-05-08")
    swapped_num_re = re.compile(rf"(?<!\d)0?{mo}[./-]0?{d}[./-]{yr_pat}(?!\d)")
    swapped_mon = _MONTH_SHORT_NAMES[d]
    swapped_txt_re = re.compile(rf"(?<!\d)0?{mo}[-\s/]+{swapped_mon}[a-z]*[-\s/]+{yr_pat}\b", re.IGNORECASE)
    if swapped_num_re.search(raw_text) or swapped_txt_re.search(raw_text):
        return f"{y:04d}-{d:02d}-{mo:02d}"
    return iso


def img_to_data_url(image_path: str) -> str:
    p = Path(image_path)
    ext = p.suffix.lower().lstrip(".")
    raw_bytes = p.read_bytes()
    # v2.10.53: Convert large lossless PNG payloads (>500 KB, typically 3.5-4.4 MB for 1800px P2 scans)
    # in-memory to crisp 4:4:4 JPEG (quality=92, ~450-550 KB) -> 7x smaller LAN transfer & faster
    # stb_image decode in llama-server with zero chroma blur on fine digits/stamps.
    if ext == "png" and len(raw_bytes) > 512_000:
        try:
            import io
            from PIL import Image

            with Image.open(io.BytesIO(raw_bytes)) as im:
                buf = io.BytesIO()
                im.convert("RGB").save(buf, format="JPEG", quality=92, subsampling=0)
                jpg_bytes = buf.getvalue()
                if 0 < len(jpg_bytes) < len(raw_bytes):
                    return f"data:image/jpeg;base64,{base64.b64encode(jpg_bytes).decode('ascii')}"
        except Exception:
            pass
    mime = "image/png" if ext == "png" else "image/jpeg"
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    return f"data:{mime};base64,{b64}"


_REMOTE_GPU_NEGATIVE_CACHE: Dict[str, float] = {}
_REMOTE_GPU_HEALTH_CACHE: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
_REMOTE_GPU_CACHE_LOCK = threading.Lock() if "threading" in globals() else None
_ORIG_REQUESTS_GET = requests.get
_ORIG_REQUESTS_POST = requests.post
_REMOTE_HTTP_SESSION: Optional[requests.Session] = None
_REMOTE_HTTP_SESSION_LOCK = threading.Lock()
_HEALTH_CONN_RETRY_CAP_SEC = 2.0


def _get_remote_http_session() -> requests.Session:
    """Shared connection-pooled requests.Session for LAN GPU /health probes and inference calls."""
    global _REMOTE_HTTP_SESSION
    if _REMOTE_HTTP_SESSION is None:
        with _REMOTE_HTTP_SESSION_LOCK:
            if _REMOTE_HTTP_SESSION is None:
                sess = requests.Session()
                adapter = requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=32)
                sess.mount("http://", adapter)
                sess.mount("https://", adapter)
                _REMOTE_HTTP_SESSION = sess
    return _REMOTE_HTTP_SESSION


def _http_get(url: str, **kwargs: Any):
    if requests.get is not _ORIG_REQUESTS_GET:
        return requests.get(url, **kwargs)
    return _get_remote_http_session().get(url, **kwargs)


def _http_post(url: str, **kwargs: Any):
    if requests.post is not _ORIG_REQUESTS_POST:
        return requests.post(url, **kwargs)
    return _get_remote_http_session().post(url, **kwargs)


def _get_gpu_cache_lock():
    global _REMOTE_GPU_CACHE_LOCK
    if _REMOTE_GPU_CACHE_LOCK is None:
        import threading as _th
        _REMOTE_GPU_CACHE_LOCK = _th.Lock()
    return _REMOTE_GPU_CACHE_LOCK


def mark_remote_gpu_unhealthy(url: str, cooldown_sec: float = 3.0) -> None:
    clean = str(url or "").strip().rstrip("/")
    if not clean:
        return
    now = time.monotonic()
    with _get_gpu_cache_lock():
        for k in [ck for ck in _REMOTE_GPU_HEALTH_CACHE.keys() if ck[1] == clean]:
            _REMOTE_GPU_HEALTH_CACHE.pop(k, None)
        _REMOTE_GPU_NEGATIVE_CACHE[clean] = now + max(1.0, float(cooldown_sec))


def clear_remote_gpu_caches() -> None:
    with _get_gpu_cache_lock():
        _REMOTE_GPU_HEALTH_CACHE.clear()
        _REMOTE_GPU_NEGATIVE_CACHE.clear()


def _is_loopback_url(url: str) -> bool:
    from urllib.parse import urlparse
    try:
        h = str(urlparse(url).hostname or "").strip().lower()
        return h in ("127.0.0.1", "localhost", "::1")
    except Exception:
        return False


def _score_gpu_node_for_role(
    node: Dict[str, Any],
    role: str = "ocr",
    all_online_nodes: Optional[List[Dict[str, Any]]] = None,
) -> float:
    """Deterministic multi-GPU capability + live load + role-affinity scorer.

    Higher score wins:
    - Higher VRAM / co-resident GPUs automatically outrank smaller GPUs.
    - When 2+ GPUs are online, heavy 'qwen' routes to the highest-VRAM GPU while
      a secondary GPU stays warm on 'ocr' (avoiding LightOnOCR <-> Qwen VRAM swaps).
    - Across multiple OCR-capable GPUs, requests balance to the least-loaded GPU with free slots.
    """
    h = node.get("health") if isinstance(node.get("health"), dict) else {}
    vram = float(h.get("vramGb") or 0.0)
    ocr_slots = max(1, int(h.get("ocrParallelSlots") or 1))
    co_res = bool(h.get("coResidencyEnabled"))
    busy = max(0, int(h.get("busyRequests") or 0))
    q_depth = max(0, int(h.get("queueDepth") or 0))
    active_r = str(h.get("activeRole") or "").strip().lower()
    target_r = str(h.get("targetRole") or "").strip().lower()
    swapping = bool(h.get("swapping"))
    is_local = bool(node.get("isLocal")) or _is_loopback_url(str(node.get("url") or ""))
    role_norm = str(role or "ocr").strip().lower()

    base_tier = (vram * 12.0) + (25.0 if co_res else 0.0) + (ocr_slots * 6.0) + (15.0 if is_local else 0.0)
    online_cnt = len(all_online_nodes or [])

    if role_norm in ("qwen", "vision", "text"):
        qwen_ready = h.get("qwenModelReady", True)
        if qwen_ready is False:
            return -1000.0
        score = base_tier + (vram * 8.0)
        if active_r == "qwen":
            score += 35.0
        elif target_r == "qwen":
            score += 20.0
        elif active_r == "bank_ocr":
            score -= 60.0
        score -= (busy * 45.0) + (q_depth * 30.0)
        if swapping and target_r != "qwen":
            score -= 30.0
        return round(score, 2)

    if role_norm in ("table_helper", "table-helper", "table", "glm_ocr"):
        if not bool(h.get("tableHelperReady", False)):
            return -1000.0
        score = base_tier + (65.0 if co_res else -20.0)
        if active_r in ("table_helper", "ocr") and co_res:
            score += 30.0
        elif active_r in ("qwen", "bank_ocr") or target_r in ("qwen", "bank_ocr"):
            score -= 85.0
        score -= (busy * 35.0) + (q_depth * 25.0)
        return round(score, 2)

    # Default: role == "ocr" (LightOnOCR-2-1B)
    if h.get("ocrModelReady", True) is False:
        return -1000.0
    score = base_tier
    in_heavy = active_r in ("qwen", "bank_ocr") or target_r in ("qwen", "bank_ocr")
    free_slots = max(0, ocr_slots - busy)
    if in_heavy:
        # Strongly avoid interrupting/queuing behind a GPU executing Qwen/BankOCR when another GPU exists!
        score -= 120.0 if busy > 0 else 70.0
    elif active_r == "ocr":
        score += 50.0 if free_slots > 0 else 15.0
    elif active_r == "" and busy == 0:
        score += 22.0
    if swapping and target_r != "ocr":
        score -= 40.0
    # Load-balance across multiple GPUs by penalizing busy requests & queued waiters
    score -= (busy * 18.0) + (q_depth * 20.0)
    # Slight saturation penalty when all slots on this node are full so overflow spills to next GPU
    if free_slots == 0 and online_cnt > 1:
        score -= 35.0
    return round(score, 2)


def _persist_remote_gpu_node_url(cfg_path: Optional[Path], old_url: str, new_url: str, host_name: str = "") -> None:
    if cfg_path is None:
        return
    try:
        cur: Dict[str, Any] = {}
        if cfg_path.is_file():
            loaded = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                cur = loaded
        changed = False
        clean_old = str(old_url or "").strip().rstrip("/")
        clean_new = str(new_url or "").strip().rstrip("/")
        clean_host = str(host_name or "").strip()
        if clean_new and str(cur.get("url") or "").strip().rstrip("/") == clean_old and clean_old != clean_new:
            cur["url"] = clean_new
            changed = True
        if clean_host and str(cur.get("url") or "").strip().rstrip("/") == clean_new and str(cur.get("hostName") or "").strip() != clean_host:
            cur["hostName"] = clean_host
            changed = True
        nodes = cur.get("nodes")
        if isinstance(nodes, list):
            for nd in nodes:
                if not isinstance(nd, dict):
                    continue
                nd_u = str(nd.get("url") or "").strip().rstrip("/")
                if nd_u == clean_old:
                    if clean_new and nd_u != clean_new:
                        nd["url"] = clean_new
                        changed = True
                    if clean_host and str(nd.get("hostName") or "").strip() != clean_host:
                        nd["hostName"] = clean_host
                        changed = True
        if not changed:
            return
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cfg_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cur, indent=2), encoding="utf-8")
        os.replace(tmp, cfg_path)
    except Exception:
        pass


def _resolve_ipv4_for_host(host: str) -> Optional[str]:
    """Resolve a LAN hostname strictly to an IPv4 address (skipping Windows IPv6 link-local records)."""
    import ipaddress
    import socket

    h = str(host or "").strip().strip("[]")
    if not h:
        return None
    try:
        ip = ipaddress.ip_address(h)
        return str(ip) if ip.version == 4 else None
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(h, None, socket.AF_INET, socket.SOCK_STREAM)
        ips = [str(info[4][0]) for info in infos if info and len(info) >= 5 and info[4]]
        for ip_s in ips:
            if not ip_s.startswith("127."):
                return ip_s
        return ips[0] if ips else None
    except Exception:
        return None


def _build_ipv4_url_for_host(base_url: str, ipv4: str) -> str:
    from urllib.parse import urlparse

    parsed = urlparse(base_url)
    scheme = parsed.scheme or "http"
    port = parsed.port
    return f"{scheme}://{ipv4}:{port}" if port else f"{scheme}://{ipv4}"


def _persist_remote_gpu_config(cfg_path: Optional[Path], url: str, host_name: str = "") -> None:
    if cfg_path is None:
        return
    try:
        cur: Dict[str, Any] = {}
        if cfg_path.is_file():
            loaded = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                cur = loaded
        changed = False
        clean_url = str(url or "").strip().rstrip("/")
        if clean_url and str(cur.get("url") or "").strip().rstrip("/") != clean_url:
            cur["url"] = clean_url
            changed = True
        clean_host = str(host_name or "").strip()
        if clean_host and str(cur.get("hostName") or "").strip() != clean_host:
            cur["hostName"] = clean_host
            changed = True
        if not changed:
            return
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cfg_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cur, indent=2), encoding="utf-8")
        os.replace(tmp, cfg_path)
    except Exception:
        pass


def get_remote_gpu_pool(cache_dir: Optional[Path] = None, *, force_refresh: bool = False) -> List[Dict[str, Any]]:
    """Discover & health-probe ALL configured LAN + local GPU workers in parallel.

    Supports:
    - Multi-GPU `nodes: [...]` array AND legacy single `url` inside `remote_gpu.json`
    - `AAH_REMOTE_GPU_URLS` (comma-separated) and `AAH_REMOTE_GPU_URL` environment variables
    - Automatic local GPU worker detection on `http://127.0.0.1:8081` (unless explicitly disabled)
    - Short 2.0s health cache + DHCP IPv4 auto-heal per node
    """
    from concurrent.futures import ThreadPoolExecutor
    from urllib.parse import urlparse

    raw_entries: List[Dict[str, Any]] = []
    cfg_path: Optional[Path] = None
    explicitly_disabled = False
    auto_detect_local_flag = os.environ.get("AAH_AUTO_DETECT_LOCAL_GPU", "") == "1"
    default_timeout_h = 2.0

    env_urls_raw = str(os.environ.get("AAH_REMOTE_GPU_URLS") or "").strip()
    env_url = str(os.environ.get("AAH_REMOTE_GPU_URL") or "").strip()
    env_key = str(os.environ.get("AAH_REMOTE_GPU_KEY") or "").strip()
    if env_urls_raw:
        for part in env_urls_raw.split(","):
            u = part.strip().rstrip("/")
            if u.startswith(("http://", "https://")):
                raw_entries.append({"enabled": True, "url": u, "apiKey": env_key, "healthTimeoutSec": 1.5})
    if env_url:
        u = env_url.rstrip("/")
        if u.startswith(("http://", "https://")):
            raw_entries.append({"enabled": True, "url": u, "apiKey": env_key, "healthTimeoutSec": 1.5})

    if not raw_entries:
        local_app = os.environ.get("LOCALAPPDATA") or ""
        candidates = [
            Path(local_app) / "InvoiceVisionChild" / "remote_gpu.json" if local_app else None,
            cache_dir.parent / "remote_gpu.json" if cache_dir else None,
            cache_dir / "remote_gpu.json" if cache_dir else None,
        ]
        for cp in candidates:
            if cp is None or not cp.is_file():
                continue
            try:
                raw_cfg = json.loads(cp.read_text(encoding="utf-8-sig"))
                if not isinstance(raw_cfg, dict):
                    continue
                if raw_cfg.get("enabled") is False:
                    explicitly_disabled = True
                    break
                cfg_path = cp
                if raw_cfg.get("autoDetectLocalGpu") is True or isinstance(raw_cfg.get("nodes"), list):
                    auto_detect_local_flag = True
                default_timeout_h = min(6.0, max(3.5, float(raw_cfg.get("healthTimeoutSec") or 3.5)))
                top_key = str(raw_cfg.get("apiKey") or "").strip()
                nodes_list = raw_cfg.get("nodes")
                if isinstance(nodes_list, list):
                    for nd in nodes_list:
                        if not isinstance(nd, dict):
                            continue
                        if nd.get("enabled") is False:
                            continue
                        nu = str(nd.get("url") or "").strip().rstrip("/")
                        if nu.startswith(("http://", "https://")):
                            raw_entries.append({
                                "enabled": True,
                                "url": nu,
                                "apiKey": str(nd.get("apiKey") or top_key).strip(),
                                "hostName": str(nd.get("hostName") or "").strip(),
                                "healthTimeoutSec": float(nd.get("healthTimeoutSec") or default_timeout_h),
                                "isLocal": bool(nd.get("isLocal")) or _is_loopback_url(nu),
                            })
                top_u = str(raw_cfg.get("url") or "").strip().rstrip("/")
                if raw_cfg.get("enabled") and top_u.startswith(("http://", "https://")):
                    raw_entries.append({
                        "enabled": True,
                        "url": top_u,
                        "apiKey": top_key,
                        "hostName": str(raw_cfg.get("hostName") or "").strip(),
                        "healthTimeoutSec": default_timeout_h,
                        "isLocal": _is_loopback_url(top_u),
                    })
                if raw_entries:
                    break
            except Exception:
                continue

    if explicitly_disabled:
        return []

    # Auto-detect local GPU worker on 127.0.0.1:8081 when pool/multi-GPU mode is active & not already listed
    if (
        auto_detect_local_flag
        and os.environ.get("AAH_DISABLE_LOCAL_GPU_AUTODETECT", "") != "1"
        and not any(_is_loopback_url(str(e.get("url") or "")) for e in raw_entries)
    ):
        raw_entries.append({
            "enabled": True,
            "url": "http://127.0.0.1:8081",
            "apiKey": str((raw_entries[0].get("apiKey") if raw_entries else "") or ""),
            "hostName": "",
            "healthTimeoutSec": 0.45,
            "isLocal": True,
            "autoLocalProbe": True,
        })

    if not raw_entries:
        return []

    # Deduplicate by normalized URL
    deduped: List[Dict[str, Any]] = []
    seen_urls: set[str] = set()
    for ent in raw_entries:
        u_key = str(ent.get("url") or "").strip().rstrip("/").lower()
        if not u_key or u_key in seen_urls:
            continue
        seen_urls.add(u_key)
        deduped.append(ent)

    now = time.monotonic()

    cfg_scope = str(cfg_path.resolve()) if cfg_path is not None else "env"

    def _probe_single_entry(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        url = str(entry.get("url") or "").strip().rstrip("/")
        api_key = str(entry.get("apiKey") or "").strip()
        saved_host = str(entry.get("hostName") or "").strip()
        is_auto_local = bool(entry.get("autoLocalProbe"))
        timeout_h = 0.45 if is_auto_local else min(6.0, max(3.5, float(entry.get("healthTimeoutSec") or 3.5)))

        with _get_gpu_cache_lock():
            if not force_refresh:
                dead_until = _REMOTE_GPU_NEGATIVE_CACHE.get(url, 0.0)
                if dead_until > now:
                    return None
                cached_item = _REMOTE_GPU_HEALTH_CACHE.get((cfg_scope, url))
                if cached_item is not None and (now - cached_item[0]) <= 2.0:
                    return dict(cached_item[1])

        hdrs = {"X-API-Key": api_key} if api_key else {}

        def _probe_url(target_url: str, attempts: int = 2, max_fast_refused: int = 6) -> Optional[Dict[str, Any]]:
            att = 0
            max_att = 1 if is_auto_local else max(1, int(attempts))
            retry_deadline = time.monotonic() + _HEALTH_CONN_RETRY_CAP_SEC
            while att < max_att:
                t0 = time.monotonic()
                try:
                    resp = _http_get(f"{target_url}/health", headers=hdrs, timeout=timeout_h)
                    if resp.status_code == 200:
                        try:
                            hdata = resp.json()
                        except Exception:
                            hdata = {}
                        return hdata if isinstance(hdata, dict) else {}
                except requests.exceptions.ConnectionError:
                    elapsed = time.monotonic() - t0
                    # Fast ConnectionRefused (<0.65s) means LAN GPU host is up & restarting; retry cleanly within <=2.0s cap.
                    if not is_auto_local and elapsed < 0.65 and max_att < max_fast_refused:
                        max_att = max_fast_refused
                    att += 1
                    remaining = retry_deadline - time.monotonic()
                    if att < max_att and remaining > 0.0:
                        time.sleep(min(0.35, remaining))
                        continue
                    break
                except Exception:
                    pass
                att += 1
                remaining = retry_deadline - time.monotonic()
                if att < max_att and remaining > 0.0:
                    time.sleep(min(0.35, remaining))
                else:
                    break
            return None

        parsed_orig = urlparse(url)
        orig_host = str(parsed_orig.hostname or "").strip()
        probe_primary_url = url
        if orig_host and not is_auto_local:
            resolved_orig_v4 = _resolve_ipv4_for_host(orig_host)
            if resolved_orig_v4 and resolved_orig_v4 != orig_host:
                probe_primary_url = _build_ipv4_url_for_host(url, resolved_orig_v4)

        hdata = _probe_url(probe_primary_url, attempts=1 if is_auto_local else 2)
        if hdata is not None:
            reported_host = str(hdata.get("hostName") or saved_host or "").strip()
            if cfg_path is not None and reported_host and not is_auto_local:
                _persist_remote_gpu_node_url(cfg_path, url, probe_primary_url, reported_host)
            cfg_out = dict(entry)
            cfg_out["url"] = probe_primary_url
            cfg_out["apiKey"] = api_key
            cfg_out["isLocal"] = bool(entry.get("isLocal")) or _is_loopback_url(probe_primary_url)
            if reported_host:
                cfg_out["hostName"] = reported_host
            cfg_out["health"] = hdata
            with _get_gpu_cache_lock():
                _REMOTE_GPU_NEGATIVE_CACHE.pop(url, None)
                _REMOTE_GPU_NEGATIVE_CACHE.pop(probe_primary_url, None)
                _REMOTE_GPU_HEALTH_CACHE[(cfg_scope, url)] = (time.monotonic(), dict(cfg_out))
                _REMOTE_GPU_HEALTH_CACHE[(cfg_scope, probe_primary_url)] = (time.monotonic(), dict(cfg_out))
            return cfg_out

        # DHCP auto-heal for non-local nodes
        if saved_host and not is_auto_local:
            healed_v4 = _resolve_ipv4_for_host(saved_host)
            if healed_v4 and healed_v4 != orig_host:
                healed_url = _build_ipv4_url_for_host(url, healed_v4)
                healed_health = _probe_url(healed_url, attempts=2)
                if healed_health is not None:
                    reported_host = str(healed_health.get("hostName") or saved_host).strip()
                    if cfg_path is not None:
                        _persist_remote_gpu_node_url(cfg_path, url, healed_url, reported_host)
                    cfg_out = dict(entry)
                    cfg_out["url"] = healed_url
                    cfg_out["apiKey"] = api_key
                    cfg_out["isLocal"] = _is_loopback_url(healed_url)
                    cfg_out["hostName"] = reported_host
                    cfg_out["health"] = healed_health
                    with _get_gpu_cache_lock():
                        _REMOTE_GPU_NEGATIVE_CACHE.pop(url, None)
                        _REMOTE_GPU_NEGATIVE_CACHE.pop(healed_url, None)
                        _REMOTE_GPU_HEALTH_CACHE[(cfg_scope, url)] = (time.monotonic(), dict(cfg_out))
                        _REMOTE_GPU_HEALTH_CACHE[(cfg_scope, healed_url)] = (time.monotonic(), dict(cfg_out))
                    return cfg_out

        with _get_gpu_cache_lock():
            _REMOTE_GPU_HEALTH_CACHE.pop((cfg_scope, url), None)
            _REMOTE_GPU_NEGATIVE_CACHE[url] = time.monotonic() + (30.0 if is_auto_local else 3.0)
        return None

    online: List[Dict[str, Any]] = []
    if len(deduped) == 1:
        r0 = _probe_single_entry(deduped[0])
        if r0 is not None:
            online.append(r0)
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(deduped)), thread_name_prefix="GpuPoolProbe") as ex:
            for res in ex.map(_probe_single_entry, deduped):
                if res is not None:
                    online.append(res)

    # Deduplicate by final resolved URL (in case localhost and LAN IP pointed to the same host)
    by_final: Dict[str, Dict[str, Any]] = {}
    for nd in online:
        fu = str(nd.get("url") or "").strip().rstrip("/").lower()
        if not fu:
            continue
        if fu not in by_final or nd.get("isLocal"):
            by_final[fu] = nd
    result = list(by_final.values())
    result.sort(key=lambda n: _score_gpu_node_for_role(n, "ocr", result), reverse=True)
    return result


def select_best_gpu_for_role(
    role: str = "ocr",
    cache_dir: Optional[Path] = None,
    *,
    exclude_urls: Optional[set[str]] = None,
    force_refresh: bool = False,
) -> Optional[Dict[str, Any]]:
    """Select the highest-ranked available GPU node from the live pool for the given role ('ocr', 'qwen', 'table_helper')."""
    pool = get_remote_gpu_pool(cache_dir, force_refresh=force_refresh)
    if not pool:
        return None
    excl = {str(u or "").strip().rstrip("/").lower() for u in (exclude_urls or set()) if str(u or "").strip()}
    candidates = [n for n in pool if str(n.get("url") or "").strip().rstrip("/").lower() not in excl]
    if not candidates:
        return None

    scored = [(_score_gpu_node_for_role(n, role, candidates), n) for n in candidates]
    scored.sort(key=lambda pair: pair[0], reverse=True)
    best_score, best_node = scored[0]
    if best_score <= -500.0:
        return None

    total_ocr_slots = sum(max(1, int(((n.get("health") or {}).get("ocrParallelSlots") or 1))) for n in pool)
    highest_vram = max((float(((n.get("health") or {}).get("vramGb") or 0.0)) for n in pool), default=0.0)
    all_busy_heavy = all(
        str(((n.get("health") or {}).get("activeRole") or "")).strip().lower() in ("qwen", "bank_ocr")
        or str(((n.get("health") or {}).get("targetRole") or "")).strip().lower() in ("qwen", "bank_ocr")
        for n in pool
    )
    out = dict(best_node)
    out["selectedRole"] = role
    out["selectionScore"] = best_score
    out["poolSummary"] = {
        "onlineCount": len(pool),
        "totalOcrSlots": total_ocr_slots,
        "highestVramGb": round(highest_vram, 1),
        "allBusyHeavy": bool(all_busy_heavy),
        "nodes": [
            {
                "url": str(n.get("url") or ""),
                "hostName": str(n.get("hostName") or ""),
                "gpuName": str(((n.get("health") or {}).get("gpuName") or "")),
                "vramGb": float(((n.get("health") or {}).get("vramGb") or 0.0)),
                "ocrParallelSlots": int(((n.get("health") or {}).get("ocrParallelSlots") or 1)),
                "activeRole": str(((n.get("health") or {}).get("activeRole") or "")),
                "busyRequests": int(((n.get("health") or {}).get("busyRequests") or 0)),
                "queueDepth": int(((n.get("health") or {}).get("queueDepth") or 0)),
                "coResidencyEnabled": bool(((n.get("health") or {}).get("coResidencyEnabled") or False)),
                "isLocal": bool(n.get("isLocal")),
            }
            for n in pool
        ],
    }
    return out


def get_remote_gpu_config(
    cache_dir: Optional[Path] = None,
    role: str = "ocr",
    *,
    force_refresh: bool = False,
) -> Optional[Dict[str, Any]]:
    """Resolve best available GPU worker from the live multi-GPU pool (backwards-compatible single-node API)."""
    return select_best_gpu_for_role(role=role, cache_dir=cache_dir, force_refresh=force_refresh)


def resolve_remote_gpu_url(cache_dir: Optional[Path] = None) -> Optional[str]:
    cfg = get_remote_gpu_config(cache_dir)
    return str(cfg["url"]) if cfg else None


class RemoteLlamaSession:
    """Client session mirroring LlamaServerSession against a LAN GPU worker HTTP server (gpu_worker_server.py)."""

    def __init__(self, base_url: str, role: str = "ocr", api_key: str = "") -> None:
        self.base_url = str(base_url).rstrip("/")
        self.role = role
        self.api_key = str(api_key or "").strip()
        self.proc = None
        self.model_path = f"remote:{role}@{self.base_url}"

    def __enter__(self) -> "RemoteLlamaSession":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None

    def is_alive(self) -> bool:
        hdrs = {"X-API-Key": self.api_key} if self.api_key else {}
        att = 0
        max_att = 2
        retry_deadline = time.monotonic() + _HEALTH_CONN_RETRY_CAP_SEC
        while att < max_att:
            t0 = time.monotonic()
            try:
                r = _http_get(f"{self.base_url}/health", headers=hdrs, timeout=min(2.0, _HEALTH_CONN_RETRY_CAP_SEC))
                if r.status_code == 200:
                    return True
            except requests.exceptions.ConnectionError:
                elapsed = time.monotonic() - t0
                if elapsed < 0.65 and max_att < 6:
                    max_att = 6
                att += 1
                remaining = retry_deadline - time.monotonic()
                if att < max_att and remaining > 0.0:
                    time.sleep(min(0.35, remaining))
                    continue
                break
            except Exception:
                pass
            att += 1
            remaining = retry_deadline - time.monotonic()
            if att < max_att and remaining > 0.0:
                time.sleep(min(0.35, remaining))
            else:
                break
        return False

    def _headers(self) -> Dict[str, str]:
        return {"X-API-Key": self.api_key} if self.api_key else {}

    def chat_image_stream(
        self,
        data_url: str,
        prompt: str,
        timeout_s: int = 600,
        max_tokens: Optional[int] = None,
        json_schema: Optional[Dict[str, Any]] = None,
        temperature: float = 0.0,
        cache_prompt: Optional[bool] = None,
    ) -> Dict[str, Any]:
        content: List[Dict[str, Any]] = [{"type": "image_url", "image_url": {"url": data_url}}]
        if prompt:
            content.append({"type": "text", "text": prompt})
        temp_val = max(0.0, float(temperature or 0.0))
        payload: Dict[str, Any] = {
            "model": "local",
            "model_role": self.role,
            "temperature": temp_val,
            "stream": True,
            "messages": [{"role": "user", "content": content}],
        }
        if temp_val > 0.0:
            payload["top_p"] = 0.9
            payload["seed"] = int(time.time() * 1000) % 2147483647
        if cache_prompt is not None:
            payload["cache_prompt"] = bool(cache_prompt)
        if max_tokens is not None and int(max_tokens) > 0:
            payload["max_tokens"] = int(max_tokens)
        if json_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "gst_invoice", "strict": True, "schema": json_schema},
            }
        r = _http_post(
            f"{self.base_url}/v1/chat/completions",
            json=payload,
            headers=self._headers(),
            timeout=(10, timeout_s),
            stream=True,
        )
        if r.status_code in (400, 422) and "response_format" in payload:
            r.close()
            payload.pop("response_format", None)
            r = _http_post(
                f"{self.base_url}/v1/chat/completions",
                json=payload,
                headers=self._headers(),
                timeout=(10, timeout_s),
                stream=True,
            )
        if r.status_code >= 400:
            err_detail = ""
            try:
                body_txt = (r.text or "").strip()
                if body_txt:
                    try:
                        parsed_err = json.loads(body_txt)
                        if isinstance(parsed_err, dict):
                            err_detail = str(parsed_err.get("error") or parsed_err.get("message") or body_txt).strip()
                        else:
                            err_detail = body_txt
                    except Exception:
                        err_detail = body_txt
            except Exception:
                err_detail = ""
            finally:
                r.close()
            if len(err_detail) > 500:
                err_detail = err_detail[:500]
            msg = f"{r.status_code} Server Error: {r.reason or 'Error'} for url: {r.url}"
            if err_detail:
                msg = f"{msg} — {err_detail}"
            raise requests.HTTPError(msg, response=r)
        ctype = str(r.headers.get("Content-Type") or "").lower()
        if "application/json" in ctype and "text/event-stream" not in ctype:
            try:
                data = r.json()
            finally:
                r.close()
            c0 = (data.get("choices") or [{}])[0]
            txt = str((c0.get("message") or {}).get("content") or "")
            fr = str(c0.get("finish_reason") or "stop")
            return {"text": txt, "finish_reason": fr, "truncated": fr == "length", "truncated_by_loop": False}

        r.encoding = "utf-8"
        chunks: List[str] = []
        total_len = 0
        next_loop_check = 800
        finish_reason = ""
        truncated_by_loop = False
        timed_out = False
        stream_start = time.monotonic()
        try:
            for raw_bytes in r.iter_lines(decode_unicode=False):
                if time.monotonic() - stream_start > timeout_s:
                    timed_out = True
                    break
                if not raw_bytes:
                    continue
                line = (raw_bytes.decode("utf-8", errors="replace") if isinstance(raw_bytes, bytes) else str(raw_bytes)).strip()
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    ev = json.loads(data_str)
                except Exception:
                    continue
                choices = ev.get("choices") or []
                if not choices:
                    continue
                c0 = choices[0]
                if c0.get("finish_reason"):
                    finish_reason = str(c0["finish_reason"])
                delta = (c0.get("delta") or {}).get("content") or ""
                if delta:
                    chunks.append(delta)
                    total_len += len(delta)
                    if total_len >= next_loop_check:
                        next_loop_check = total_len + 150
                        joined_so_far = "".join(chunks)
                        trim_at = LlamaServerSession._detect_repetition_loop(joined_so_far)
                        if trim_at is not None:
                            truncated_by_loop = True
                            chunks = [joined_so_far[:trim_at]]
                            break
        finally:
            r.close()
        full_text = "".join(chunks)
        eff_reason = finish_reason or ("repetition_loop" if truncated_by_loop else ("wall_timeout" if timed_out else "stop"))
        return {
            "text": full_text,
            "finish_reason": eff_reason,
            "truncated": (finish_reason == "length") or truncated_by_loop or timed_out,
            "truncated_by_loop": truncated_by_loop,
        }

    def chat_image(
        self,
        data_url: str,
        prompt: str,
        max_tokens: Optional[int] = None,
        timeout_s: int = 600,
        json_schema: Optional[Dict[str, Any]] = None,
        temperature: float = 0.0,
        cache_prompt: Optional[bool] = None,
    ) -> str:
        if max_tokens is None or int(max_tokens) <= 0:
            return str(
                self.chat_image_stream(
                    data_url,
                    prompt,
                    timeout_s=timeout_s,
                    max_tokens=None,
                    json_schema=json_schema,
                    temperature=temperature,
                    cache_prompt=cache_prompt,
                )["text"]
            )
        content: List[Dict[str, Any]] = [{"type": "image_url", "image_url": {"url": data_url}}]
        if prompt:
            content.append({"type": "text", "text": prompt})
        temp_val = max(0.0, float(temperature or 0.0))
        payload: Dict[str, Any] = {
            "model": "local",
            "model_role": self.role,
            "temperature": temp_val,
            "max_tokens": int(max_tokens),
            "messages": [{"role": "user", "content": content}],
        }
        if temp_val > 0.0:
            payload["top_p"] = 0.9
            payload["seed"] = int(time.time() * 1000) % 2147483647
        if cache_prompt is not None:
            payload["cache_prompt"] = bool(cache_prompt)
        if json_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "gst_invoice", "strict": True, "schema": json_schema},
            }
        r = _http_post(f"{self.base_url}/v1/chat/completions", json=payload, headers=self._headers(), timeout=(10, timeout_s))
        if r.status_code in (400, 422) and "response_format" in payload:
            payload.pop("response_format", None)
            r = _http_post(f"{self.base_url}/v1/chat/completions", json=payload, headers=self._headers(), timeout=(10, timeout_s))
        if r.status_code >= 400:
            err_detail = ""
            try:
                body_txt = (r.text or "").strip()
                if body_txt:
                    try:
                        parsed_err = json.loads(body_txt)
                        if isinstance(parsed_err, dict):
                            err_detail = str(parsed_err.get("error") or parsed_err.get("message") or body_txt).strip()
                        else:
                            err_detail = body_txt
                    except Exception:
                        err_detail = body_txt
            except Exception:
                err_detail = ""
            finally:
                r.close()
            if len(err_detail) > 500:
                err_detail = err_detail[:500]
            msg = f"{r.status_code} Server Error: {r.reason or 'Error'} for url: {r.url}"
            if err_detail:
                msg = f"{msg} — {err_detail}"
            raise requests.HTTPError(msg, response=r)
        return str(r.json()["choices"][0]["message"]["content"] or "")

    def chat_text(
        self,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 380,
        timeout_s: int = 180,
        json_schema: Optional[Dict[str, Any]] = None,
    ) -> str:
        payload: Dict[str, Any] = {
            "model": "local",
            "model_role": self.role,
            "temperature": 0.0,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if json_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "gst_invoice", "strict": True, "schema": json_schema},
            }
        r = _http_post(f"{self.base_url}/v1/chat/completions", json=payload, headers=self._headers(), timeout=(10, timeout_s))
        if r.status_code in (400, 422) and "response_format" in payload:
            payload.pop("response_format", None)
            r = _http_post(f"{self.base_url}/v1/chat/completions", json=payload, headers=self._headers(), timeout=(10, timeout_s))
        if r.status_code >= 400:
            err_detail = ""
            try:
                body_txt = (r.text or "").strip()
                if body_txt:
                    try:
                        parsed_err = json.loads(body_txt)
                        if isinstance(parsed_err, dict):
                            err_detail = str(parsed_err.get("error") or parsed_err.get("message") or body_txt).strip()
                        else:
                            err_detail = body_txt
                    except Exception:
                        err_detail = body_txt
            except Exception:
                err_detail = ""
            finally:
                r.close()
            if len(err_detail) > 500:
                err_detail = err_detail[:500]
            msg = f"{r.status_code} Server Error: {r.reason or 'Error'} for url: {r.url}"
            if err_detail:
                msg = f"{msg} — {err_detail}"
            raise requests.HTTPError(msg, response=r)
        raw_reply = str(r.json()["choices"][0]["message"]["content"] or "")
        return re.sub(r"<think>.*?</think>", "", raw_reply, flags=re.DOTALL).strip()


def strip_repetitive_terms_loop(text: str) -> str:
    """Trim runaway numbered Terms & Conditions or repeated trailing lines from cached OCR/Qwen text."""
    s = str(text or "")
    if not s or len(s) < 600:
        return s
    lines = s.splitlines()
    norm_seen: Dict[str, int] = {}
    out_lines: List[str] = []
    for ln in lines:
        stripped = ln.strip()
        if not stripped:
            out_lines.append(ln)
            continue
        core = re.sub(r"<[^>]+>", " ", stripped)
        core = re.sub(r"^\s*(?:<td>)?\s*\d{1,3}\s*[.):\-]\s*", "", core, flags=re.IGNORECASE)
        core = re.sub(r"\s+", " ", core).strip().lower()
        if len(core) >= 8 and not re.search(r"\b\d+[.,]\d{2}\b", core):
            cnt = norm_seen.get(core, 0) + 1
            norm_seen[core] = cnt
            if cnt > 4:
                continue
        out_lines.append(ln)
    return "\n".join(out_lines)


class LlamaServerSession:
    def __init__(
        self,
        llama_server_exe: str,
        model_path: str,
        mmproj_path: Optional[str],
        log_dir: Path,
        threads: int = 8,
        ctx: int = 16384,
        repeat_penalty: float = 1.05,
        parallel: int = 1,
        flash_attn: str = "on",
        no_warmup: bool = True,
        cache_reuse: int = 0,
        kv_quant: str = "q8_0",
    ):
        self.llama_server_exe = llama_server_exe
        self.model_path = model_path
        self.mmproj_path = mmproj_path
        self.threads = max(2, min(threads, os.cpu_count() or 8))
        self.ctx = ctx
        self.repeat_penalty = repeat_penalty
        self.parallel = max(1, int(parallel))
        self.flash_attn = str(flash_attn or "").strip()
        self.no_warmup = bool(no_warmup)
        self.cache_reuse = max(0, int(cache_reuse))
        self.kv_quant = str(kv_quant or "").strip()
        self.port = free_port()
        self.proc: Optional[subprocess.Popen] = None
        log_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = log_dir / f"llama_{Path(model_path).stem}.log"
        self._log_file = None
        self._job_handle: Optional[int] = None

    def is_alive(self) -> bool:
        return bool(self.proc is not None and self.proc.poll() is None)

    def __enter__(self):
        cmd = [
            self.llama_server_exe,
            "-m", self.model_path,
            "--host", "127.0.0.1",
            "--port", str(self.port),
            "-t", str(self.threads),
            "-np", str(self.parallel),
            "-c", str(self.ctx),
            "--temp", "0",
            "--repeat-penalty", str(self.repeat_penalty),
        ]
        if self.flash_attn:
            cmd.extend(["-fa", self.flash_attn])
        if self.kv_quant:
            cmd.extend(["-ctk", self.kv_quant, "-ctv", self.kv_quant])
        if self.no_warmup:
            cmd.append("--no-warmup")
        if self.cache_reuse > 0:
            cmd.extend(["--cache-reuse", str(self.cache_reuse)])
        if self.mmproj_path:
            cmd.extend(["--mmproj", self.mmproj_path])

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        startupinfo = None
        if os.name == "nt":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = 0
        self._log_file = open(self.log_path, "w", encoding="utf-8", errors="replace")
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
            startupinfo=startupinfo,
        )
        self._job_handle = _attach_kill_on_close_job(self.proc.pid)

        deadline = time.time() + 120
        url = f"http://127.0.0.1:{self.port}/health"
        while time.time() < deadline:
            if self.proc.poll() is not None:
                tail = self.log_path.read_text(encoding="utf-8", errors="replace")[-1500:]
                raise RuntimeError(f"llama-server exited early ({self.proc.returncode}):\n{tail}")
            try:
                r = _http_get(url, timeout=2)
                if r.status_code == 200:
                    return self
            except Exception:
                pass
            time.sleep(0.4)
        raise TimeoutError(f"llama-server health timeout on port {self.port}")

    def __exit__(self, exc_type, exc, tb):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                try:
                    self.proc.wait(timeout=4)
                except Exception:
                    pass
        if self._log_file:
            try:
                self._log_file.close()
            except Exception:
                pass
        if self._job_handle is not None and os.name == "nt":
            try:
                ctypes.windll.kernel32.CloseHandle(self._job_handle)
            except Exception:
                pass
            self._job_handle = None

    @staticmethod
    def _detect_repetition_loop(text: str) -> Optional[int]:
        """O(N) zero-backtracking detector for stuck decoding loops: trailing identical blocks (16..800 chars),
        repeated/numbered lines, repeated HTML table rows (ignoring serial number cell), runaway empty cells,
        or runaway blank lines."""
        n = len(text)
        if n < 800:
            return None
        tail4k = text[-4000:]
        tail4k_off = n - len(tail4k)
        # 1. Catch runaway blank/whitespace-only loops (15+ trailing blank lines — strictly \n-delimited, O(N))
        m_ws = re.search(r"(?:\r?\n[ \t]*){15,}$", tail4k)
        if m_ws and len(m_ws.group(0)) >= 40:
            return tail4k_off + m_ws.start() + 2
        # 2. Catch runaway empty HTML cells/rows (30+ trailing empty <td></td> / <tr></tr> — strictly O(N), zero backtracking)
        tail3k = text[-3000:]
        tail3k_off = n - len(tail3k)
        empty_spans = list(re.finditer(r"<(?:t[dh]|tr)\b[^>]*>[ \t\r\n]*</(?:t[dh]|tr)>", tail3k, re.IGNORECASE))
        if len(empty_spans) >= 30 and not tail3k[empty_spans[-1].end():].strip():
            run_start_idx = len(empty_spans) - 1
            while run_start_idx > 0:
                gap = tail3k[empty_spans[run_start_idx - 1].end():empty_spans[run_start_idx].start()]
                if gap.strip():
                    break
                run_start_idx -= 1
            if (len(empty_spans) - run_start_idx) >= 30:
                return tail3k_off + empty_spans[run_start_idx].start()
        # 3. Catch trailing identical character blocks (16..800 chars, including full 18-column HTML rows)
        for win, reps in (
            (16, 10), (24, 8), (32, 7), (40, 6), (64, 6), (96, 6),
            (140, 5), (200, 5), (280, 4), (400, 4), (550, 3), (800, 3),
        ):
            need = win * reps
            if n < need:
                continue
            unit = text[n - win:]
            if not unit.strip():
                continue
            # v2.10.53: Never false-positive on legitimate empty HTML table cells (e.g. "      <td></td>\n"
            # is exactly 16 chars and legitimately repeats 10-16x in wide 18-column Amazon/Nandi/Anvi tables;
            # Rule #2 above already guards runaway empty-cell loops cleanly at 30+ consecutive empty cells).
            if not re.sub(r"</?(?:t[dh]|tr)\b[^>]*>", "", unit, flags=re.IGNORECASE).strip():
                continue
            matched = True
            for k in range(2, reps + 1):
                if text[n - k * win:n - (k - 1) * win] != unit:
                    matched = False
                    break
            if matched:
                return n - ((reps - 1) * win)
        # 4. Catch 5+ consecutive identical trailing HTML <tr> rows (ignoring incrementing serial number cell)
        tail_chunk = text[-12000:]
        tr_matches = list(re.finditer(r"<tr\b[^>]*>.*?</tr\s*>", tail_chunk, re.IGNORECASE | re.DOTALL))
        if len(tr_matches) >= 5:
            last5 = tr_matches[-5:]

            def _norm_tr_no_sl(tr_html: str) -> str:
                cells = [
                    re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", c)).strip().lower()
                    for c in re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]\s*>", tr_html, re.IGNORECASE | re.DOTALL)
                ]
                if len(cells) >= 2 and re.fullmatch(r"\d{1,3}\.?", cells[0]):
                    cells = cells[1:]
                return "|".join(cells)

            norm_trs = [_norm_tr_no_sl(m.group(0)) for m in last5]
            if norm_trs and len(set(norm_trs)) == 1 and (len(norm_trs[0]) >= 6 or norm_trs[0].count("|") >= 3):
                base_off = n - len(tail_chunk)
                return base_off + last5[1].start()
        # 5. Catch 8+ repeated trailing lines (including numbered Terms & Conditions lists like "17. ...", "18. ...")
        raw_tail_lines = [ln.strip() for ln in text[-4000:].splitlines() if ln.strip()]
        if len(raw_tail_lines) >= 8:
            def _norm_loop_ln(s: str) -> str:
                s2 = re.sub(r"<[^>]+>", " ", s).strip()
                s2 = re.sub(r"^\s*\d{1,3}\s*[.):\-]\s*", "", s2)
                s2 = re.sub(r"^\s*[-*•]+\s*", "", s2)
                return re.sub(r"\s+", " ", s2).strip().lower()

            norm_tail = [_norm_loop_ln(ln) for ln in raw_tail_lines[-8:]]
            if norm_tail and len(set(norm_tail)) == 1 and len(norm_tail[0]) >= 6:
                first_marker = raw_tail_lines[-8]
                idx = text.rfind(first_marker)
                if idx != -1:
                    return idx
        return None

    def chat_image_stream(
        self,
        data_url: str,
        prompt: str,
        timeout_s: int = 600,
        max_tokens: Optional[int] = None,
        json_schema: Optional[Dict[str, Any]] = None,
        temperature: float = 0.0,
        cache_prompt: Optional[bool] = None,
        preempt_check: Optional[Callable[[], bool]] = None,
        preempt_interval_s: float = 6.0,
    ) -> Dict[str, Any]:
        """Stream vision-language output to natural EOS without arbitrary token cutoffs, with repetition-loop guard
        and optional mid-stream Remote GPU preemption (v2.10.41)."""
        content: List[Dict[str, Any]] = [{"type": "image_url", "image_url": {"url": data_url}}]
        if prompt:
            content.append({"type": "text", "text": prompt})
        temp_val = max(0.0, float(temperature or 0.0))
        payload: Dict[str, Any] = {
            "model": "local",
            "temperature": temp_val,
            "stream": True,
            "messages": [{"role": "user", "content": content}],
        }
        if temp_val > 0.0:
            payload["top_p"] = 0.9
            payload["seed"] = int(time.time() * 1000) % 2147483647
        if cache_prompt is not None:
            payload["cache_prompt"] = bool(cache_prompt)
        if max_tokens is not None and int(max_tokens) > 0:
            payload["max_tokens"] = int(max_tokens)
        if json_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "gst_invoice", "strict": True, "schema": json_schema},
            }

        def _do_post(pl: Dict[str, Any]):
            return _http_post(
                f"http://127.0.0.1:{self.port}/v1/chat/completions",
                json=pl,
                timeout=(15, timeout_s),
                stream=True,
            )

        stop_watch = threading.Event()
        preempt_evt = threading.Event()
        resp_lock = threading.Lock()
        active_resp: List[Any] = []
        watch_thread: Optional[threading.Thread] = None

        if preempt_check is not None:
            interval = max(0.15, float(preempt_interval_s or 6.0))

            def _watch_gpu_preempt() -> None:
                while not stop_watch.wait(timeout=interval):
                    try:
                        if not preempt_check():
                            continue
                    except Exception:
                        continue
                    preempt_evt.set()
                    with resp_lock:
                        cur_r = active_resp[0] if active_resp else None
                    if cur_r is not None:
                        try:
                            cur_r.close()
                        except Exception:
                            pass
                    # Terminate local CPU llama-server immediately so even a 60s blocked vision prompt eval
                    # unblocks in milliseconds and frees all CPU cores + RAM for the Remote GPU handoff.
                    try:
                        if self.proc is not None and self.proc.poll() is None:
                            self.proc.terminate()
                    except Exception:
                        pass
                    break

            watch_thread = threading.Thread(target=_watch_gpu_preempt, name="LocalCpuGpuPreemptWatch", daemon=True)
            watch_thread.start()

        r = None
        chunks: List[str] = []
        total_len = 0
        next_loop_check = 800
        finish_reason = ""
        truncated_by_loop = False
        timed_out = False
        stream_start = time.monotonic()
        try:
            try:
                r = _do_post(payload)
                with resp_lock:
                    active_resp[:] = [r]
                if r.status_code in (400, 422) and "response_format" in payload:
                    r.close()
                    payload.pop("response_format", None)
                    r = _do_post(payload)
                    with resp_lock:
                        active_resp[:] = [r]
                if r.status_code >= 400:
                    err_detail = ""
                    try:
                        body_txt = (r.text or "").strip()
                        if body_txt:
                            try:
                                parsed_err = json.loads(body_txt)
                                if isinstance(parsed_err, dict):
                                    err_detail = str(parsed_err.get("error") or parsed_err.get("message") or body_txt).strip()
                                else:
                                    err_detail = body_txt
                            except Exception:
                                err_detail = body_txt
                    except Exception:
                        err_detail = ""
                    finally:
                        r.close()
                    if len(err_detail) > 500:
                        err_detail = err_detail[:500]
                    msg = f"{r.status_code} Server Error: {r.reason or 'Error'} for url: {r.url}"
                    if err_detail:
                        msg = f"{msg} — {err_detail}"
                    raise requests.HTTPError(msg, response=r)
                r.encoding = "utf-8"

                for raw_bytes in r.iter_lines(decode_unicode=False):
                    if preempt_evt.is_set():
                        break
                    if time.monotonic() - stream_start > timeout_s:
                        timed_out = True
                        break
                    if not raw_bytes:
                        continue
                    line = (raw_bytes.decode("utf-8", errors="replace") if isinstance(raw_bytes, bytes) else str(raw_bytes)).strip()
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        ev = json.loads(data_str)
                    except Exception:
                        continue
                    choices = ev.get("choices") or []
                    if not choices:
                        continue
                    c0 = choices[0]
                    if c0.get("finish_reason"):
                        finish_reason = str(c0["finish_reason"])
                    delta = (c0.get("delta") or {}).get("content") or ""
                    if delta:
                        chunks.append(delta)
                        total_len += len(delta)
                        if total_len >= next_loop_check:
                            next_loop_check = total_len + 150
                            joined_so_far = "".join(chunks)
                            trim_at = self._detect_repetition_loop(joined_so_far)
                            if trim_at is not None:
                                truncated_by_loop = True
                                chunks = [joined_so_far[:trim_at]]
                                break
            except Exception:
                if not preempt_evt.is_set():
                    raise
        finally:
            stop_watch.set()
            if r is not None:
                try:
                    r.close()
                except Exception:
                    pass
            if watch_thread is not None:
                try:
                    watch_thread.join(timeout=0.5)
                except Exception:
                    pass

        if preempt_evt.is_set():
            return {
                "text": "",
                "finish_reason": "preempted_by_gpu",
                "truncated": True,
                "truncated_by_loop": False,
                "preempted_by_gpu": True,
            }

        full_text = "".join(chunks)
        eff_reason = finish_reason or ("repetition_loop" if truncated_by_loop else ("wall_timeout" if timed_out else "stop"))
        return {
            "text": full_text,
            "finish_reason": eff_reason,
            "truncated": (finish_reason == "length") or truncated_by_loop or timed_out,
            "truncated_by_loop": truncated_by_loop,
            "preempted_by_gpu": False,
        }

    def chat_image(
        self,
        data_url: str,
        prompt: str,
        max_tokens: Optional[int] = None,
        timeout_s: int = 600,
        json_schema: Optional[Dict[str, Any]] = None,
        temperature: float = 0.0,
        cache_prompt: Optional[bool] = None,
    ) -> str:
        if max_tokens is None or int(max_tokens) <= 0:
            return str(
                self.chat_image_stream(
                    data_url,
                    prompt,
                    timeout_s=timeout_s,
                    max_tokens=None,
                    json_schema=json_schema,
                    temperature=temperature,
                    cache_prompt=cache_prompt,
                )["text"]
            )
        content: List[Dict[str, Any]] = [{"type": "image_url", "image_url": {"url": data_url}}]
        if prompt:
            content.append({"type": "text", "text": prompt})
        temp_val = max(0.0, float(temperature or 0.0))
        payload: Dict[str, Any] = {
            "model": "local",
            "temperature": temp_val,
            "max_tokens": int(max_tokens),
            "messages": [{"role": "user", "content": content}],
        }
        if temp_val > 0.0:
            payload["top_p"] = 0.9
            payload["seed"] = int(time.time() * 1000) % 2147483647
        if cache_prompt is not None:
            payload["cache_prompt"] = bool(cache_prompt)
        if json_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "gst_invoice", "strict": True, "schema": json_schema},
            }
        r = _http_post(f"http://127.0.0.1:{self.port}/v1/chat/completions", json=payload, timeout=timeout_s)
        if r.status_code in (400, 422) and "response_format" in payload:
            payload.pop("response_format", None)
            r = _http_post(f"http://127.0.0.1:{self.port}/v1/chat/completions", json=payload, timeout=timeout_s)
        if r.status_code >= 400:
            err_detail = ""
            try:
                body_txt = (r.text or "").strip()
                if body_txt:
                    try:
                        parsed_err = json.loads(body_txt)
                        if isinstance(parsed_err, dict):
                            err_detail = str(parsed_err.get("error") or parsed_err.get("message") or body_txt).strip()
                        else:
                            err_detail = body_txt
                    except Exception:
                        err_detail = body_txt
            except Exception:
                err_detail = ""
            finally:
                r.close()
            if len(err_detail) > 500:
                err_detail = err_detail[:500]
            msg = f"{r.status_code} Server Error: {r.reason or 'Error'} for url: {r.url}"
            if err_detail:
                msg = f"{msg} — {err_detail}"
            raise requests.HTTPError(msg, response=r)
        return r.json()["choices"][0]["message"]["content"]

    def chat_text(
        self,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 380,
        timeout_s: int = 90,
        json_schema: Optional[Dict[str, Any]] = None,
    ) -> str:
        payload: Dict[str, Any] = {
            "model": "local",
            "temperature": 0.0,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if json_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "gst_invoice", "strict": True, "schema": json_schema},
            }
        r = _http_post(f"http://127.0.0.1:{self.port}/v1/chat/completions", json=payload, timeout=timeout_s)
        if r.status_code in (400, 422) and "response_format" in payload:
            payload.pop("response_format", None)
            r = _http_post(f"http://127.0.0.1:{self.port}/v1/chat/completions", json=payload, timeout=timeout_s)
        if r.status_code >= 400:
            err_detail = ""
            try:
                body_txt = (r.text or "").strip()
                if body_txt:
                    try:
                        parsed_err = json.loads(body_txt)
                        if isinstance(parsed_err, dict):
                            err_detail = str(parsed_err.get("error") or parsed_err.get("message") or body_txt).strip()
                        else:
                            err_detail = body_txt
                    except Exception:
                        err_detail = body_txt
            except Exception:
                err_detail = ""
            finally:
                r.close()
            if len(err_detail) > 500:
                err_detail = err_detail[:500]
            msg = f"{r.status_code} Server Error: {r.reason or 'Error'} for url: {r.url}"
            if err_detail:
                msg = f"{msg} — {err_detail}"
            raise requests.HTTPError(msg, response=r)
        raw_reply = str(r.json()["choices"][0]["message"]["content"] or "")
        return re.sub(r"<think>.*?</think>", "", raw_reply, flags=re.DOTALL).strip()


def math_fitness(canon: Dict[str, Any]) -> tuple:
    raw_a = canon.get("_audit")
    a = raw_a if (isinstance(raw_a, dict) and "row_count" in raw_a and "bad_rows" in raw_a) else audit_invoice_math(canon)
    has_header_tx = float(canon.get("invoiceTotal") or 0.0) <= 0.0 or float(canon.get("taxableTotal") or 0.0) > 0.0
    words_ok = 1 if (a.get("words_match", True) and float(a.get("amount_in_words") or 0.0) > 0.0 and float(canon.get("invoiceTotal") or 0.0) > 0.0 and abs(float(a.get("amount_in_words") or 0.0) - float(canon.get("invoiceTotal") or 0.0)) <= 1.05) else 0
    return (
        1 if a["fully_balanced"] else 0,
        words_ok,
        1 if a["row_count"] > 0 else 0,
        1 if has_header_tx else 0,
        1 if (a["row_count"] > 0 and len(a["bad_rows"]) == 0 and a["grand_balanced"] and a["taxable_match"] and a["tax_match"]) else 0,
        1 if (a["row_count"] > 0 and len(a["bad_rows"]) == 0) else 0,
        1 if a["grand_balanced"] else 0,
        1 if a["taxable_match"] else 0,
        1 if a["tax_match"] else 0,
        -len(a["bad_rows"]),
        1 if a["seller_gstin_valid"] else 0,
        1 if a["buyer_gstin_valid"] else 0,
        a["row_count"],
        -min(a["grand_diff"], 9999.0),
    )


def merge_consensus(
    candidates: List[Dict[str, Any]],
    qr_einv: Optional[Dict[str, Any]] = None,
    qr_upi_meta: Optional[Dict[str, Any]] = None,
    *,
    raw_text: str = "",
    known_client_gstin: str = "",
    direction_hint: str = "",
    known_client_name: str = "",
    memory_db: str = "",
) -> Dict[str, Any]:
    """Math-aware consensus reconciliation across primary OCR and cross-correction models."""
    if not candidates:
        return {}
    if len(candidates) == 1:
        return normalize_canonical_dict(
            candidates[0],
            raw_text=raw_text,
            qr_einvoice=qr_einv,
            qr_upi_meta=qr_upi_meta,
            known_client_gstin=known_client_gstin,
            direction_hint=direction_hint,
            known_client_name=known_client_name,
            memory_db=memory_db,
        )

    ranked = sorted(candidates, key=math_fitness, reverse=True)
    best = json.loads(json.dumps(ranked[0]))

    raw_lo_compact = ""
    for c in candidates:
        if str(c.get("_source") or "") == "lighton":
            raw_lo_compact = re.sub(r"[^A-Z0-9]", "", str(c.get("rawOcrText") or "").upper())
            break

    s_cands = []
    for c in candidates:
        sg = str((c.get("seller") or {}).get("gstin") or "").strip().upper()
        if not is_valid_gstin(sg):
            continue
        # Never let a Qwen/AI candidate inject a hallucinated Seller GSTIN (e.g. Metro on Amazon Distributors)
        # that does not appear anywhere in the LightOnOCR source text (even allowing 2 OCR char typos).
        src_tag = str(c.get("_source") or "")
        if src_tag in ("qwen", "text_ai") and len(raw_lo_compact) >= 80:
            if sg not in raw_lo_compact and sg[2:12] not in raw_lo_compact:
                # Check if at least 12/15 chars match any 15-char window starting with same state code
                st2 = sg[:2]
                near_found = False
                pos = raw_lo_compact.find(st2)
                while pos != -1 and pos + 15 <= len(raw_lo_compact):
                    win15 = raw_lo_compact[pos:pos + 15]
                    if sum(1 for a, b in zip(sg, win15) if a == b) >= 12:
                        near_found = True
                        break
                    pos = raw_lo_compact.find(st2, pos + 1)
                if not near_found:
                    continue
        s_cands.append(sg)
    if s_cands:
        best["seller"]["gstin"] = Counter(s_cands).most_common(1)[0][0]
    elif str(best.get("_source") or "") in ("qwen", "text_ai"):
        cur_bg = str((best.get("seller") or {}).get("gstin") or "").strip().upper()
        cur_bg_grounded = False
        if cur_bg and len(raw_lo_compact) >= 80:
            cur_bg_grounded = (cur_bg in raw_lo_compact) or (len(cur_bg) >= 12 and cur_bg[2:12] in raw_lo_compact)
            if not cur_bg_grounded:
                best["seller"]["gstin"] = ""
        elif cur_bg and not is_valid_gstin(cur_bg):
            best["seller"]["gstin"] = ""
        # Prevent hallucinated AI seller name (e.g. "Sri Rama Traders" on Amazon Distributors) when AI seller GSTIN was ungrounded
        if cur_bg and not cur_bg_grounded:
            lo_cand = next((c for c in candidates if str(c.get("_source") or "") == "lighton"), None)
            if lo_cand is not None:
                lo_sname = _clean_party_name(str((lo_cand.get("seller") or {}).get("name") or "").strip())
                if len(lo_sname) >= 4:
                    best["seller"]["name"] = lo_sname
    # Strict OCR grounding for AI-proposed seller.name (even when AI kept a valid or blank GSTIN!)
    if str(best.get("_source") or "") in ("qwen", "text_ai") and len(raw_lo_compact) >= 60:
        cur_sname_chk = str((best.get("seller") or {}).get("name") or "").strip()
        lo_cand_sn = next((c for c in candidates if str(c.get("_source") or "") == "lighton"), None)
        if lo_cand_sn is not None and cur_sname_chk:
            s_toks = [t for t in re.findall(r"[A-Z0-9]{3,}", cur_sname_chk.upper()) if t not in ("PVT", "LTD", "PRIVATE", "LIMITED", "INDIA")]
            grounded_sn = bool(s_toks) and any(t in raw_lo_compact for t in s_toks)
            if not grounded_sn:
                lo_sname_clean = _clean_party_name(str((lo_cand_sn.get("seller") or {}).get("name") or "").strip())
                if len(lo_sname_clean) >= 4:
                    best["seller"]["name"] = lo_sname_clean
    best_seller_name = ((best.get("seller") or {}).get("name") or "").strip()
    if not best_seller_name or not _clean_party_name(best_seller_name):
        for c in candidates:
            nm = ((c.get("seller") or {}).get("name") or "").strip()
            if nm and _clean_party_name(nm):
                best["seller"]["name"] = nm
                break

    b_cands = [(c.get("buyer") or {}).get("gstin", "") for c in candidates if is_valid_gstin((c.get("buyer") or {}).get("gstin"))]
    if b_cands:
        best["buyer"]["gstin"] = Counter(b_cands).most_common(1)[0][0]
    best_buyer_name = ((best.get("buyer") or {}).get("name") or "").strip()
    if not best_buyer_name or not _clean_party_name(best_buyer_name):
        for c in candidates:
            nm = ((c.get("buyer") or {}).get("name") or "").strip()
            if nm and _clean_party_name(nm):
                best["buyer"]["name"] = nm
                break

    words_cands = [
        float((c.get("_meta") or {}).get("amount_in_words") or 0.0)
        for c in candidates
        if isinstance(c.get("_meta"), dict) and float((c.get("_meta") or {}).get("amount_in_words") or 0.0) > 0.0
    ]
    ref_words_tot = words_cands[0] if words_cands else 0.0
    raw_txt_upper = str((best.get("_meta") or {}).get("raw_text") or "").upper()
    if not raw_txt_upper:
        for c in candidates:
            rt_c = str((c.get("_meta") or {}).get("raw_text") or "").strip()
            if rt_c:
                raw_txt_upper = rt_c.upper()
                break

    best_expected = round2(
        float(best.get("taxableTotal") or 0.0)
        + float(best.get("cgstTotal") or 0.0)
        + float(best.get("sgstTotal") or 0.0)
        + float(best.get("igstTotal") or 0.0)
        + float(best.get("cessTotal") or 0.0)
        - float(best.get("creditNoteTotal") or 0.0)
    )
    for c in candidates:
        cand_tot = float(c.get("invoiceTotal") or 0.0)
        cur_tot = float(best.get("invoiceTotal") or 0.0)
        if cur_tot <= 0.0 and cand_tot > 0.0:
            best["invoiceTotal"] = c["invoiceTotal"]
            best["roundOff"] = c.get("roundOff", best.get("roundOff", 0.0))
            best["creditNoteTotal"] = c.get("creditNoteTotal", best.get("creditNoteTotal", 0.0))
        elif (
            best_expected > 10.0
            and abs((best_expected + float(best.get("roundOff") or 0.0)) - cur_tot) > 2.0
            and cand_tot > 0.0
            and abs(cand_tot - best_expected) <= 1.0
            and not (ref_words_tot > 0.0 and abs(cur_tot - ref_words_tot) <= 0.25 and abs(cand_tot - ref_words_tot) > 0.25)
        ):
            best["invoiceTotal"] = c["invoiceTotal"]
            best["roundOff"] = round2(cand_tot - best_expected)
        best_tax_sum = float(best.get("cgstTotal") or 0.0) + float(best.get("sgstTotal") or 0.0) + float(best.get("igstTotal") or 0.0)
        cand_tax_sum = float(c.get("cgstTotal") or 0.0) + float(c.get("sgstTotal") or 0.0) + float(c.get("igstTotal") or 0.0)
        if best_tax_sum <= 0.0 and cand_tax_sum > 0.0 and (
            float(best.get("invoiceTotal") or 0.0) > float(best.get("taxableTotal") or 0.0)
            or cand_tot > float(best.get("taxableTotal") or 0.0)
        ):
            best["cgstTotal"] = c.get("cgstTotal", 0.0)
            best["sgstTotal"] = c.get("sgstTotal", 0.0)
            best["igstTotal"] = c.get("igstTotal", 0.0)

    if (
        ref_words_tot > 0.0
        and best_expected > 10.0
        and abs(ref_words_tot - best_expected) <= 1.00
        and abs(float(best.get("invoiceTotal") or 0.0) - ref_words_tot) > 0.25
    ):
        best["invoiceTotal"] = round2(ref_words_tot)
        best["roundOff"] = round2(ref_words_tot - best_expected)

    inv_votes: Counter = Counter()
    dt_votes: Counter = Counter()
    inv_sources: Dict[str, str] = {}
    src_balanced: Dict[str, bool] = {}
    def _is_bogus_consensus_inv_no(val: str) -> bool:
        v = str(val or "").strip()
        if not v:
            return True
        if re.fullmatch(r"18[06]0[\s\-]?\d{3}[\s\-]?\d{3,4}", v):
            return True
        if re.fullmatch(
            r"(?:\d{1,2}[./\-\s]+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*[./\-\s]+\d{2,4}"
            r"|\d{1,2}[./\-]\d{1,2}[./\-](?:19|20)\d{2}"
            r"|(?:19|20)\d{2}[./\-]\d{1,2}[./\-]\d{1,2})",
            v,
            re.IGNORECASE,
        ):
            return True
        return False

    for c in candidates:
        fit = math_fitness(c)
        w = 2 if fit[0] == 1 else 1
        src = str(c.get("_source") or "")
        if src:
            src_balanced[src] = (fit[0] == 1)
        ino = (c.get("invoiceNumber") or "").strip()
        idt = (c.get("invoiceDate") or "").strip()
        if ino and not _is_bogus_consensus_inv_no(ino):
            inv_votes[ino] += w
            if src:
                inv_sources[src] = ino
        if len(idt) == 10 and idt[4] == "-":
            dt_votes[idt] += w
    if inv_votes:
        top_inv = inv_votes.most_common(2)
        chosen_inv = top_inv[0][0]
        l_inv = inv_sources.get("lighton", "")
        ai_src = "qwen" if "qwen" in inv_sources else ("text_ai" if "text_ai" in inv_sources else "")
        ai_inv = inv_sources.get(ai_src, "") if ai_src else ""
        if l_inv and ai_inv and l_inv != ai_inv:
            ai_ok = bool(src_balanced.get(ai_src))
            lo_ok = bool(src_balanced.get("lighton"))
            l_inv_compact = re.sub(r"[^A-Z0-9]", "", l_inv.upper())
            ai_inv_compact = re.sub(r"[^A-Z0-9]", "", ai_inv.upper())
            l_grounded = bool(l_inv_compact and raw_lo_compact and l_inv_compact in raw_lo_compact)
            ai_grounded = bool(ai_inv_compact and raw_lo_compact and ai_inv_compact in raw_lo_compact)
            if l_grounded and not ai_grounded and re.search(r"\d", l_inv):
                # Never allow an ungrounded AI invoiceNumber (e.g. hallucinated '8844') to overwrite a grounded OCR invoiceNumber!
                chosen_inv = l_inv
            elif not ai_ok and re.search(r"\d", l_inv):
                chosen_inv = l_inv
            elif (
                len(top_inv) == 2
                and top_inv[0][1] == top_inv[1][1]
                and raw_txt_upper
                and l_inv.upper() in raw_txt_upper
                and ai_inv.upper() not in raw_txt_upper
                and not (ai_ok and not lo_ok)
            ):
                chosen_inv = l_inv
        best["invoiceNumber"] = chosen_inv
    elif _is_bogus_consensus_inv_no(str(best.get("invoiceNumber") or "")):
        best["invoiceNumber"] = ""
    if dt_votes:
        best["invoiceDate"] = dt_votes.most_common(1)[0][0]

    for c in candidates:
        if not best.get("placeOfSupply") and c.get("placeOfSupply"):
            best["placeOfSupply"] = c["placeOfSupply"]
        if (best.get("documentType") in ("", "Tax Invoice", None)) and c.get("documentType") and c.get("documentType") not in ("", "Tax Invoice"):
            best["documentType"] = c["documentType"]
        if not best.get("rawTablesHtml") and c.get("rawTablesHtml"):
            best["rawTablesHtml"] = c["rawTablesHtml"]

    eff_raw = raw_text or str((best.get("_meta") or {}).get("raw_text") or "")
    return normalize_canonical_dict(
        best,
        raw_text=eff_raw,
        qr_einvoice=qr_einv,
        qr_upi_meta=qr_upi_meta,
        known_client_gstin=known_client_gstin,
        direction_hint=direction_hint,
        known_client_name=known_client_name,
        memory_db=memory_db,
    )


@contextmanager
def _vision_server_ctx(
    llama_server: Path,
    qwen_model: Path,
    qwen_mmproj: Path,
    log_dir: Path,
    threads: int = 8,
    server_session: Optional[Any] = None,
):
    """Reuse an already-warm multimodal Qwen3-VL-4B session (or RemoteLlamaSession), or boot one cleanly."""
    if server_session is not None and callable(getattr(server_session, "is_alive", None)) and server_session.is_alive():
        if isinstance(server_session, RemoteLlamaSession) or getattr(server_session, "mmproj_path", None):
            yield server_session
            return
    rcfg = get_remote_gpu_config()
    if rcfg:
        yield RemoteLlamaSession(str(rcfg["url"]), role="qwen", api_key=str(rcfg.get("apiKey") or ""))
        return
    with LlamaServerSession(
        str(llama_server),
        str(qwen_model),
        str(qwen_mmproj),
        log_dir,
        threads=threads,
        flash_attn="on",
        no_warmup=True,
        cache_reuse=256,
        kv_quant="q8_0",
    ) as srv:
        yield srv


def escalate_with_qwen(
    *,
    llama_server: Path,
    qwen_model: Path,
    qwen_mmproj: Path,
    p2_paths: List[Path],
    work_dir: Path,
    qr_info: Dict[str, Any],
    canon_lighton: Optional[Dict[str, Any]],
    combined_lighton: str,
    client_gstin: str = "",
    client_name: str = "",
    financial_year: str = "",
    client_additional_gstins: str = "",
    direction: str = "Auto",
    memory_db: str = "",
    threads: int = 8,
    progress_cb: Optional[Any] = None,
    server_session: Optional[Any] = None,
) -> Dict[str, Any]:
    """Run Qwen3-VL-4B escalation ONCE over already-preprocessed images and merge with LightOnOCR canonical."""
    qr_einv = (qr_info or {}).get("einvoice")
    qr_upi_meta = (qr_info or {}).get("upi_meta")
    seller_obj = (canon_lighton or {}).get("seller") or {}
    few_shot_hint = build_few_shot_prompt_hint(
        memory_db,
        str(seller_obj.get("gstin") or ""),
        str(seller_obj.get("name") or ""),
        client_gstin=client_gstin,
    )
    qwen_prompt = QWEN_INVOICE_JSON_PROMPT + few_shot_hint

    qwen_dir = work_dir / "qwen_scaled"
    qwen_dir.mkdir(parents=True, exist_ok=True)
    log_dir = work_dir / "logs"
    qwen_replies: List[str] = []
    # v2.10.46: Keep 1600px resolution so small invoice numbers, GSTINs, and decimals stay crisp for Qwen3-VL-4B,
    # and never artificially cap max_tokens on Remote GPU (linear repetition-loop detector stops runaway loops).
    qwen_max_side = 1600
    is_remote_qwen = isinstance(server_session, RemoteLlamaSession) or bool(getattr(server_session, "_is_remote_gpu_session", False))
    per_page_max_tokens: Optional[int] = None if is_remote_qwen else (2400 if len(p2_paths) <= 1 else 2000)
    per_page_timeout_s = 150
    total_budget_s = 240.0
    t_qwen_start = time.monotonic()
    with _vision_server_ctx(llama_server, qwen_model, qwen_mmproj, log_dir, threads=threads, server_session=server_session) as srv:
        for idx, p2_img in enumerate(p2_paths, 1):
            if idx > 1 and (time.monotonic() - t_qwen_start) >= total_budget_s:
                break
            if progress_cb:
                progress_cb(70 + int(22 * idx / max(1, len(p2_paths))), f"Qwen3-VL-4B verifying page {idx}/{len(p2_paths)}...")
            bgr = cv2.imread(str(p2_img))
            q_img = p2_img
            if bgr is not None and max(bgr.shape[:2]) > qwen_max_side:
                q_img = qwen_dir / p2_img.name
                cv2.imwrite(str(q_img), resize_max_side(bgr, qwen_max_side))
            try:
                reply = srv.chat_image(
                    img_to_data_url(str(q_img)),
                    qwen_prompt,
                    max_tokens=per_page_max_tokens,
                    timeout_s=per_page_timeout_s,
                    json_schema=QWEN_INVOICE_JSON_SCHEMA,
                )
            except Exception:
                if qwen_replies or canon_lighton is not None:
                    break
                raise
            qwen_replies.append(reply)

    raw_replies = [strip_repetitive_terms_loop(str(r or "")) for r in qwen_replies]
    page_canons = [
        parse_document_text_to_canonical(
            r,
            qr_einvoice=qr_einv,
            known_client_gstin=client_gstin,
            known_client_name=client_name,
            direction_hint=direction,
            qr_upi_meta=qr_upi_meta,
            memory_db=memory_db,
        )
        for r in raw_replies
    ]
    if len(page_canons) == 1:
        canon_qwen = page_canons[0]
    else:
        non_empty_pcs = [pc for pc in page_canons if pc.get("rows")]
        best_hdr_pc = max(
            page_canons,
            key=lambda pc: (
                1 if (pc.get("_audit") or {}).get("fully_balanced") else 0,
                len(pc.get("rows") or []),
                float(pc.get("invoiceTotal") or 0.0),
            ),
        )
        merged_obj = dict(best_hdr_pc)
        # If one single page already extracted a complete, fully balanced invoice (e.g. Anvi SR4A511568 Page 1 of 3
        # paired with scheme/QR summary pages that yielded 0 valid rows), preserve that single page cleanly.
        if len(non_empty_pcs) == 1:
            merged_obj = dict(non_empty_pcs[0])
        else:
            all_rows = []
            for pc in page_canons:
                all_rows.extend(pc.get("rows") or [])
            merged_obj["rows"] = all_rows
            for fld in ("taxableTotal", "discountTotal", "cgstTotal", "sgstTotal", "igstTotal", "cessTotal"):
                merged_obj[fld] = 0.0
            for pc in reversed(page_canons):
                if float(pc.get("invoiceTotal") or 0.0) > 0:
                    merged_obj["invoiceTotal"] = pc["invoiceTotal"]
                    merged_obj["roundOff"] = pc.get("roundOff", 0.0)
                    merged_obj["creditNoteTotal"] = pc.get("creditNoteTotal", 0.0)
                    break
        canon_qwen = normalize_canonical_dict(
            merged_obj,
            "\n\n".join(qwen_replies),
            qr_einv,
            qr_upi_meta=qr_upi_meta,
            known_client_gstin=client_gstin,
            known_client_name=client_name,
            direction_hint=direction,
            memory_db=memory_db,
        )

    if canon_qwen.get("invoiceDate") and combined_lighton:
        q_dt = _guard_indian_ddmm_date(str(canon_qwen["invoiceDate"]), combined_lighton)
        base_lo_dt = str((canon_lighton or {}).get("invoiceDate") or "").strip()
        if q_dt and not base_lo_dt and _is_sparse_continuation_html(combined_lighton, canon_lighton) and not _is_date_grounded_in_text(q_dt, combined_lighton):
            q_dt = ""
        canon_qwen["invoiceDate"] = q_dt

    if canon_lighton is not None:
        base_audit_lo = canon_lighton.get("_audit") or audit_invoice_math(
            canon_lighton,
            raw_text=combined_lighton,
            qr_einvoice=qr_einv,
            known_client_gstin=client_gstin,
            direction_hint=direction,
            qr_upi_meta=qr_upi_meta,
        )
        # If primary LightOnOCR is already 100% math-balanced and escalation only ran to recover a missing date,
        # never risk overwriting balanced rows/totals with Qwen vision rows — only merge the recovered header date/fields.
        if (
            base_audit_lo.get("fully_balanced")
            and base_audit_lo.get("missing_invoice_date")
            and bool(str(canon_qwen.get("invoiceDate") or "").strip())
        ):
            final_canon = json.loads(json.dumps(canon_lighton))
            final_canon.pop("_source", None)
            final_canon["invoiceDate"] = _guard_indian_ddmm_date(str(canon_qwen["invoiceDate"]).strip(), combined_lighton)
            if not str(final_canon.get("invoiceNumber") or "").strip() and canon_qwen.get("invoiceNumber"):
                final_canon["invoiceNumber"] = canon_qwen["invoiceNumber"]
        else:
            c_lo = dict(canon_lighton)
            c_lo["_source"] = "lighton"
            canon_qwen["_source"] = "qwen"
            final_canon = merge_consensus(
                [c_lo, canon_qwen],
                qr_einv=qr_einv,
                qr_upi_meta=qr_upi_meta,
                raw_text=combined_lighton,
                known_client_gstin=client_gstin,
                known_client_name=client_name,
                direction_hint=direction,
                memory_db=memory_db,
            )
        engine_used = "Hybrid(LightOnOCR-2-1B+Qwen3-VL-4B)"
        final_raw = combined_lighton + "\n\n===== QWEN3-VL-4B VERIFICATION =====\n" + "\n\n".join(qwen_replies)
    else:
        final_canon = canon_qwen
        engine_used = "Qwen3-VL-4B-P2"
        final_raw = "\n\n".join(qwen_replies)

    meta_fin = final_canon.get("_meta") if isinstance(final_canon.get("_meta"), dict) else {}
    if client_name and not meta_fin.get("known_client_name"):
        meta_fin["known_client_name"] = client_name
    if financial_year:
        meta_fin["financial_year"] = financial_year
    if client_additional_gstins:
        meta_fin["client_additional_gstins"] = client_additional_gstins
    if meta_fin:
        final_canon["_meta"] = meta_fin

    enforce_post_extraction_ground_rules(
        final_canon,
        raw_text=combined_lighton if canon_lighton is not None else "",
        known_client_gstin=client_gstin,
        known_client_name=client_name,
        direction_hint=direction,
        memory_db=memory_db,
    )
    memory_meta = apply_supplier_memory(final_canon, memory_db, client_gstin=client_gstin)
    audit = audit_invoice_math(
        final_canon,
        raw_text=combined_lighton if canon_lighton is not None else "",
        qr_einvoice=qr_einv,
        known_client_gstin=client_gstin,
        known_client_name=client_name,
        direction_hint=direction,
    )
    # v2.10.25: Never auto-persist unconfirmed vision layout rules to supplier_memory.db before explicit user Confirm in AAH.
    return {
        "canonical": final_canon,
        "audit": audit,
        "engineUsed": engine_used,
        "rawOcrText": final_raw,
        "supplierMemory": memory_meta,
    }


def apply_qwen_escalation_to_worker_payload(
    wo: Dict[str, Any],
    *,
    llama_server: Path,
    qwen_model: Path,
    qwen_mmproj: Path,
    work_dir: Path,
    client_gstin: str = "",
    client_name: str = "",
    financial_year: str = "",
    client_additional_gstins: str = "",
    direction: str = "Auto",
    memory_db: str = "",
    threads: int = 8,
    progress_cb: Optional[Any] = None,
    server_session: Optional[Any] = None,
) -> Dict[str, Any]:
    """Upgrade an existing worker_output payload via Qwen3-VL-4B without re-running LightOnOCR."""
    p2_paths = [Path(p) for p in (wo.get("preprocessedImages") or []) if Path(p).is_file()]
    if not p2_paths:
        p2_paths = [Path(p) for p in (wo.get("renderedPageImages") or []) if Path(p).is_file()]
    esc = escalate_with_qwen(
        llama_server=llama_server,
        qwen_model=qwen_model,
        qwen_mmproj=qwen_mmproj,
        p2_paths=p2_paths,
        work_dir=work_dir,
        qr_info=wo.get("qrInfo") or {},
        canon_lighton=wo.get("canonical"),
        combined_lighton=str(wo.get("rawOcrText") or ""),
        client_gstin=client_gstin,
        client_name=client_name,
        financial_year=financial_year,
        client_additional_gstins=client_additional_gstins,
        direction=direction,
        memory_db=memory_db,
        threads=threads,
        progress_cb=progress_cb,
        server_session=server_session,
    )
    wo["canonical"] = esc["canonical"]
    wo["audit"] = esc["audit"]
    wo["engineUsed"] = esc["engineUsed"]
    wo["rawOcrText"] = esc["rawOcrText"]
    wo["supplierMemory"] = esc["supplierMemory"]
    raw_tbls = esc["canonical"].pop("rawTablesHtml", None) if isinstance(esc["canonical"], dict) else None
    if raw_tbls:
        wo["rawTablesHtml"] = list(raw_tbls)
    audit_obj = wo["audit"] if isinstance(wo.get("audit"), dict) else {}
    cross_s1 = audit_obj.get("cross_verification") or {}
    # Full-page Qwen3-VL-4B vision escalation already verified the document; never run a redundant 5th Stage-2 cross-check right after it.
    stage2_meta = {
        "enabled": True,
        "stage1AuditCrossVerified": True,
        "stage1Passed": bool(cross_s1.get("stage1Passed", False)),
        "stage2AiCrossChecked": True,
        "stage2Model": qwen_model.name,
        "stage2Method": "qwen3_vl_4b_vision_verified",
        "agreed": bool(audit_obj.get("fully_balanced")),
        "correctionsApplied": [],
        "aiNotes": (
            "Verified directly by Qwen3-VL-4B vision extraction and Stage-1 math audit."
            if audit_obj.get("fully_balanced")
            else "Qwen3-VL-4B full-page vision extraction completed; skipped redundant compact cross-check."
        ),
        "suspectFieldsRemaining": [] if audit_obj.get("fully_balanced") else list(cross_s1.get("suspectFields") or []),
    }
    audit_obj["two_stage_verification"] = stage2_meta
    audit_obj["needs_ai_crosscheck"] = False
    if isinstance(wo.get("agentPipelineTrace"), dict):
        wo["agentPipelineTrace"]["twoStageVerification"] = stage2_meta
        wo["agentPipelineTrace"]["qwenEscalated"] = True
    return wo


@contextmanager
def _text_server_ctx(
    llama_server: Path,
    text_model: Path,
    log_dir: Path,
    threads: int = 8,
    ctx: int = 8192,
    server_session: Optional[Any] = None,
    mmproj_path: Optional[Path] = None,
):
    """Reuse an already-warm Qwen3-VL-4B (or RemoteLlamaSession / 1.7B) daemon session, or boot one cleanly."""
    if server_session is not None:
        if callable(getattr(server_session, "is_alive", None)) and server_session.is_alive():
            yield server_session
            return
        if getattr(server_session, "proc", None) is not None and server_session.proc.poll() is None:
            yield server_session
            return
    rcfg = get_remote_gpu_config()
    if rcfg:
        yield RemoteLlamaSession(str(rcfg["url"]), role="qwen", api_key=str(rcfg.get("apiKey") or ""))
        return
    eff_mmproj: Optional[str] = None
    if mmproj_path is not None and Path(mmproj_path).is_file():
        eff_mmproj = str(mmproj_path)
    elif "vl" in text_model.name.lower():
        sib = text_model.parent / "mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf"
        if sib.is_file():
            eff_mmproj = str(sib)
    with LlamaServerSession(
        str(llama_server),
        str(text_model),
        eff_mmproj,
        log_dir,
        threads=threads,
        ctx=ctx,
        flash_attn="on",
        no_warmup=True,
        cache_reuse=256,
        kv_quant="q8_0",
    ) as srv:
        yield srv


def _format_qwen_model_tag(text_model: Path) -> str:
    nm = text_model.name.lower()
    if "vl" in nm and "4b" in nm:
        return "Qwen3-VL-4B"
    if "4b" in nm:
        return "Qwen3-4B"
    if "1.7b" in nm:
        return "Qwen3-1.7B"
    return text_model.stem


TEXT_ANALYZER_SYSTEM_PROMPT = (
    "You are an offline GST invoice HTML-to-JSON structure repair engine. "
    "You receive OCR-extracted Markdown/HTML tables plus exact audit errors from a deterministic parser. "
    "Fix swapped Seller vs Buyer GSTINs, shifted/misnamed tax columns (like C/I GST, S/UT GST, C-GST/S-GST, split Qty/Free), "
    "pre-tax discounts, or missing totals ONLY using numbers present in the OCR text. "
    "Return strict valid JSON matching the schema. Keep names & invoice numbers exact. /no_think"
)


def _compact_ocr_for_text_ai(raw_text: str, limit: int = 7500) -> str:
    txt = str(raw_text or "").strip()
    if len(txt) <= limit:
        return txt
    head_len = int(limit * 0.58)
    tail_len = limit - head_len - 32
    return txt[:head_len] + "\n\n... [MIDDLE TRIMMED] ...\n\n" + txt[-tail_len:]


def analyze_html_with_text_ai(
    *,
    llama_server: Path,
    text_model: Path,
    raw_html: str,
    base_canon: Optional[Dict[str, Any]],
    audit: Dict[str, Any],
    work_dir: Path,
    qr_info: Dict[str, Any],
    client_gstin: str = "",
    direction: str = "Auto",
    memory_db: str = "",
    threads: int = 8,
    server_session: Optional[Any] = None,
    mmproj_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Stage 2.5 text-first AI repair on LightOn HTML + automatic self-learning rule synthesis."""
    qr_einv = (qr_info or {}).get("einvoice")
    qr_upi_meta = (qr_info or {}).get("upi_meta")
    seller_obj = (base_canon or {}).get("seller") or {}
    few_shot_hint = build_few_shot_prompt_hint(
        memory_db,
        str(seller_obj.get("gstin") or ""),
        str(seller_obj.get("name") or ""),
        client_gstin=client_gstin,
        raw_text=raw_html,
    )
    blocking = "; ".join(str(x) for x in (audit.get("blocking_issues") or [])[:6])
    cur_summary = {
        "sellerGstin": seller_obj.get("gstin", ""),
        "buyerGstin": ((base_canon or {}).get("buyer") or {}).get("gstin", ""),
        "invoiceNumber": (base_canon or {}).get("invoiceNumber", ""),
        "taxableTotal": (base_canon or {}).get("taxableTotal", 0.0),
        "cgstTotal": (base_canon or {}).get("cgstTotal", 0.0),
        "sgstTotal": (base_canon or {}).get("sgstTotal", 0.0),
        "igstTotal": (base_canon or {}).get("igstTotal", 0.0),
        "invoiceTotal": (base_canon or {}).get("invoiceTotal", 0.0),
        "rowCount": len((base_canon or {}).get("rows") or []),
    }
    user_prompt = (
        f"Known client GSTIN (our firm): {client_gstin or 'Unknown'} | Direction hint: {direction}\n"
        f"Audit blocking errors: {blocking or 'none'}\n"
        f"Current parse summary: {json.dumps(cur_summary, ensure_ascii=False)}\n"
        f"{few_shot_hint}\n\n"
        f"OCR Extracted Document (Markdown + HTML Tables):\n{_compact_ocr_for_text_ai(raw_html)}\n/no_think"
    )

    log_dir = work_dir / "logs"
    with _text_server_ctx(llama_server, text_model, log_dir, threads=threads, ctx=8192, server_session=server_session, mmproj_path=mmproj_path) as srv:
        reply = srv.chat_text(
            TEXT_ANALYZER_SYSTEM_PROMPT,
            user_prompt,
            max_tokens=2000,
            timeout_s=240,
            json_schema=QWEN_INVOICE_JSON_SCHEMA,
        )

    reply_clean = strip_repetitive_terms_loop(reply)
    canon_ai = parse_document_text_to_canonical(
        reply_clean,
        qr_einvoice=qr_einv,
        known_client_gstin=client_gstin,
        direction_hint=direction,
        qr_upi_meta=qr_upi_meta,
        memory_db=memory_db,
    )
    # v2.10.30: Ground Stage 2.5 TextAI invoiceDate & buyer.name against raw_html so sparse continuation pages
    # (like Nandi Page 2 with only Invoice NO + Sl.No 30) never get a hallucinated date or item-name buyer.
    _ai_dt = str(canon_ai.get("invoiceDate") or "").strip()
    _base_dt = str((base_canon or {}).get("invoiceDate") or "").strip()
    if _ai_dt and not _base_dt and raw_html and not _is_date_grounded_in_text(_ai_dt, raw_html):
        canon_ai["invoiceDate"] = ""
    _ai_bname = str((canon_ai.get("buyer") or {}).get("name") or "").strip().lower()
    if _ai_bname:
        _all_rows_chk = list((base_canon or {}).get("rows") or []) + list(canon_ai.get("rows") or [])
        if any(
            _ai_bname == str(rw.get("description") or "").strip().lower()
            or (len(_ai_bname) >= 8 and _ai_bname in str(rw.get("description") or "").strip().lower())
            for rw in _all_rows_chk
        ):
            if isinstance(canon_ai.get("buyer"), dict):
                canon_ai["buyer"]["name"] = ""
    if base_canon is not None:
        c_base = dict(base_canon)
        c_base["_source"] = "lighton"
        canon_ai["_source"] = "text_ai"
        merged_canon = merge_consensus(
            [c_base, canon_ai],
            qr_einv=qr_einv,
            qr_upi_meta=qr_upi_meta,
            raw_text=raw_html,
            known_client_gstin=client_gstin,
            direction_hint=direction,
            memory_db=memory_db,
        )
    else:
        merged_canon = canon_ai

    enforce_post_extraction_ground_rules(
        merged_canon,
        raw_text=raw_html,
        known_client_gstin=client_gstin,
        direction_hint=direction,
        memory_db=memory_db,
    )
    memory_meta = apply_supplier_memory(merged_canon, memory_db, client_gstin=client_gstin)
    merged_audit = audit_invoice_math(
        merged_canon,
        raw_text=raw_html,
        qr_einvoice=qr_einv,
        known_client_gstin=client_gstin,
        direction_hint=direction,
    )
    model_tag = _format_qwen_model_tag(text_model)

    cross_info = merged_audit.get("cross_verification") or {}
    merged_audit["two_stage_verification"] = {
        "enabled": True,
        "stage1AuditCrossVerified": True,
        "stage1Passed": bool(cross_info.get("stage1Passed", True)),
        "stage2AiCrossChecked": True,
        "stage2Model": text_model.name,
        "stage2Method": "full_text_ai_repair",
        "agreed": bool(merged_audit.get("fully_balanced")) and not bool(merged_audit.get("needs_ai_crosscheck")),
        "correctionsApplied": [],
        "suspectFieldsRemaining": list(cross_info.get("suspectFields") or []),
    }

    base_audit = audit if (isinstance(audit, dict) and "fully_balanced" in audit) else audit_invoice_math(base_canon or {}, raw_text=raw_html, qr_einvoice=qr_einv, known_client_gstin=client_gstin, direction_hint=direction)
    improved = math_fitness({**merged_canon, "_audit": merged_audit}) > math_fitness({**(base_canon or {}), "_audit": base_audit})
    # v2.10.25: Do not auto-save unconfirmed Stage 2.5 Text-AI rules before explicit user Confirm in AAH.
    rule_saved: Dict[str, Any] = {"saved": False, "deferredUntilUserConfirm": True}

    return {
        "improved": improved,
        "fullyBalanced": bool(merged_audit.get("fully_balanced")),
        "canonical": merged_canon,
        "audit": merged_audit,
        "engineUsed": f"Hybrid(LightOnOCR-2-1B+{model_tag}-TextAI)",
        "rawReply": reply,
        "supplierMemory": memory_meta,
        "ruleSaved": rule_saved,
    }


CROSS_VERIFY_SYSTEM_PROMPT = (
    "You are Stage-2 Offline AI Cross-Verifier for Indian GST tax invoices. "
    "Independently read ONLY the OCR header, Bill-To/Buyer block, and footer totals/signature below. "
    "Verify Seller Name, Seller GSTIN, Buyer Name, Buyer GSTIN, Invoice Number, Invoice Date, and Grand Total. "
    "NEVER return field labels, vehicle numbers, UDYAM/MSME/PAN/FSSAI numbers, GST prefixes, table column names, "
    "or city/address fragments (like TUMAKUR, APMC YARD) as a Seller or Buyer Name. "
    "Return exact legal firm names visible on the invoice and return strict valid JSON matching the schema. /no_think"
)

QWEN_CROSS_VERIFY_SCHEMA = {
    "type": "object",
    "properties": {
        "sellerName": {"type": "string"},
        "sellerGstin": {"type": "string"},
        "buyerName": {"type": "string"},
        "buyerGstin": {"type": "string"},
        "invoiceNumber": {"type": "string"},
        "invoiceDate": {"type": "string"},
        "invoiceTotal": {"type": "number"},
        "irn": {"type": "string"},
        "ackNo": {"type": "string"},
        "ackDate": {"type": "string"},
        "stage3Accurate": {"type": "boolean"},
        "issueNotes": {"type": "string"},
    },
    "required": [
        "sellerName",
        "sellerGstin",
        "buyerName",
        "buyerGstin",
        "invoiceNumber",
        "invoiceDate",
        "invoiceTotal",
        "stage3Accurate",
        "issueNotes",
    ],
}


def _compact_ocr_for_cross_verify(raw_text: str, head_limit: int = 2800, tail_limit: int = 1400) -> str:
    txt = str(raw_text or "").strip()
    if len(txt) <= head_limit + tail_limit + 64:
        return txt
    return txt[:head_limit] + "\n\n... [LINE ITEMS TRIMMED FOR HEADER/FOOTER CROSS-CHECK] ...\n\n" + txt[-tail_limit:]


def _norm_tokens(s: str) -> set:
    clean = re.sub(r"\b(?:m/s|pvt|private|ltd|limited|co|llp|and)\b", " ", (s or "").lower())
    return {t for t in re.findall(r"[a-z0-9]+", clean) if len(t) >= 2}


def _token_sim(a: str, b: str) -> float:
    ta, tb = _norm_tokens(a), _norm_tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / max(1, min(len(ta), len(tb)))


def _pick_verified_party_name(
    current_name: str,
    independent_name: str,
    ai_name: str,
    suspect_flag: bool,
    raw_flat_lower: str,
    role_label: str,
    corrections: List[str],
) -> str:
    """Reconcile Stage-3 extracted party name against Stage-1 Audit & Stage-2 AI consensus."""
    cur = str(current_name or "").strip()
    ind_clean = clean_party_name_candidate(independent_name)
    ai_clean = clean_party_name_candidate(ai_name)
    cur_bad, _ = is_suspicious_party_name(cur) if cur else (True, "empty")

    def _is_grounded(cand: str) -> bool:
        toks = _norm_tokens(cand)
        return bool(toks and sum(1 for t in toks if t in raw_flat_lower) >= max(1, len(toks) // 2))

    # 1. If current value is empty or suspicious noise/city/prefix, pick grounded clean AI or Audit name
    if cur_bad:
        for cand, src in ((ai_clean, "Qwen3-1.7B AI"), (ind_clean, "Audit Agent")):
            if cand and (not raw_flat_lower or _is_grounded(cand) or src == "Audit Agent"):
                if cand.lower() != cur.lower():
                    corrections.append(f"{role_label}: '{cur or '<empty>'}' -> '{cand}' ({src})")
                return cand
        return cur

    # 2. If Stage-1 Audit flagged current name as suspect AND AI agrees closely with Stage-1 Audit (2-of-3 consensus)
    if suspect_flag and ai_clean and ind_clean:
        if _token_sim(ai_clean, ind_clean) >= 0.45 and _token_sim(ai_clean, cur) < 0.45:
            corrections.append(f"{role_label}: '{cur}' -> '{ai_clean}' (2-of-3 Audit+AI consensus)")
            return ai_clean

    # 3. If Stage-3 name is not grounded in raw OCR while AI found a cleanly grounded legal name
    if raw_flat_lower and not _is_grounded(cur) and ai_clean and _is_grounded(ai_clean):
        corrections.append(f"{role_label}: '{cur}' -> '{ai_clean}' (grounded AI verification)")
        return ai_clean

    return cur


def _crop_native_header_data_url(image_path: Optional[str], work_dir: Path) -> str:
    """Crop the top 32% header directly from the upright source image at crisp native resolution (up to 1500px wide)
    so Round-3 Qwen3-VL-4B can read exact Invoice No, Invoice Date, GSTIN, IRN, Ack No & Ack Date pixels."""
    if not image_path:
        return ""
    try:
        p = Path(str(image_path))
        if not p.is_file():
            return ""
        from PIL import Image, ImageOps

        with Image.open(p) as im:
            im_up = ImageOps.exif_transpose(im).convert("RGB")
            w, h = im_up.size
            if w < 120 or h < 120:
                return ""
            crop_h = max(120, int(h * 0.32))
            crop = im_up.crop((0, 0, w, crop_h))
            if crop.width > 1200:
                sc = 1200.0 / float(crop.width)
                crop = crop.resize((1200, max(80, int(crop.height * sc))), Image.Resampling.LANCZOS)
            hdr_dir = work_dir / "header_verify"
            hdr_dir.mkdir(parents=True, exist_ok=True)
            out_p = hdr_dir / f"{p.stem}_hdr32.jpg"
            crop.save(out_p, format="JPEG", quality=90, subsampling=0)
            return img_to_data_url(str(out_p))
    except Exception:
        return ""


def cross_verify_with_text_ai(
    *,
    llama_server: Path,
    text_model: Path,
    raw_html: str,
    canonical: Dict[str, Any],
    audit: Optional[Dict[str, Any]],
    work_dir: Path,
    qr_info: Optional[Dict[str, Any]] = None,
    client_gstin: str = "",
    client_name: str = "",
    financial_year: str = "",
    client_additional_gstins: str = "",
    direction: str = "Auto",
    memory_db: str = "",
    threads: int = 8,
    server_session: Optional[Any] = None,
    mmproj_path: Optional[Path] = None,
    header_image_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Stage-2 Verification Pass: Run compact Qwen3-VL-4B (or text model) header/party/totals cross-check
    and reconcile Stage-3 extraction, Stage-1 Audit independent extraction, and Stage-2 AI.
    """
    t0 = time.perf_counter()
    model_tag = _format_qwen_model_tag(text_model)
    qr_einv = (qr_info or {}).get("einvoice")
    qr_upi_meta = (qr_info or {}).get("upi_meta")
    canon = json.loads(json.dumps(canonical or {}))
    seller_obj = dict(canon.get("seller") or {})
    buyer_obj = dict(canon.get("buyer") or {})

    cross_s1 = (audit or {}).get("cross_verification") if isinstance(audit, dict) else None
    if not cross_s1:
        cross_s1 = independent_cross_verify_invoice(canon, raw_text=raw_html, qr_einvoice=qr_einv)

    few_shot_hint = ""
    if memory_db:
        try:
            few_shot_hint = build_few_shot_prompt_hint(
                memory_db,
                str(seller_obj.get("gstin") or ""),
                str(seller_obj.get("name") or ""),
                client_gstin=client_gstin,
                raw_text=raw_html,
            )
        except Exception:
            few_shot_hint = ""

    stage3_snap = {
        "sellerName": seller_obj.get("name", ""),
        "sellerGstin": seller_obj.get("gstin", ""),
        "buyerName": buyer_obj.get("name", ""),
        "buyerGstin": buyer_obj.get("gstin", ""),
        "invoiceNumber": canon.get("invoiceNumber", ""),
        "invoiceDate": canon.get("invoiceDate", ""),
        "invoiceTotal": canon.get("invoiceTotal", 0.0),
    }
    stage1_snap = {
        "stage1Passed": bool(cross_s1.get("stage1Passed", True)),
        "independentSellerName": cross_s1.get("independentSellerName", ""),
        "independentBuyerName": cross_s1.get("independentBuyerName", ""),
        "independentInvoiceNumber": cross_s1.get("independentInvoiceNumber", ""),
        "independentInvoiceTotal": cross_s1.get("independentInvoiceTotal", 0.0),
        "suspectFields": list(cross_s1.get("suspectFields") or []),
        "mismatches": list(cross_s1.get("mismatches") or []),
    }

    user_prompt = (
        f"Known client GSTIN (our firm): {client_gstin or 'Unknown'} | Direction hint: {direction}\n"
        f"Stage-3 Extraction: {json.dumps(stage3_snap, ensure_ascii=False)}\n"
        f"Stage-1 Audit Agent Independent Findings: {json.dumps(stage1_snap, ensure_ascii=False)}\n"
        f"{few_shot_hint}\n\n"
        f"OCR Header & Footer Excerpt:\n{_compact_ocr_for_cross_verify(raw_html)}\n/no_think"
    )

    log_dir = work_dir / "logs"
    used_visual_header = False
    with _text_server_ctx(llama_server, text_model, log_dir, threads=threads, ctx=8192, server_session=server_session, mmproj_path=mmproj_path) as srv:
        has_vision_cap = bool(
            hasattr(srv, "chat_image")
            and (
                (mmproj_path is not None and Path(str(mmproj_path)).is_file())
                or bool(getattr(srv, "_remote_gpu_url", "") or getattr(srv, "base_url", ""))
            )
        )
        hdr_data_url = (
            _crop_native_header_data_url(header_image_path, work_dir)
            if (has_vision_cap and not qr_einv and header_image_path)
            else ""
        )
        if hdr_data_url:
            # Omit few_shot_hint on visual header read so Qwen NEVER copies an old example invoice number from memory!
            vis_user_prompt = (
                f"Known client GSTIN (our firm): {client_gstin or 'Unknown'} | Direction hint: {direction}\n"
                f"Stage-3 Extraction: {json.dumps(stage3_snap, ensure_ascii=False)}\n"
                f"OCR Header Excerpt:\n{_compact_ocr_for_cross_verify(raw_html)[:1800]}\n/no_think"
            )
            vis_prompt = (
                f"{CROSS_VERIFY_SYSTEM_PROMPT}\n\n"
                "IMPORTANT: A crisp high-resolution photograph of the invoice header is attached.\n"
                "Read Invoice Number, Invoice Date, Seller GSTIN, Buyer GSTIN, 64-character hex IRN, Ack No, and Ack Date "
                "DIRECTLY from the photograph pixels. Do NOT copy OCR digit typos or extra/missing digits.\n"
                "If a field like Ack No or IRN is not printed on the photograph, return empty string \"\" for it.\n\n"
                f"{vis_user_prompt}"
            )
            try:
                reply = srv.chat_image(
                    hdr_data_url,
                    vis_prompt,
                    max_tokens=360,
                    timeout_s=180,
                    json_schema=QWEN_CROSS_VERIFY_SCHEMA,
                )
                used_visual_header = True
            except Exception:
                reply = srv.chat_text(
                    CROSS_VERIFY_SYSTEM_PROMPT,
                    user_prompt,
                    max_tokens=260,
                    timeout_s=180,
                    json_schema=QWEN_CROSS_VERIFY_SCHEMA,
                )
        else:
            reply = srv.chat_text(
                CROSS_VERIFY_SYSTEM_PROMPT,
                user_prompt,
                max_tokens=260,
                timeout_s=180,
                json_schema=QWEN_CROSS_VERIFY_SCHEMA,
            )

    m_json = re.search(r"\{.*\}", reply, re.DOTALL)
    ai_obj = json.loads(m_json.group(0) if m_json else reply)
    if not isinstance(ai_obj, dict):
        ai_obj = {}

    raw_flat_lower = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", raw_html or "")).lower()
    suspect_set = set(cross_s1.get("suspectFields") or [])
    corrections: List[str] = []

    new_seller_name = _pick_verified_party_name(
        str(seller_obj.get("name") or ""),
        str(cross_s1.get("independentSellerName") or ""),
        str(ai_obj.get("sellerName") or ""),
        "seller.name" in suspect_set,
        raw_flat_lower,
        "seller.name",
        corrections,
    )
    new_buyer_name = _pick_verified_party_name(
        str(buyer_obj.get("name") or ""),
        str(cross_s1.get("independentBuyerName") or ""),
        str(ai_obj.get("buyerName") or ""),
        "buyer.name" in suspect_set,
        raw_flat_lower,
        "buyer.name",
        corrections,
    )

    if new_seller_name and new_seller_name != seller_obj.get("name"):
        seller_obj["name"] = new_seller_name
    if new_buyer_name and (not new_buyer_name.lower() == (seller_obj.get("name") or "").lower()):
        if new_buyer_name != buyer_obj.get("name"):
            buyer_obj["name"] = new_buyer_name

    # Repair invalid/missing GSTINs from AI only if Mod-36 checksum validates cleanly
    ai_s_gst = re.sub(r"[^A-Za-z0-9]", "", str(ai_obj.get("sellerGstin") or "").upper())
    cur_s_gst = str(seller_obj.get("gstin") or "").upper()
    if not is_valid_gstin(cur_s_gst) and len(ai_s_gst) >= 14:
        rep_s, ok_s, _ = repair_gstin(ai_s_gst)
        if ok_s and (used_visual_header or rep_s in raw_flat_lower.upper()):
            corrections.append(f"seller.gstin: '{cur_s_gst or '<empty>'}' -> '{rep_s}' ({model_tag} {'Visual' if used_visual_header else 'AI'})")
            seller_obj["gstin"] = rep_s

    ai_b_gst = re.sub(r"[^A-Za-z0-9]", "", str(ai_obj.get("buyerGstin") or "").upper())
    cur_b_gst = str(buyer_obj.get("gstin") or "").upper()
    if not is_valid_gstin(cur_b_gst) and len(ai_b_gst) >= 14:
        rep_b, ok_b, _ = repair_gstin(ai_b_gst)
        if ok_b and rep_b != seller_obj.get("gstin") and (used_visual_header or rep_b in raw_flat_lower.upper()):
            corrections.append(f"buyer.gstin: '{cur_b_gst or '<empty>'}' -> '{rep_b}' ({model_tag} {'Visual' if used_visual_header else 'AI'})")
            buyer_obj["gstin"] = rep_b

    canon["seller"] = seller_obj
    canon["buyer"] = buyer_obj

    qr_locked_inv = bool(
        (isinstance(qr_einv, dict) and str(qr_einv.get("DocNo") or "").strip())
        or (isinstance(qr_upi_meta, dict) and str(qr_upi_meta.get("invoiceNo") or "").strip())
    )
    ai_inv_no = str(ai_obj.get("invoiceNumber") or "").strip()
    cur_inv_no = str(canon.get("invoiceNumber") or "").strip()
    _inv_hfold = str.maketrans({"1": "I", "L": "I", "0": "O", "5": "S", "8": "B"})
    _inv_homoglyph_only = bool(
        cur_inv_no
        and ai_inv_no
        and re.sub(r"[^A-Z0-9]", "", cur_inv_no.upper()).translate(_inv_hfold)
        == re.sub(r"[^A-Z0-9]", "", ai_inv_no.upper()).translate(_inv_hfold)
    )
    _inv_from_few_shot_leak = bool(
        few_shot_hint
        and ai_inv_no
        and len(ai_inv_no) >= 5
        and ai_inv_no.upper() in few_shot_hint.upper()
        and ai_inv_no.upper() not in raw_flat_lower.upper()
    )
    _vis_inv_plausible = bool(
        used_visual_header
        and not qr_locked_inv
        and not _inv_from_few_shot_leak
        and ai_inv_no
        and 3 <= len(ai_inv_no) <= 32
        and sum(1 for ch in ai_inv_no if ch.isdigit()) >= 2
        and not re.search(r"\b(?:invoice|bill|date|gstin|irn|page|total)\b", ai_inv_no, re.IGNORECASE)
        and (
            not cur_inv_no
            or (
                ai_inv_no.upper() != cur_inv_no.upper()
                and not _inv_homoglyph_only
            )
        )
    )
    if _vis_inv_plausible:
        corrections.append(f"invoiceNumber: '{cur_inv_no or '<empty>'}' -> '{ai_inv_no}' (Visual Header AI)")
        canon["invoiceNumber"] = ai_inv_no
    elif (
        ai_inv_no
        and not qr_locked_inv
        and not _inv_homoglyph_only
        and (not cur_inv_no or ("invoiceNumber" in suspect_set and str(cross_s1.get("independentInvoiceNumber") or "").upper() == ai_inv_no.upper()))
    ):
        if len(ai_inv_no) >= 2 and ai_inv_no != cur_inv_no:
            corrections.append(f"invoiceNumber: '{cur_inv_no or '<empty>'}' -> '{ai_inv_no}' (AI cross-check)")
            canon["invoiceNumber"] = ai_inv_no

    # Recover 64-char hex IRN (or 58-65 char creased/partial IRN when OCR missed it completely), Ack No, and Ack Date
    if used_visual_header:
        ai_irn_clean = re.sub(r"[^0-9a-fA-F]", "", str(ai_obj.get("irn") or "")).lower()
        cur_irn_clean = re.sub(r"[^0-9a-fA-F]", "", str(canon.get("irn") or "")).lower()
        if len(ai_irn_clean) == 64 and len(cur_irn_clean) != 64 and re.search(r"[0-9]", ai_irn_clean) and re.search(r"[a-f]", ai_irn_clean):
            canon["irn"] = ai_irn_clean
            corrections.append(f"irn: recovered 64-char IRN from Visual Header AI")
        elif (
            58 <= len(ai_irn_clean) <= 65
            and not cur_irn_clean
            and re.search(r"[0-9]", ai_irn_clean)
            and re.search(r"[a-f]", ai_irn_clean)
        ):
            canon["irn"] = ai_irn_clean
            corrections.append(f"irn: recovered {len(ai_irn_clean)}/64-char IRN from Visual Header AI (check creased/missing char)")
        ai_ack_clean = re.sub(r"[^0-9]", "", str(ai_obj.get("ackNo") or ""))
        if 10 <= len(ai_ack_clean) <= 20 and not str(canon.get("ackNo") or "").strip():
            canon["ackNo"] = ai_ack_clean
            corrections.append(f"ackNo: recovered '{ai_ack_clean}' from Visual Header AI")
        ai_ack_dt = _guard_indian_ddmm_date(str(ai_obj.get("ackDate") or "").strip(), raw_html)
        if ai_ack_dt and not str(canon.get("ackDate") or "").strip():
            canon["ackDate"] = ai_ack_dt
            corrections.append(f"ackDate: recovered '{ai_ack_dt}' from Visual Header AI")

    ai_inv_dt = _guard_indian_ddmm_date(str(ai_obj.get("invoiceDate") or "").strip(), raw_html)
    if ai_inv_dt and not str(canon.get("invoiceDate") or "").strip():
        if used_visual_header or not raw_html or _is_date_grounded_in_text(ai_inv_dt, raw_html):
            canon["invoiceDate"] = ai_inv_dt

    meta_xv = canon.get("_meta") if isinstance(canon.get("_meta"), dict) else {}
    if client_name and not meta_xv.get("known_client_name"):
        meta_xv["known_client_name"] = client_name
    if financial_year:
        meta_xv["financial_year"] = financial_year
    if client_additional_gstins:
        meta_xv["client_additional_gstins"] = client_additional_gstins
    if meta_xv:
        canon["_meta"] = meta_xv

    canon = normalize_canonical_dict(
        canon,
        raw_html,
        qr_einv,
        qr_upi_meta=qr_upi_meta,
        known_client_gstin=client_gstin,
        known_client_name=client_name,
        direction_hint=direction,
        memory_db=memory_db,
    )
    memory_meta = apply_supplier_memory(canon, memory_db, client_gstin=client_gstin) if memory_db else {
        "profileFound": False,
        "gstin": str((canon.get("seller") or {}).get("gstin") or ""),
        "canonicalName": str((canon.get("seller") or {}).get("name") or ""),
        "confirmedCount": 0,
        "preferredDirection": "",
        "preferredRecognitionMode": "",
        "appliedRules": [],
    }
    updated_audit = audit_invoice_math(
        canon,
        raw_text=raw_html,
        qr_einvoice=qr_einv,
        known_client_gstin=client_gstin,
        known_client_name=client_name,
        direction_hint=direction,
        qr_upi_meta=qr_upi_meta,
    )
    canon.pop("_audit", None)
    post_cross = updated_audit.get("cross_verification") or {}

    # v2.10.25: Do not auto-save unconfirmed Stage 2 rules before explicit user Confirm in AAH.
    rule_saved: Dict[str, Any] = {"saved": False, "deferredUntilUserConfirm": True}

    stage2_meta = {
        "enabled": True,
        "stage1AuditCrossVerified": True,
        "stage1Passed": bool(cross_s1.get("stage1Passed", True)),
        "stage2AiCrossChecked": True,
        "stage2Model": text_model.name,
        "stage2Method": "visual_header_crop_crosscheck" if used_visual_header else "compact_header_footer_crosscheck",
        "agreed": (
            bool(updated_audit.get("fully_balanced"))
            and bool(post_cross.get("stage1Passed", True))
            and not bool(post_cross.get("crossBlocking"))
            and bool(ai_obj.get("stage3Accurate", True) or corrections)
        ),
        "correctionsApplied": corrections,
        "aiNotes": str(ai_obj.get("issueNotes") or "").strip()[:240],
        "suspectFieldsRemaining": list(post_cross.get("suspectFields") or []),
        "elapsedSec": round(time.perf_counter() - t0, 2),
    }
    updated_audit["two_stage_verification"] = stage2_meta
    if not post_cross.get("suspectFields"):
        updated_audit["needs_ai_crosscheck"] = not bool(updated_audit.get("fully_balanced"))

    return {
        "verified": bool(updated_audit.get("fully_balanced")),
        "agreed": stage2_meta["agreed"],
        "correctionsApplied": corrections,
        "stage1Passed": stage2_meta["stage1Passed"],
        "canonical": canon,
        "audit": updated_audit,
        "engineUsed": f"Hybrid(LightOnOCR-2-1B+2Stage-Audit+{model_tag})",
        "supplierMemory": memory_meta,
        "ruleSaved": rule_saved,
        "twoStageVerification": stage2_meta,
    }


def is_partial_continuation_payload(payload_dict: Dict[str, Any]) -> bool:
    """Detect mid-invoice continuation pages (e.g. Page 2 of 2 without full summary) that should not trigger full-bill escalation."""
    audit_pl = payload_dict.get("audit") or {}
    if audit_pl.get("bad_rows"):
        return False
    raw_pl = payload_dict.get("rawOcrText") or ""
    canon_pl = payload_dict.get("canonical") or {}
    pages_cnt = len(payload_dict.get("renderedPageImages") or [])
    inv_tot_pl = float(canon_pl.get("invoiceTotal") or 0.0)
    tx_tax_pl = (
        float(canon_pl.get("taxableTotal") or 0.0)
        + float(canon_pl.get("cgstTotal") or 0.0)
        + float(canon_pl.get("sgstTotal") or 0.0)
        + float(canon_pl.get("igstTotal") or 0.0)
    )
    blk_pl = " ".join(str(b).lower() for b in (audit_pl.get("blocking_issues") or []))
    m_first_row = re.search(r"<tbody[^>]*>\s*<tr[^>]*>\s*<td[^>]*>\s*(\d{1,3})\s*\.?\s*</td>", raw_pl, re.IGNORECASE)
    first_sl_no = int(m_first_row.group(1)) if m_first_row else 0
    is_cont_by_rowno = bool(first_sl_no >= 2 and inv_tot_pl > max(100.0, tx_tax_pl * 1.5))
    # v2.10.31: Headerless Page 2+ continuation (e.g. SL 30 with missing invoice date / seller GSTIN / party collision)
    # cannot be "fixed" by running 4 band OCRs + Qwen3-VL-4B because the header is physically on Page 1.
    is_headerless_cont_page = bool(
        pages_cnt <= 1
        and audit_pl.get("row_count", 0) >= 1
        and first_sl_no >= 5
        and (
            not audit_pl.get("seller_gstin_valid")
            or bool(audit_pl.get("missing_invoice_date"))
            or "collide" in blk_pl
        )
    )
    if is_headerless_cont_page:
        return True
    has_page2plus = bool(re.search(r"\bpage\s*[2-9]\s*(?:of|/)\s*[2-9]\b", raw_pl, re.IGNORECASE))
    if pages_cnt <= 1 and has_page2plus and (audit_pl.get("row_count", 0) == 0 or not audit_pl.get("fully_balanced")):
        return True
    if pages_cnt <= 1 and re.search(r"\bpage\s*1\s*(?:of|/)\s*[2-9]\b", raw_pl, re.IGNORECASE) and inv_tot_pl <= 0.0:
        return True
    return (
        pages_cnt <= 1
        and audit_pl.get("row_count", 0) > 0
        and (
            (inv_tot_pl <= 0.0 and bool(re.search(r"\b(?:cont\.?\s*page\s*\d+|page\s*1\s*(?:of|/)\s*[2-9]|carry\s*forward|to\s+be\s+continued)\b", raw_pl, re.IGNORECASE)))
            or ("printed grand total was not found" in blk_pl and bool(re.search(r"\b(?:cont\.?\s*page\s*\d+|page\s*1\s*(?:of|/)\s*[2-9]|carry\s*forward|to\s+be\s+continued)\b", raw_pl, re.IGNORECASE)))
            or (inv_tot_pl > tx_tax_pl + 1.0 and (has_page2plus or is_cont_by_rowno))
        )
    )


def should_attempt_stage25_text_ai(
    audit: Optional[Dict[str, Any]],
    raw_html: str,
    canonical: Optional[Dict[str, Any]] = None,
    trace: Optional[Dict[str, Any]] = None,
) -> bool:
    """Return True only when OCR text actually contains enough structure/tokens for text-only Qwen repair and has not already run."""
    if isinstance(trace, dict) and (trace.get("stage25Attempted") or trace.get("textAiAnalyzed")):
        return False
    audit_obj = audit or {}
    if audit_obj.get("fully_balanced"):
        return False
    raw = str(raw_html or "").strip()
    if len(raw) < 200 or audit_obj.get("truncated") or int(audit_obj.get("row_count") or 0) <= 0:
        return False
    # If Seller GSTIN failed solely because OCR omitted any 14-15 char GSTIN pattern, only Vision (Qwen3-VL-4B) can see it.
    if not audit_obj.get("seller_gstin_valid") and audit_obj.get("grand_balanced") and audit_obj.get("taxable_match"):
        if not re.search(r"[0-9]{2}[A-Z0-9]{12,13}", re.sub(r"[^A-Z0-9]", "", raw.upper())):
            return False
    # If all math/totals/GSTINs pass and ONLY invoiceNumber is missing, check if header tokens exist before re-generating all rows.
    if (
        audit_obj.get("taxable_match")
        and audit_obj.get("tax_match")
        and audit_obj.get("grand_balanced")
        and not audit_obj.get("bad_rows")
        and audit_obj.get("seller_gstin_valid")
        and audit_obj.get("buyer_gstin_valid")
        and canonical is not None
        and not str(canonical.get("invoiceNumber") or "").strip()
    ):
        hdr_slice = re.sub(r"<[^>]+>", " ", raw[:2800])
        if not re.search(r"\b(?:inv(?:oice)?|bill|memo|voucher|doc)\b", hdr_slice, re.IGNORECASE):
            return False
    return True


def apply_text_ai_repair_to_worker_payload(
    wo: Dict[str, Any],
    *,
    llama_server: Path,
    text_model: Path,
    work_dir: Path,
    client_gstin: str = "",
    direction: str = "Auto",
    memory_db: str = "",
    threads: int = 8,
    server_session: Optional[LlamaServerSession] = None,
    mmproj_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run Stage 2.5 Qwen3-1.7B repair against an existing worker_output payload, optionally reusing a warm session."""
    raw_pl = str(wo.get("rawOcrText") or "").strip()
    audit_pl = wo.get("audit") or {}
    trace_pl = wo.get("agentPipelineTrace") if isinstance(wo.get("agentPipelineTrace"), dict) else None
    if not should_attempt_stage25_text_ai(audit_pl, raw_pl, wo.get("canonical"), trace=trace_pl):
        return {"improved": False, "fullyBalanced": False, "skipped": True}
    if not isinstance(wo.get("agentPipelineTrace"), dict):
        wo["agentPipelineTrace"] = {}
    wo["agentPipelineTrace"]["stage25Attempted"] = True
    res = analyze_html_with_text_ai(
        llama_server=llama_server,
        text_model=text_model,
        raw_html=raw_pl,
        base_canon=wo.get("canonical"),
        audit=audit_pl,
        work_dir=work_dir,
        qr_info=wo.get("qrInfo") or {},
        client_gstin=client_gstin,
        direction=direction,
        memory_db=memory_db,
        threads=threads,
        server_session=server_session,
        mmproj_path=mmproj_path,
    )
    if res.get("fullyBalanced") or res.get("improved"):
        wo["canonical"] = res["canonical"]
        wo["audit"] = res["audit"]
        wo["engineUsed"] = res["engineUsed"]
        wo["supplierMemory"] = res["supplierMemory"]
        trace = wo.get("agentPipelineTrace")
        if isinstance(trace, dict):
            trace["textAiAnalyzed"] = True
            trace["selfLearnedRuleSaved"] = bool((res.get("ruleSaved") or {}).get("saved"))
    return res


def apply_two_stage_cross_verify_to_worker_payload(
    wo: Dict[str, Any],
    *,
    llama_server: Path,
    text_model: Path,
    work_dir: Path,
    client_gstin: str = "",
    client_name: str = "",
    financial_year: str = "",
    client_additional_gstins: str = "",
    direction: str = "Auto",
    memory_db: str = "",
    threads: int = 8,
    server_session: Optional[LlamaServerSession] = None,
    mmproj_path: Optional[Path] = None,
    header_image_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Run compact Stage-2 Qwen3-VL-4B (with crisp native header crop vision when NIC QR is absent) cross-check."""
    eff_hdr_img = header_image_path
    if not eff_hdr_img:
        for cand_list in (wo.get("preprocessedImages"), wo.get("renderedPageImages")):
            if isinstance(cand_list, list) and cand_list and Path(str(cand_list[0])).is_file():
                eff_hdr_img = str(cand_list[0])
                break
    xv = cross_verify_with_text_ai(
        llama_server=llama_server,
        text_model=text_model,
        raw_html=str(wo.get("rawOcrText") or ""),
        canonical=wo.get("canonical") or {},
        audit=wo.get("audit") or {},
        work_dir=work_dir,
        qr_info=wo.get("qrInfo") or {},
        client_gstin=client_gstin,
        client_name=client_name,
        financial_year=financial_year,
        client_additional_gstins=client_additional_gstins,
        direction=direction,
        memory_db=memory_db,
        threads=threads,
        server_session=server_session,
        mmproj_path=mmproj_path,
        header_image_path=eff_hdr_img,
    )
    wo["canonical"] = xv["canonical"]
    wo["audit"] = xv["audit"]
    wo["supplierMemory"] = xv["supplierMemory"]
    cur_eng = str(wo.get("engineUsed") or "")
    if xv["correctionsApplied"] or "2Stage-Audit" not in cur_eng:
        wo["engineUsed"] = xv["engineUsed"]
    raw_tbls = xv["canonical"].pop("rawTablesHtml", None) if isinstance(xv["canonical"], dict) else None
    if raw_tbls:
        wo["rawTablesHtml"] = list(raw_tbls)
    trace = wo.get("agentPipelineTrace")
    if isinstance(trace, dict):
        trace["twoStageVerification"] = xv["twoStageVerification"]
        trace["selfLearnedRuleSaved"] = bool((xv.get("ruleSaved") or {}).get("saved")) or bool(trace.get("selfLearnedRuleSaved"))
    return wo


TABLE_HELPER_PROMPT = "Table Recognition:"
TABLE_HELPER_MAX_TOKENS = 6144
_ITEM_TABLE_HDR_RE = re.compile(r"\b(?:hsn|sac|qty|quantity|rate|taxable|description|particular|product|item)\b", re.IGNORECASE)
_TABLE_ASSIST_CUE_RE = re.compile(r"\b(?:hsn|sac|taxable|qty|quantity|rate|amount|cgst|sgst)\b", re.IGNORECASE)


def resolve_table_helper_model_paths(llama_server: Optional[Path] = None) -> tuple[Optional[Path], Optional[Path]]:
    """Locate GLM-OCR table-helper GGUF + mmproj model pair if installed."""
    candidates: List[Path] = []
    if llama_server:
        try:
            srv_p = Path(llama_server).resolve()
            candidates.append(srv_p.parent.parent / "models" / "glm-ocr")
        except Exception:
            pass
    here = Path(__file__).resolve()
    candidates.extend(
        [
            here.parent.parent / "Runtime" / "models" / "glm-ocr",
            Path(r"C:\AccountingAutomationHub\InvoiceVisionChild\Runtime\models\glm-ocr"),
            Path(r"C:\Users\welcome\.gemini\antigravity\scratch\InvoiceOcrLab\models\glm-ocr"),
        ]
    )
    for d in candidates:
        m = d / "GLM-OCR-Q8_0.gguf"
        mm = d / "mmproj-GLM-OCR-Q8_0.gguf"
        try:
            if m.is_file() and mm.is_file() and m.stat().st_size >= 10_000_000 and mm.stat().st_size >= 10_000_000:
                return m, mm
        except Exception:
            continue
    return None, None


def classify_disagreement_regions(
    audit: Optional[Dict[str, Any]],
    canonical: Optional[Dict[str, Any]],
    raw_text: str = "",
) -> Dict[str, bool]:
    """Identify which page region(s) — header, table, and/or footer — actually have errors or disagreements."""
    aud = audit or {}
    canon = canonical or {}
    if aud.get("fully_balanced") and not aud.get("needs_ai_crosscheck") and not (aud.get("bad_rows") or []):
        return {"header": False, "table": False, "footer": False}

    xv = aud.get("cross_verification") or {}
    suspects = [str(s).lower() for s in (xv.get("suspectFields") or [])]
    blocking = " ".join(str(b).lower() for b in (aud.get("blocking_issues") or []))
    row_cnt = int(aud.get("row_count") or 0)
    bad_rows = aud.get("bad_rows") or []
    tx_ok = bool(aud.get("taxable_match", True))
    tax_ok = bool(aud.get("tax_match", True))
    grand_ok = bool(aud.get("grand_balanced", True))
    slab_ok = bool(aud.get("slab_match", True))
    words_ok = bool(aud.get("words_match", True))

    buyer_gstin = str((canon.get("buyer") or {}).get("gstin") or "").strip()
    header_needed = bool(
        not aud.get("seller_gstin_valid")
        or (buyer_gstin and not aud.get("buyer_gstin_valid"))
        or aud.get("missing_invoice_date")
        or not str(canon.get("invoiceNumber") or "").strip()
        or any(k in sf for sf in suspects for k in ("seller", "buyer", "invoicenumber", "invoicedate", "gstin", "party"))
        or any(k in blocking for k in ("seller gstin", "client gstin", "counterparty name"))
    )

    grand_missing_only = (
        not grand_ok
        and row_cnt > 0
        and not bad_rows
        and tx_ok
        and tax_ok
        and ("printed grand total was not found" in blocking or float(canon.get("invoiceTotal") or 0.0) <= 0.0)
    )
    table_needed = bool(
        row_cnt == 0
        or bad_rows
        or not tx_ok
        or not tax_ok
        or (not grand_ok and not grand_missing_only)
    )

    footer_needed = bool(
        not words_ok
        or "printed grand total" in blocking
        or "amount-in-words" in blocking
        or (not slab_ok and row_cnt > 0 and not bad_rows)
        or (not grand_ok and row_cnt > 0 and not bad_rows and tx_ok and tax_ok)
    )
    return {"header": header_needed, "table": table_needed, "footer": footer_needed}


def should_attempt_table_helper(
    audit: Optional[Dict[str, Any]],
    raw_text: str,
    canonical: Optional[Dict[str, Any]] = None,
) -> bool:
    """Run auxiliary table helper only when the bill has table cues and an actual table/row/tax discrepancy."""
    aud = audit or {}
    if aud.get("fully_balanced") and not (aud.get("bad_rows") or []):
        return False
    regions = classify_disagreement_regions(aud, canonical, raw_text)
    if not regions.get("table"):
        return False
    raw_s = str(raw_text or "")
    has_table_cue = (
        "<table" in raw_s.lower()
        or int(aud.get("row_count") or 0) > 0
        or len((canonical or {}).get("rows") or []) > 0
        or bool(_TABLE_ASSIST_CUE_RE.search(raw_s))
    )
    return has_table_cue


def _extract_clean_helper_tables(helper_text: str) -> List[str]:
    ht = str(helper_text or "").strip()
    if not ht:
        return []
    ht = re.sub(r"^```(?:html|xml)?\s*", "", ht, flags=re.IGNORECASE).strip()
    ht = re.sub(r"\s*```$", "", ht).strip()

    tables: List[str] = []
    last_end = 0
    for m in re.finditer(r"<table\b[^>]*>.*?</table>", ht, flags=re.IGNORECASE | re.DOTALL):
        tables.append(m.group(0).strip())
        last_end = m.end()

    tail = ht[last_end:]
    m_open = re.search(r"<table\b[^>]*>.*", tail, flags=re.IGNORECASE | re.DOTALL)
    if m_open:
        frag = m_open.group(0).strip()
        frag = re.sub(r"<[^>]*$", "", frag).strip()
        low = frag.lower()
        last_tr = max(low.rfind("<tr"), low.rfind("</tr>"))
        if low.rfind("<td") > low.rfind("</td>") and low.rfind("<td") >= last_tr:
            frag += "</td>"
        if low.rfind("<tr") > low.rfind("</tr>"):
            frag += "</tr>"
        frag += "</table>"
        if "<tr" in frag.lower():
            tables.append(frag)
    return tables


_FOOTER_TABLE_MARKER_RE = re.compile(
    r"(?:round\s*[-]?\s*off|net\s+amount\s+payable|net\s+invoice\s+am(?:oun)?t|grand\s+total|"
    r"scheme\s+discount|total\s+scheme\s+discount|tax\s+summary|hsn\s*/\s*sac\s+summary|"
    r"hsn[-\s]*wise\s+summary|amount\s+chargeable)",
    re.IGNORECASE,
)


def _is_footer_or_summary_table(tbl_html: str) -> bool:
    low = str(tbl_html or "").lower()
    if not low:
        return True
    has_item_hdr = bool(_ITEM_TABLE_HDR_RE.search(tbl_html))
    has_strong_item_cols = bool(
        re.search(
            r"<th[^>]*>[^<]*(?:sr\.?\s*no|sl\.?\s*no|sku\s+desc|description\s+of\s+goods|item\s+name|particulars)[^<]*</th>",
            tbl_html,
            re.IGNORECASE,
        )
    )
    if _FOOTER_TABLE_MARKER_RE.search(low) and not has_strong_item_cols:
        return True
    if not has_item_hdr:
        return True
    return False


def _preserve_leading_header_rows(target_tbl_html: str, replacement_html: str) -> str:
    """When OCR merges the entire page (invoice header, GSTIN, Invoice No, top Tax Summary/Credit Note)
    and the item table inside a single <table>, preserve every leading row before the item-table header row
    so GLM-OCR item-table replacement never wipes out Seller/Buyer/GSTIN/InvoiceNo/CreditNote."""
    trs = list(re.finditer(r"<tr\b[^>]*>.*?</tr>", target_tbl_html, flags=re.IGNORECASE | re.DOTALL))
    if len(trs) < 3:
        return ""
    item_hdr_idx: Optional[int] = None
    for idx, m_tr in enumerate(trs):
        row_txt = re.sub(r"<[^>]+>", " ", m_tr.group(0)).lower()
        row_txt = re.sub(r"\s+", " ", row_txt).strip()
        if re.search(r"\b(?:registered\s+name|tax\s+invoice|invoice\s*no|customer\s+name|gstin|bill\s+to)\b", row_txt):
            continue
        item_hits = sum(
            1
            for pat in (
                r"\b(?:item\s*(?:desc|description|name)|description\s+of\s+goods|product\s+name|particulars)\b",
                r"\b(?:hsn|sac|p\s*code|pcode)\b",
                r"\b(?:mrp|rate|price|upc)\b",
                r"\b(?:qty|quantity|pcs|c\.?\s*pcs|cs)\b",
                r"\b(?:gross|taxable|net\s*amt|cgst|sgst|cst|scst)\b",
            )
            if re.search(pat, row_txt)
        )
        if item_hits >= 3:
            item_hdr_idx = idx
            break
    # Fallback when OCR dropped the item-table header row and jumped straight from invoice header into row '1'
    if item_hdr_idx is None:
        for idx, m_tr in enumerate(trs):
            if idx == 0:
                continue
            cells = [re.sub(r"<[^>]+>", "", c).strip() for _, c in re.findall(r"<(t[hd])\b[^>]*>(.*?)</\1>", m_tr.group(0), flags=re.IGNORECASE | re.DOTALL)]
            if len(cells) >= 6 and cells[0] in ("1", "1.") and any(re.fullmatch(r"\d{6,8}", c) for c in cells[1:5]):
                item_hdr_idx = idx
                break
    if item_hdr_idx is None or item_hdr_idx <= 0:
        return ""
    lead_trs = [m.group(0).strip() for m in trs[:item_hdr_idx]]
    lead_blob = " ".join(lead_trs).lower()
    if not re.search(r"\b(?:gstin|gstn|invoice|registered\s+name|customer|net\s+payable|credit\s+note|cgst|sgst|pan)\b", lead_blob):
        return ""
    return "<table><tbody>\n" + "\n".join(lead_trs) + "\n</tbody></table>"


def _preserve_trailing_footer_rows(target_tbl_html: str, replacement_html: str) -> str:
    """If an OCR item table also swallowed trailing footer summary rows (Round Off, Net Payable, etc.),
    preserve those rows cleanly below replacement_html when replacement_html does not already have them."""
    if not _FOOTER_TABLE_MARKER_RE.search(target_tbl_html):
        return ""
    trs = list(re.finditer(r"<tr\b[^>]*>.*?</tr>", target_tbl_html, flags=re.IGNORECASE | re.DOTALL))
    if not trs:
        return ""
    first_footer_idx: Optional[int] = None
    for idx, m_tr in enumerate(trs):
        # Never treat the header row itself as footer
        if idx == 0 and "<th" in m_tr.group(0).lower():
            continue
        if _FOOTER_TABLE_MARKER_RE.search(m_tr.group(0)):
            first_footer_idx = idx
            break
    if first_footer_idx is None:
        return ""
    rep_low = (replacement_html or "").lower()
    kept_trs: List[str] = []
    for m_tr in trs[first_footer_idx:]:
        row_html = m_tr.group(0).strip()
        m_kw = _FOOTER_TABLE_MARKER_RE.search(row_html)
        if m_kw and m_kw.group(0).lower() in rep_low:
            continue
        kept_trs.append(row_html)
    if not kept_trs:
        return ""
    return "<table><tbody>\n" + "\n".join(kept_trs) + "\n</tbody></table>"


def splice_table_helper_html(base_page_text: str, helper_table_text: str) -> str:
    """Replace only the main item table in Main OCR page text while preserving surrounding headers and footers."""
    base_s = str(base_page_text or "")
    helper_tables = _extract_clean_helper_tables(helper_table_text)
    if not helper_tables:
        return base_s

    best_helper_tbl = max(
        helper_tables,
        key=lambda t: (
            1 if _ITEM_TABLE_HDR_RE.search(t) else 0,
            len(re.findall(r"<tr\b", t, flags=re.IGNORECASE)),
            len(t),
        ),
    )

    base_matches = list(re.finditer(r"<table\b[^>]*>.*?(?:</table>|$)", base_s, flags=re.IGNORECASE | re.DOTALL))
    if not base_matches:
        joined = "\n\n".join(helper_tables)
        return f"{base_s.rstrip()}\n\n{joined}".strip() if base_s.strip() else joined

    non_footer_matches = [m for m in base_matches if not _is_footer_or_summary_table(m.group(0))]
    cand_matches = non_footer_matches or base_matches
    target_m = max(
        cand_matches,
        key=lambda m: (
            1 if not _FOOTER_TABLE_MARKER_RE.search(m.group(0)) else 0,
            1 if _ITEM_TABLE_HDR_RE.search(m.group(0)) else 0,
            len(re.findall(r"<tr\b", m.group(0), flags=re.IGNORECASE)),
            len(m.group(0)),
        ),
    )
    replacement_html = "\n\n".join(helper_tables) if len(base_matches) == 1 else best_helper_tbl
    preserved_header_tbl = _preserve_leading_header_rows(target_m.group(0), replacement_html)
    if preserved_header_tbl:
        replacement_html = f"{preserved_header_tbl}\n\n{replacement_html}"
    preserved_footer_tbl = _preserve_trailing_footer_rows(target_m.group(0), replacement_html)
    if preserved_footer_tbl:
        replacement_html = f"{replacement_html}\n\n{preserved_footer_tbl}"
    return f"{base_s[:target_m.start()].rstrip()}\n\n{replacement_html}\n\n{base_s[target_m.end():].lstrip()}".strip()


def _crop_exact_table_box(
    src_path: Path,
    dst_path: Path,
    norm_box: Tuple[float, float, float, float],
    orientation_deg: int = 0,
) -> Path:
    """Crop an item-table bounding box given in upright normalized reading coords (u1, v1, u2, v2)."""
    from PIL import Image

    u1, v1, u2, v2 = [float(v) for v in norm_box]
    u1 = max(0.0, min(1.0, u1 - 0.015))
    v1 = max(0.0, min(1.0, v1 - 0.018))
    u2 = max(u1 + 0.05, min(1.0, u2 + 0.015))
    v2 = max(v1 + 0.05, min(1.0, v2 + 0.015))
    with Image.open(src_path) as im:
        deg = int(orientation_deg or 0) % 360
        if deg == 90:
            im = im.transpose(Image.Transpose.ROTATE_270)
        elif deg == 180:
            im = im.transpose(Image.Transpose.ROTATE_180)
        elif deg == 270:
            im = im.transpose(Image.Transpose.ROTATE_90)
        w, h = im.size
        px1 = max(0, min(w - 32, int(round(u1 * w))))
        py1 = max(0, min(h - 32, int(round(v1 * h))))
        px2 = max(px1 + 32, min(w, int(round(u2 * w))))
        py2 = max(py1 + 32, min(h, int(round(v2 * h))))
        cropped = im.crop((px1, py1, px2, py2))
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        cropped.save(dst_path, format="PNG")
    return dst_path


def _inject_repaired_table_html(orig_pg: str, repaired_txt: str) -> str:
    """Replace existing item table in orig_pg or append verified HTML table when page had none."""
    if not str(repaired_txt or "").strip():
        return orig_pg
    spliced = splice_table_helper_html(orig_pg, repaired_txt)
    if spliced != orig_pg:
        return spliced
    if "<table" not in (orig_pg or "").lower() and "<table" in repaired_txt.lower():
        return (orig_pg.rstrip() + "\n\n" + repaired_txt.strip()).strip()
    return orig_pg


def run_primary_table_analyzer_on_pages(
    *,
    p2_paths: List[Path],
    page_texts: List[str],
    work_dir: Path,
    server_session: Any,
    table_crop_boxes: Optional[Dict[int, Tuple[float, float, float, float]]] = None,
    word_boxes_by_page: Optional[Dict[int, List[Dict[str, Any]]]] = None,
    orientation_by_page: Optional[Dict[int, int]] = None,
    client_gstin: str = "",
    direction: str = "Auto",
    qr_einvoice: Optional[Dict[str, Any]] = None,
    qr_upi_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run GLM-OCR primary table analyzer + spatial OCR TableRowVerifier across all pages before sub-agents."""
    from gst_math import audit_invoice_math
    from gst_parser import parse_document_text_to_canonical
    from preprocess import crop_table_region

    if not p2_paths or server_session is None:
        return {
            "ran": False,
            "changed_pages": 0,
            "page_texts": list(page_texts),
            "verifier_reports": [],
            "reason": "no_session_or_pages",
        }

    orig_pages = [str(p or "") for p in page_texts]
    while len(orig_pages) < len(p2_paths):
        orig_pages.append("")
    raw_orig = "\n\n<!-- PAGE BREAK -->\n\n".join(orig_pages)
    base_canon = parse_document_text_to_canonical(
        raw_orig,
        qr_einvoice=qr_einvoice,
        known_client_gstin=client_gstin,
        direction_hint=direction,
        qr_upi_meta=qr_upi_meta,
    )
    base_audit = audit_invoice_math(
        base_canon,
        raw_text=raw_orig,
        qr_einvoice=qr_einvoice,
        known_client_gstin=client_gstin,
        direction_hint=direction,
        qr_upi_meta=qr_upi_meta,
    )
    base_fit = math_fitness(base_canon)
    base_rows = len(base_canon.get("rows") or [])
    summary_taxable = float(base_canon.get("taxableTotal") or 0.0)
    invoice_total = float(base_canon.get("invoiceTotal") or 0.0)

    cand_pages = list(orig_pages)
    prep_dir = Path(work_dir) / "table_primary"
    prep_dir.mkdir(parents=True, exist_ok=True)
    reports: List[Dict[str, Any]] = []
    changed_pages = 0

    for idx, p_path in enumerate(p2_paths):
        crop_dst = prep_dir / f"{Path(p_path).stem}_table_primary.png"
        orient_deg = int((orientation_by_page or {}).get(idx, 0) or 0)
        exact_box = (table_crop_boxes or {}).get(idx)
        orig_pg = orig_pages[idx]
        # v2.10.54: On multi-page bills, skip GLM-OCR on pure non-item tail/summary pages that have
        # no RapidOCR item table box and only footer/tax-summary HTML tables (saves 30-40s/page!).
        if len(p2_paths) > 1 and exact_box is None and base_rows > 0:
            pg_tbls = re.findall(r"<table\b[^>]*>.*?</table>", orig_pg, flags=re.IGNORECASE | re.DOTALL)
            if pg_tbls and all(_is_footer_or_summary_table(t) for t in pg_tbls) and orig_pg.lower().count("<table") == orig_pg.lower().count("</table>"):
                reports.append({"pageIndex": idx, "status": "skipped_summary_only_page"})
                continue
        if exact_box is not None:
            tbl_img = _crop_exact_table_box(Path(p_path), crop_dst, exact_box, orientation_deg=orient_deg)
        else:
            tbl_img = crop_table_region(Path(p_path), crop_dst)

        res = server_session.chat_image_stream(
            img_to_data_url(str(tbl_img)),
            TABLE_HELPER_PROMPT,
            max_tokens=TABLE_HELPER_MAX_TOKENS,
            timeout_s=420,
        )
        helper_txt = str((res or {}).get("text") or "").strip()
        if not helper_txt:
            reports.append({"pageIndex": idx, "status": "empty_glm"})
            continue

        repaired_txt, rep_meta = verify_and_repair_table_html(
            helper_txt,
            full_page_ocr_text=orig_pg,
            word_boxes=(word_boxes_by_page or {}).get(idx),
            orientation_deg=orient_deg,
            summary_taxable=summary_taxable,
            invoice_total=invoice_total,
        )
        spliced_pg = _inject_repaired_table_html(orig_pg, repaired_txt)
        if spliced_pg != orig_pg:
            cand_pages[idx] = spliced_pg
            changed_pages += 1
        reports.append({"pageIndex": idx, "status": "verified", **rep_meta})

    if changed_pages == 0:
        return {
            "ran": True,
            "adopted": False,
            "changed_pages": 0,
            "page_texts": orig_pages,
            "verifier_reports": reports,
            "reason": "no_page_diff",
        }

    cand_raw = "\n\n<!-- PAGE BREAK -->\n\n".join(cand_pages)
    cand_canon = parse_document_text_to_canonical(
        cand_raw,
        qr_einvoice=qr_einvoice,
        known_client_gstin=client_gstin,
        direction_hint=direction,
        qr_upi_meta=qr_upi_meta,
    )
    cand_audit = audit_invoice_math(
        cand_canon,
        raw_text=cand_raw,
        qr_einvoice=qr_einvoice,
        known_client_gstin=client_gstin,
        direction_hint=direction,
        qr_upi_meta=qr_upi_meta,
    )
    cand_fit = math_fitness(cand_canon)
    cand_rows = len(cand_canon.get("rows") or [])

    # v2.10.53: If LightOnOCR merged the invoice header (GSTIN/Invoice No/Top Tax Summary) into the
    # same <table> and splicing lost Seller GSTIN or Invoice No, prepend a minimal non-item header
    # preservation block from orig_pages[0] so GLM-OCR's clean item table never loses header identity!
    base_sg = str((base_canon.get("seller") or {}).get("gstin") or "").strip()
    cand_sg = str((cand_canon.get("seller") or {}).get("gstin") or "").strip()
    base_inv = str(base_canon.get("invoiceNumber") or "").strip()
    cand_inv = str(cand_canon.get("invoiceNumber") or "").strip()
    if (is_valid_gstin(base_sg) and not is_valid_gstin(cand_sg)) or (len(base_inv) >= 4 and not cand_inv):
        orig_trs = list(re.finditer(r"<tr\b[^>]*>.*?</tr>", orig_pages[0], flags=re.IGNORECASE | re.DOTALL))
        hdr_keep: List[str] = []
        for m_tr in orig_trs[:14]:
            tr_txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", m_tr.group(0))).strip()
            if re.search(r"\b(?:hsn|item\s*desc|description\s*of\s*goods|particulars)\b", tr_txt, re.IGNORECASE) and re.search(r"\b(?:taxable|gross|mrp|qty)\b", tr_txt, re.IGNORECASE):
                break
            hdr_keep.append(m_tr.group(0).strip())
        if hdr_keep:
            cand_pages[0] = "<table><tbody>\n" + "\n".join(hdr_keep) + "\n</tbody></table>\n\n" + cand_pages[0]
            cand_raw = "\n\n<!-- PAGE BREAK -->\n\n".join(cand_pages)
            cand_canon = parse_document_text_to_canonical(
                cand_raw,
                qr_einvoice=qr_einvoice,
                known_client_gstin=client_gstin,
                direction_hint=direction,
                qr_upi_meta=qr_upi_meta,
            )
            cand_audit = audit_invoice_math(
                cand_canon,
                raw_text=cand_raw,
                qr_einvoice=qr_einvoice,
                known_client_gstin=client_gstin,
                direction_hint=direction,
                qr_upi_meta=qr_upi_meta,
            )
            cand_fit = math_fitness(cand_canon)
            cand_rows = len(cand_canon.get("rows") or [])
            cand_sg = str((cand_canon.get("seller") or {}).get("gstin") or "").strip()
            cand_inv = str(cand_canon.get("invoiceNumber") or "").strip()

    base_bal = bool(base_audit.get("fully_balanced"))
    cand_bal = bool(cand_audit.get("fully_balanced"))
    base_tot = float(base_canon.get("invoiceTotal") or 0.0)
    cand_tot = float(cand_canon.get("invoiceTotal") or 0.0)
    base_ro = abs(float(base_canon.get("roundOff") or 0.0))
    cand_ro = abs(float(cand_canon.get("roundOff") or 0.0))
    lost_roundoff_or_total = (base_ro > 0.001 and cand_ro <= 0.001 and cand_tot < base_tot - 0.01) or (base_tot > 0.0 and cand_tot <= 0.0)
    lost_header_identity = (is_valid_gstin(base_sg) and not is_valid_gstin(cand_sg)) or (len(base_inv) >= 4 and not cand_inv)
    # v2.10.52/53: NEVER regress a 100%-balanced LightOnOCR bill into an unbalanced or row-dropping GLM table,
    # while adopting GLM whenever it balances an unbalanced bill, improves fitness, or recovers more rows!
    lost_balance_or_rows = (base_bal and not cand_bal) or (base_bal and cand_rows < base_rows)
    adopt = bool(
        cand_rows > 0
        and not lost_roundoff_or_total
        and not lost_header_identity
        and not lost_balance_or_rows
        and (
            (cand_bal and not base_bal)
            or (base_rows == 0 and cand_rows > 0)
            or (cand_fit > base_fit)
            or (not base_bal and cand_rows > base_rows and cand_fit >= base_fit)
            or (cand_bal and base_bal and cand_rows > base_rows)
        )
    )
    return {
        "ran": True,
        "adopted": adopt,
        "changed_pages": changed_pages if adopt else 0,
        "page_texts": cand_pages if adopt else orig_pages,
        "verifier_reports": reports,
        "base_fit": base_fit,
        "cand_fit": cand_fit,
        "base_rows": base_rows,
        "cand_rows": cand_rows,
        "reason": "adopted_primary" if adopt else "kept_lighton_base",
    }


def apply_table_helper_to_worker_payload(
    wo: Dict[str, Any],
    *,
    llama_server: Path,
    work_dir: Path,
    client_gstin: str = "",
    direction: str = "Auto",
    memory_db: str = "",
    threads: int = 8,
    cache_dir: Optional[Path] = None,
    server_session: Optional[Any] = None,
    table_helper_model: Optional[Path] = None,
    table_helper_mmproj: Optional[Path] = None,
    primary_mode: bool = False,
    table_crop_boxes: Optional[Dict[int, Tuple[float, float, float, float]]] = None,
    word_boxes_by_page: Optional[Dict[int, List[Dict[str, Any]]]] = None,
    orientation_by_page: Optional[Dict[int, int]] = None,
) -> Dict[str, Any]:
    """Run GLM-OCR as primary or auxiliary table analyzer, verify via spatial OCR, splice HTML, and adopt on math gain."""
    raw_orig = str(wo.get("rawOcrText") or "")
    base_audit = wo.get("audit") or {}
    base_canon = wo.get("canonical") or {}
    if (not primary_mode) and (not should_attempt_table_helper(base_audit, raw_orig, base_canon)):
        return {"improved": False, "skipped": True, "reason": "not_needed"}

    p2_paths = [Path(str(p)) for p in (wo.get("preprocessedImages") or []) if str(p).strip() and Path(str(p)).is_file()]
    if not p2_paths:
        return {"improved": False, "skipped": True, "reason": "no_preprocessed_images"}

    own_session: Optional[Any] = None
    sess = server_session
    if sess is None:
        rcfg = get_remote_gpu_config(cache_dir)
        if rcfg:
            if not bool((rcfg.get("health") or {}).get("tableHelperReady")):
                return {"improved": False, "skipped": True, "reason": "remote_table_helper_not_ready"}
            own_session = RemoteLlamaSession(str(rcfg["url"]), role="table_helper", api_key=str(rcfg.get("apiKey") or ""))
            sess = own_session
        else:
            th_m = Path(table_helper_model) if table_helper_model else None
            th_mm = Path(table_helper_mmproj) if table_helper_mmproj else None
            if not (th_m and th_m.is_file() and th_mm and th_mm.is_file()):
                th_m, th_mm = resolve_table_helper_model_paths(llama_server)
            if th_m is None or th_mm is None:
                return {"improved": False, "skipped": True, "reason": "local_table_helper_missing"}
            log_dir = Path(work_dir) / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            own_session = LlamaServerSession(
                str(llama_server),
                str(th_m),
                str(th_mm),
                log_dir,
                threads=threads,
                ctx=12288,
                parallel=1,
                repeat_penalty=1.05,
                flash_attn="on",
                kv_quant="q8_0",
                no_warmup=True,
            )
            own_session.__enter__()
            sess = own_session

    try:
        sep = "\n\n<!-- PAGE BREAK -->\n\n"
        pages = raw_orig.split(sep) if sep in raw_orig else [raw_orig]
        if len(pages) < len(p2_paths):
            pages.extend([""] * (len(p2_paths) - len(pages)))

        target_indices: List[int] = []
        for idx in range(len(p2_paths)):
            pg_txt = pages[idx] if idx < len(pages) else ""
            pg_low = pg_txt.lower()
            has_item_tbl = "<table" in pg_low and (
                len(p2_paths) == 1
                or bool(_ITEM_TABLE_HDR_RE.search(pg_txt))
                or len(re.findall(r"<tr\b", pg_low)) >= 3
                or int(base_audit.get("row_count") or 0) == 0
            )
            if has_item_tbl:
                target_indices.append(idx)
        if not target_indices:
            target_indices = [0]

        changed_pages = 0
        prep_dir = Path(work_dir) / "preprocessed"
        for idx in target_indices:
            crop_dst = prep_dir / f"{p2_paths[idx].stem}_table_crop.png"
            orient_deg = int((orientation_by_page or {}).get(idx, 0) or 0)
            exact_box = (table_crop_boxes or {}).get(idx)
            if exact_box is not None:
                tbl_img = _crop_exact_table_box(p2_paths[idx], crop_dst, exact_box, orientation_deg=orient_deg)
            else:
                tbl_img = crop_table_region(p2_paths[idx], crop_dst)
            res = sess.chat_image_stream(
                img_to_data_url(str(tbl_img)),
                TABLE_HELPER_PROMPT,
                max_tokens=TABLE_HELPER_MAX_TOKENS,
                timeout_s=420,
            )
            helper_txt = str((res or {}).get("text") or "").strip()
            if not helper_txt:
                continue
            orig_pg = pages[idx] if idx < len(pages) else ""
            repaired_txt, _rep_meta = verify_and_repair_table_html(
                helper_txt,
                full_page_ocr_text=orig_pg,
                word_boxes=(word_boxes_by_page or {}).get(idx),
                orientation_deg=orient_deg,
                summary_taxable=float(base_canon.get("taxableTotal") or 0.0),
                invoice_total=float(base_canon.get("invoiceTotal") or 0.0),
            )
            spliced_pg = _inject_repaired_table_html(orig_pg, repaired_txt)
            if spliced_pg != orig_pg:
                pages[idx] = spliced_pg
                changed_pages += 1

        if changed_pages == 0:
            return {"improved": False, "skipped": False, "reason": "no_table_change"}

        new_raw = sep.join(pages)
        qr_info = wo.get("qrInfo") or {}
        qr_einv = qr_info.get("einvoice")
        qr_upi_meta = qr_info.get("upi_meta")
        cand_canon = parse_document_text_to_canonical(
            new_raw,
            qr_einvoice=qr_einv,
            known_client_gstin=client_gstin,
            direction_hint=direction,
            qr_upi_meta=qr_upi_meta,
            memory_db=memory_db,
        )
        cand_mem = apply_supplier_memory(cand_canon, memory_db, client_gstin=client_gstin) if memory_db else wo.get("supplierMemory")
        cand_raw_tbls = cand_canon.pop("rawTablesHtml", None)
        cand_audit = cand_canon.pop("_audit", None) or audit_invoice_math(
            cand_canon,
            raw_text=new_raw,
            qr_einvoice=qr_einv,
            known_client_gstin=client_gstin,
            direction_hint=direction,
        )

        # Never accept a candidate that drops valid GSTINs established by Main OCR
        if base_audit.get("seller_gstin_valid") and not cand_audit.get("seller_gstin_valid"):
            return {"improved": False, "skipped": False, "reason": "lost_seller_gstin"}
        if base_audit.get("buyer_gstin_valid") and not cand_audit.get("buyer_gstin_valid"):
            return {"improved": False, "skipped": False, "reason": "lost_buyer_gstin"}

        base_fit = math_fitness(base_canon)
        cand_fit = math_fitness(cand_canon)
        cand_rows = len(cand_canon.get("rows") or [])
        base_rows = len(base_canon.get("rows") or [])
        base_tot = float(base_canon.get("invoiceTotal") or 0.0)
        cand_tot = float(cand_canon.get("invoiceTotal") or 0.0)
        base_ro = abs(float(base_canon.get("roundOff") or 0.0))
        cand_ro = abs(float(cand_canon.get("roundOff") or 0.0))
        if (base_ro > 0.001 and cand_ro <= 0.001 and cand_tot < base_tot - 0.01) or (base_tot > 0.0 and cand_tot <= 0.0):
            return {"improved": False, "skipped": False, "reason": "lost_footer_roundoff_or_total"}
        improved = bool(
            cand_fit > base_fit
            or (cand_audit.get("fully_balanced") and not base_audit.get("fully_balanced"))
            or (primary_mode and cand_rows > 0 and (cand_fit >= base_fit or base_rows == 0))
        )
        if not improved:
            return {"improved": False, "skipped": False, "reason": "no_math_gain"}

        wo["rawOcrText"] = new_raw
        wo["canonical"] = cand_canon
        wo["audit"] = cand_audit
        if cand_mem is not None:
            wo["supplierMemory"] = cand_mem
        if cand_raw_tbls:
            wo["rawTablesHtml"] = list(cand_raw_tbls)
        cur_eng = str(wo.get("engineUsed") or "")
        if "GLM-TableHelper" not in cur_eng:
            wo["engineUsed"] = f"{cur_eng}+GLM-TableHelper" if cur_eng else "GLM-TableHelper"
        trace = wo.get("agentPipelineTrace")
        if isinstance(trace, dict):
            trace["tableHelperAssisted"] = True
            trace["tableHelperModel"] = "GLM-OCR-Q8_0"
        return {"improved": True, "fullyBalanced": bool(cand_audit.get("fully_balanced")), "skipped": False}
    finally:
        if own_session is not None:
            try:
                own_session.__exit__(None, None, None)
            except Exception:
                pass


TARGETED_HEADER_PROMPT = (
    "Read ONLY the invoice header image carefully and return a JSON object with the exact "
    "Seller legal name, 15-character Seller GSTIN, Seller address, Seller 10-char PAN, "
    "Buyer legal name, Buyer GSTIN, Buyer address, Buyer PAN, Invoice Number, "
    "Invoice Date (YYYY-MM-DD; Indian dates are ALWAYS DD/MM/YYYY day-first, NEVER US MM/DD/YYYY; return empty string \"\" if no invoice date is literally printed in this image), "
    "and Place of Supply printed in this top section."
)
TARGETED_HEADER_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "required": ["sellerName", "sellerGstin", "buyerName", "buyerGstin", "invoiceNumber", "invoiceDate", "placeOfSupply"],
    "properties": {
        "sellerName": {"type": "string"},
        "sellerGstin": {"type": "string"},
        "sellerAddress": {"type": "string"},
        "sellerPan": {"type": "string"},
        "buyerName": {"type": "string"},
        "buyerGstin": {"type": "string"},
        "buyerAddress": {"type": "string"},
        "buyerPan": {"type": "string"},
        "invoiceNumber": {"type": "string"},
        "invoiceDate": {"type": "string"},
        "placeOfSupply": {"type": "string"},
    },
}

TARGETED_FOOTER_PROMPT = (
    "Read ONLY the bottom totals / amount-in-words section of this Indian GST invoice carefully and return JSON with "
    "exact printed invoiceTotal (Net Payable / Grand Total number), roundOff (signed number), creditNoteTotal (0 if none), "
    "and exact verbatim amountInWordsText (e.g. 'Ten Thousand Five Hundred and Sixty Three Only')."
)
TARGETED_FOOTER_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "required": ["invoiceTotal", "roundOff", "creditNoteTotal", "amountInWordsText"],
    "properties": {
        "invoiceTotal": {"type": "number"},
        "roundOff": {"type": "number"},
        "creditNoteTotal": {"type": "number"},
        "amountInWordsText": {"type": "string"},
    },
}


def _parse_json_object_reply(text: str) -> Optional[Dict[str, Any]]:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return None


def apply_targeted_region_reocr_to_worker_payload(
    wo: Dict[str, Any],
    *,
    llama_server: Path,
    qwen_model: Path,
    qwen_mmproj: Optional[Path],
    work_dir: Path,
    client_gstin: str = "",
    direction: str = "Auto",
    memory_db: str = "",
    threads: int = 8,
    cache_dir: Optional[Path] = None,
    server_session: Optional[Any] = None,
) -> Dict[str, Any]:
    """Re-OCR only the disagreeing/broken cropped region(s) (header and/or footer) instead of the whole invoice."""
    t0 = time.perf_counter()
    raw_orig = str(wo.get("rawOcrText") or "")
    base_audit = wo.get("audit") or {}
    base_canon = wo.get("canonical") or {}
    regions = classify_disagreement_regions(base_audit, base_canon, raw_orig)
    if not (regions.get("header") or regions.get("footer")):
        return {"improved": False, "skipped": True, "reason": "no_header_or_footer_issue"}

    p2_paths = [Path(str(p)) for p in (wo.get("preprocessedImages") or []) if str(p).strip() and Path(str(p)).is_file()]
    if not p2_paths:
        return {"improved": False, "skipped": True, "reason": "no_preprocessed_images"}

    own_session: Optional[Any] = None
    sess = server_session
    if sess is None:
        rcfg = get_remote_gpu_config(cache_dir)
        if rcfg:
            own_session = RemoteLlamaSession(str(rcfg["url"]), role="qwen", api_key=str(rcfg.get("apiKey") or ""))
            sess = own_session
        else:
            if not (qwen_model and Path(qwen_model).is_file()):
                return {"improved": False, "skipped": True, "reason": "missing_qwen_model"}
            log_dir = Path(work_dir) / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            own_session = LlamaServerSession(
                str(llama_server),
                str(qwen_model),
                str(qwen_mmproj) if (qwen_mmproj and Path(qwen_mmproj).is_file()) else None,
                log_dir,
                threads=threads,
                ctx=8192,
                parallel=1,
                flash_attn="on",
                kv_quant="q8_0",
                no_warmup=True,
            )
            own_session.__enter__()
            sess = own_session

    try:
        cand_canon = json.loads(json.dumps(base_canon))
        cand_canon.setdefault("seller", {"name": "", "gstin": ""})
        cand_canon.setdefault("buyer", {"name": "", "gstin": ""})
        new_raw = raw_orig
        corrections: List[str] = []
        regions_ran: List[str] = []
        confirmed_suspects: set[str] = set()
        prep_dir = Path(work_dir) / "preprocessed"
        xv_s1 = base_audit.get("cross_verification") or {}
        suspect_low = {str(s).lower() for s in (xv_s1.get("suspectFields") or [])}
        cg_norm = re.sub(r"[^A-Z0-9]", "", (client_gstin or "").upper())
        is_sales = (direction or "Auto").strip().lower() == "sales"

        if regions.get("header"):
            hdr_img = crop_header_strip(p2_paths[0], prep_dir / f"{p2_paths[0].stem}_hdr_crop.png", bottom_ratio=0.38)
            h_res = sess.chat_image_stream(
                img_to_data_url(str(hdr_img)),
                TARGETED_HEADER_PROMPT,
                max_tokens=384,
                timeout_s=180,
                json_schema=TARGETED_HEADER_SCHEMA,
            )
            regions_ran.append("header")
            h_obj = _parse_json_object_reply(str((h_res or {}).get("text") or ""))
            if h_obj:
                h_sg, sg_ok, _ = repair_gstin(str(h_obj.get("sellerGstin") or ""))
                h_bg, bg_ok, _ = repair_gstin(str(h_obj.get("buyerGstin") or ""))
                h_sname = clean_party_name_candidate(str(h_obj.get("sellerName") or ""))
                h_bname = clean_party_name_candidate(str(h_obj.get("buyerName") or ""))
                h_inv = str(h_obj.get("invoiceNumber") or "").strip()
                h_dt = _guard_indian_ddmm_date(str(h_obj.get("invoiceDate") or ""), new_raw)
                if h_dt and not str(base_canon.get("invoiceDate") or "").strip() and new_raw and _is_sparse_continuation_html(new_raw, base_canon) and not _is_date_grounded_in_text(h_dt, new_raw):
                    h_dt = ""
                h_pos = str(h_obj.get("placeOfSupply") or "").strip()

                base_inv_norm = re.sub(r"[^A-Z0-9]", "", str(base_canon.get("invoiceNumber") or "").upper())
                h_inv_norm = re.sub(r"[^A-Z0-9]", "", h_inv.upper())
                if base_inv_norm and h_inv_norm and (base_inv_norm == h_inv_norm):
                    confirmed_suspects.add("invoicenumber")
                base_dt = str(base_canon.get("invoiceDate") or "").strip()
                if h_dt and base_dt and h_dt == base_dt:
                    confirmed_suspects.add("invoicedate")

                base_sg = re.sub(r"[^A-Z0-9]", "", str((base_canon.get("seller") or {}).get("gstin") or "").upper())
                base_bg = re.sub(r"[^A-Z0-9]", "", str((base_canon.get("buyer") or {}).get("gstin") or "").upper())
                base_sname = str((base_canon.get("seller") or {}).get("name") or "").strip()
                base_bname = str((base_canon.get("buyer") or {}).get("name") or "").strip()
                if sg_ok and base_sg and h_sg == base_sg:
                    confirmed_suspects.add("seller.gstin")
                if bg_ok and base_bg and h_bg == base_bg:
                    confirmed_suspects.add("buyer.gstin")
                if h_sname and not is_suspicious_party_name(h_sname)[0] and base_sname and _party_similarity(h_sname, base_sname) >= 0.70:
                    confirmed_suspects.add("seller.name")
                if h_bname and not is_suspicious_party_name(h_bname)[0] and base_bname and _party_similarity(h_bname, base_bname) >= 0.70:
                    confirmed_suspects.add("buyer.name")

                cur_bg = re.sub(r"[^A-Z0-9]", "", str((cand_canon.get("buyer") or {}).get("gstin") or "").upper())
                if sg_ok and (not base_audit.get("seller_gstin_valid") or "seller.gstin" in suspect_low):
                    if not (cg_norm and not is_sales and h_sg == cg_norm) and h_sg != cur_bg:
                        if cand_canon["seller"].get("gstin") != h_sg:
                            corrections.append(f"seller.gstin -> {h_sg} (header region re-OCR)")
                        cand_canon["seller"]["gstin"] = h_sg

                cur_sg = re.sub(r"[^A-Z0-9]", "", str((cand_canon.get("seller") or {}).get("gstin") or "").upper())
                if bg_ok and (not base_audit.get("buyer_gstin_valid") or not cur_bg or "buyer.gstin" in suspect_low):
                    if h_bg != cur_sg:
                        if cand_canon["buyer"].get("gstin") != h_bg:
                            corrections.append(f"buyer.gstin -> {h_bg} (header region re-OCR)")
                        cand_canon["buyer"]["gstin"] = h_bg

                cur_sname = str(cand_canon["seller"].get("name") or "").strip()
                raw_compact_reocr = re.sub(r"[^A-Z0-9]", "", str(raw_orig or "").upper())
                qr_ev_reocr = cand_canon.get("qrEvidence") if isinstance(cand_canon.get("qrEvidence"), dict) else {}
                qr_doc_locked = bool(str(qr_ev_reocr.get("docNo") or qr_ev_reocr.get("DocNo") or "").strip())
                qr_dt_locked = bool(str(qr_ev_reocr.get("docDt") or qr_ev_reocr.get("DocDt") or "").strip())
                if h_sname and not is_suspicious_party_name(h_sname)[0] and (not cur_sname or is_suspicious_party_name(cur_sname)[0] or "seller.name" in suspect_low):
                    s_toks_h = [t for t in re.findall(r"[A-Z0-9]{3,}", h_sname.upper()) if t not in ("PVT", "LTD", "PRIVATE", "LIMITED", "INDIA")]
                    h_sname_grounded = (not cur_sname) or is_suspicious_party_name(cur_sname)[0] or (bool(s_toks_h) and any(t in raw_compact_reocr for t in s_toks_h))
                    if h_sname_grounded:
                        if cur_sname != h_sname:
                            corrections.append(f"seller.name -> {h_sname} (header region re-OCR)")
                        cand_canon["seller"]["name"] = h_sname

                cur_bname = str(cand_canon["buyer"].get("name") or "").strip()
                if h_bname and not is_suspicious_party_name(h_bname)[0] and (not cur_bname or is_suspicious_party_name(cur_bname)[0] or "buyer.name" in suspect_low):
                    if cur_bname != h_bname:
                        corrections.append(f"buyer.name -> {h_bname} (header region re-OCR)")
                    cand_canon["buyer"]["name"] = h_bname

                cur_inv_r = str(cand_canon.get("invoiceNumber") or "").strip()
                if h_inv and not qr_doc_locked and (not cur_inv_r or "invoicenumber" in suspect_low):
                    h_inv_c = re.sub(r"[^A-Z0-9]", "", h_inv.upper())
                    cur_inv_c = re.sub(r"[^A-Z0-9]", "", cur_inv_r.upper())
                    h_inv_grounded = (not cur_inv_r) or (h_inv_c in raw_compact_reocr) or (cur_inv_c not in raw_compact_reocr)
                    if h_inv_grounded:
                        if cur_inv_r != h_inv:
                            corrections.append(f"invoiceNumber -> {h_inv} (header region re-OCR)")
                        cand_canon["invoiceNumber"] = h_inv

                if h_dt and not qr_dt_locked and (base_audit.get("missing_invoice_date") or not str(cand_canon.get("invoiceDate") or "").strip() or "invoicedate" in suspect_low):
                    if cand_canon.get("invoiceDate") != h_dt:
                        corrections.append(f"invoiceDate -> {h_dt} (header region re-OCR)")
                    cand_canon["invoiceDate"] = h_dt

                if h_pos and not str(cand_canon.get("placeOfSupply") or "").strip():
                    cand_canon["placeOfSupply"] = h_pos

                h_saddr = str(h_obj.get("sellerAddress") or "").strip()
                if h_saddr and not str(cand_canon["seller"].get("address") or "").strip():
                    cand_canon["seller"]["address"] = h_saddr
                h_span = re.sub(r"[^A-Z0-9]", "", str(h_obj.get("sellerPan") or "").upper())
                if len(h_span) == 10 and not str(cand_canon["seller"].get("pan") or "").strip():
                    cand_canon["seller"]["pan"] = h_span
                h_baddr = str(h_obj.get("buyerAddress") or "").strip()
                if h_baddr and not str(cand_canon["buyer"].get("address") or "").strip():
                    cand_canon["buyer"]["address"] = h_baddr
                h_bpan = re.sub(r"[^A-Z0-9]", "", str(h_obj.get("buyerPan") or "").upper())
                if len(h_bpan) == 10 and not str(cand_canon["buyer"].get("pan") or "").strip():
                    cand_canon["buyer"]["pan"] = h_bpan

        amt_words_override: Optional[float] = None
        printed_total_override: Optional[bool] = None
        if regions.get("footer"):
            ftr_img = crop_footer_strip(p2_paths[-1], prep_dir / f"{p2_paths[-1].stem}_ftr_crop.png", top_ratio=0.62)
            f_res = sess.chat_image_stream(
                img_to_data_url(str(ftr_img)),
                TARGETED_FOOTER_PROMPT,
                max_tokens=512,
                timeout_s=180,
                json_schema=TARGETED_FOOTER_SCHEMA,
            )
            regions_ran.append("footer")
            f_obj = _parse_json_object_reply(str((f_res or {}).get("text") or ""))
            if f_obj:
                f_inv = round2(clean_num(f_obj.get("invoiceTotal")))
                f_ro = round2(clean_num(f_obj.get("roundOff")))
                f_cn = round2(abs(clean_num(f_obj.get("creditNoteTotal"))))
                f_words_txt = str(f_obj.get("amountInWordsText") or "").strip()
                if f_inv > 0.0 and abs(f_inv - float(cand_canon.get("invoiceTotal") or 0.0)) <= 1.05:
                    confirmed_suspects.add("invoicetotal")

                rows_l = cand_canon.get("rows") or []
                tx_v = round2(sum(float(r.get("taxable") or 0.0) for r in rows_l)) if rows_l else round2(float(cand_canon.get("taxableTotal") or 0.0))
                tax_v = round2(
                    (sum(float(r.get("cgst") or 0.0) + float(r.get("sgst") or 0.0) + float(r.get("igst") or 0.0) + float(r.get("cess") or 0.0) for r in rows_l))
                    if rows_l
                    else (float(cand_canon.get("cgstTotal") or 0.0) + float(cand_canon.get("sgstTotal") or 0.0) + float(cand_canon.get("igstTotal") or 0.0) + float(cand_canon.get("cessTotal") or 0.0))
                )
                ptd_v = abs(float(cand_canon.get("postTaxDiscountTotal") or 0.0))
                cur_exp = round2(tx_v + tax_v - float(cand_canon.get("creditNoteTotal") or 0.0) - ptd_v + float(cand_canon.get("roundOff") or 0.0))
                new_exp = round2(tx_v + tax_v - f_cn - ptd_v + f_ro)
                if f_inv > 0.0 and (not base_audit.get("grand_balanced") or abs(new_exp - f_inv) < abs(cur_exp - float(cand_canon.get("invoiceTotal") or 0.0))):
                    cand_canon["invoiceTotal"] = f_inv
                    cand_canon["roundOff"] = f_ro
                    cand_canon["creditNoteTotal"] = f_cn
                    printed_total_override = True
                    corrections.append(f"invoiceTotal -> {f_inv:.2f} (footer region re-OCR)")

                if f_words_txt:
                    phrase = f_words_txt if re.search(r"\b(?:rupees|inr|rs\.?)\b", f_words_txt, re.I) else f"Rupees {f_words_txt} Only"
                    w_val = extract_amount_in_words(phrase)
                    if w_val and w_val > 0.0:
                        amt_words_override = round2(w_val)
                        # Replace broken Rupees line in raw text so downstream checks also stay consistent
                        if re.search(r"^\s*(?:Rupees|INR|Rs\.?)\s*[:\-].*$", new_raw, re.MULTILINE | re.IGNORECASE):
                            new_raw = re.sub(
                                r"^\s*(?:Rupees|INR|Rs\.?)\s*[:\-].*$",
                                phrase,
                                new_raw,
                                count=1,
                                flags=re.MULTILINE | re.IGNORECASE,
                            )
                        else:
                            new_raw = new_raw.rstrip() + f"\n{phrase}\n"
                        if not base_audit.get("words_match") and abs(amt_words_override - float(cand_canon.get("invoiceTotal") or 0.0)) <= 1.05:
                            corrections.append(f"amountInWords -> {amt_words_override:.2f} (footer region re-OCR)")

        if not regions_ran:
            return {"improved": False, "skipped": True, "reason": "no_regions_run"}

        qr_info = wo.get("qrInfo") or {}
        qr_einv = qr_info.get("einvoice")
        enforce_post_extraction_ground_rules(
            cand_canon,
            raw_text=new_raw,
            known_client_gstin=client_gstin,
            direction_hint=direction,
            memory_db=memory_db,
        )
        cand_mem = apply_supplier_memory(cand_canon, memory_db, client_gstin=client_gstin) if memory_db else wo.get("supplierMemory")
        cand_audit = audit_invoice_math(
            cand_canon,
            raw_text=new_raw,
            amount_in_words=amt_words_override,
            qr_einvoice=qr_einv,
            printed_total_found=printed_total_override,
            known_client_gstin=client_gstin,
            direction_hint=direction,
        )

        if base_audit.get("seller_gstin_valid") and not cand_audit.get("seller_gstin_valid"):
            return {"improved": False, "skipped": False, "reason": "lost_seller_gstin"}
        if base_audit.get("buyer_gstin_valid") and not cand_audit.get("buyer_gstin_valid"):
            return {"improved": False, "skipped": False, "reason": "lost_buyer_gstin"}

        base_fit = math_fitness(base_canon)
        cand_fit = math_fitness(cand_canon)
        if cand_fit < base_fit:
            return {"improved": False, "skipped": False, "reason": "fitness_regressed"}

        base_blk_cnt = len(base_audit.get("blocking_issues") or [])
        cand_blk_cnt = len(cand_audit.get("blocking_issues") or [])
        cand_xv = cand_audit.get("cross_verification") or {}
        header_improved = bool(
            (base_audit.get("missing_invoice_date") and not cand_audit.get("missing_invoice_date"))
            or (not base_audit.get("seller_gstin_valid") and cand_audit.get("seller_gstin_valid"))
            or (not base_audit.get("buyer_gstin_valid") and cand_audit.get("buyer_gstin_valid"))
            or (not str(base_canon.get("invoiceNumber") or "").strip() and str(cand_canon.get("invoiceNumber") or "").strip())
            or (len(cand_xv.get("suspectFields") or []) < len(xv_s1.get("suspectFields") or []))
        )
        improved = bool(
            (cand_audit.get("fully_balanced") and not base_audit.get("fully_balanced"))
            or (cand_blk_cnt < base_blk_cnt)
            or (cand_fit > base_fit)
            or header_improved
        )
        if not improved:
            if (
                base_audit.get("fully_balanced")
                and not (base_audit.get("blocking_issues") or [])
                and suspect_low
                and suspect_low.issubset(confirmed_suspects)
            ):
                model_name = Path(qwen_model).name if qwen_model else "Qwen3VL-4B"
                s2_meta = {
                    "enabled": True,
                    "stage1AuditCrossVerified": True,
                    "stage1Passed": bool(xv_s1.get("stage1Passed", False)),
                    "stage2AiCrossChecked": True,
                    "stage2Model": model_name,
                    "stage2Method": "targeted_region_reocr_confirmed",
                    "agreed": True,
                    "correctionsApplied": [],
                    "aiNotes": f"Targeted vision re-OCR visually confirmed: {', '.join(sorted(confirmed_suspects))}",
                    "suspectFieldsRemaining": [],
                    "elapsedSec": round(time.perf_counter() - t0, 2),
                }
                base_audit["two_stage_verification"] = s2_meta
                base_audit["needs_ai_crosscheck"] = False
                trace = wo.get("agentPipelineTrace")
                if isinstance(trace, dict):
                    trace["targetedRegionReocr"] = regions_ran
                    trace["twoStageVerification"] = s2_meta
                return {
                    "improved": False,
                    "confirmed": True,
                    "fullyBalanced": True,
                    "skipped": False,
                    "regionsRun": regions_ran,
                }
            return {"improved": False, "skipped": False, "reason": "no_gain", "regionsRun": regions_ran}

        wo["rawOcrText"] = new_raw
        wo["canonical"] = cand_canon
        wo["audit"] = cand_audit
        if cand_mem is not None:
            wo["supplierMemory"] = cand_mem
        cur_eng = str(wo.get("engineUsed") or "")
        if "RegionReOCR" not in cur_eng:
            wo["engineUsed"] = f"{cur_eng}+RegionReOCR" if cur_eng else "RegionReOCR"

        model_name = Path(qwen_model).name if qwen_model else "Qwen3VL-4B"
        trace = wo.get("agentPipelineTrace")
        if isinstance(trace, dict):
            trace["targetedRegionReocr"] = regions_ran
        if cand_audit.get("fully_balanced") and not cand_audit.get("needs_ai_crosscheck"):
            s2_meta = {
                "enabled": True,
                "stage1AuditCrossVerified": True,
                "stage1Passed": bool(cand_xv.get("stage1Passed", True)),
                "stage2AiCrossChecked": True,
                "stage2Model": model_name,
                "stage2Method": "targeted_region_reocr",
                "agreed": True,
                "correctionsApplied": corrections,
                "aiNotes": f"Targeted region re-OCR repaired: {', '.join(regions_ran)}",
                "suspectFieldsRemaining": list(cand_xv.get("suspectFields") or []),
                "elapsedSec": round(time.perf_counter() - t0, 2),
            }
            cand_audit["two_stage_verification"] = s2_meta
            if isinstance(trace, dict):
                trace["twoStageVerification"] = s2_meta
        return {
            "improved": True,
            "fullyBalanced": bool(cand_audit.get("fully_balanced")),
            "skipped": False,
            "regionsRun": regions_ran,
            "corrections": corrections,
        }
    finally:
        if own_session is not None:
            try:
                own_session.__exit__(None, None, None)
            except Exception:
                pass


_AGENT_NAME_ALIASES: Dict[str, str] = {
    "buyer_direction": "buyer_identity",
    "line_items": "item_table",
    "discount_charges": "discount_charges",
    "discount_roundoff": "discount_charges",
    "round_off": "round_off",
    "roundoff": "round_off",
    "rounding": "round_off",
    "totals_words": "footer_grand_total",
    "qr_authority": "qr_cross_check",
    "einvoice_irn": "qr_cross_check",
    "einvoice_details": "qr_cross_check",
    "einvoice": "qr_cross_check",
}

def _with_detected_labels_schema(prompt: str, schema: Dict[str, Any]) -> tuple[str, Dict[str, Any]]:
    sc = json.loads(json.dumps(schema))
    props = sc.setdefault("properties", {})
    props["detectedLabels"] = {"type": "array", "items": {"type": "string"}}
    req_list = sc.get("required")
    if isinstance(req_list, list) and "detectedLabels" not in req_list:
        req_list.append("detectedLabels")
    ext_prompt = (
        prompt
        + " Also include detectedLabels: ONLY exact short field labels or column headers literally printed in this image box "
        "(without numbers/amounts, and NEVER copy words from these instructions)."
    )
    return ext_prompt, sc


_USER_REGION_PROMPTS: Dict[str, tuple[str, Dict[str, Any]]] = {
    "supplier_identity": _with_detected_labels_schema(
        "Read ONLY this Seller / Supplier header box carefully and extract JSON with exact sellerName, "
        "15-char sellerGstin, 10-char sellerPan, sellerAddress, and sellerPincode (6 digits).",
        {
            "type": "object",
            "required": ["sellerName", "sellerGstin", "sellerPan", "detectedLabels"],
            "properties": {
                "sellerName": {"type": "string"},
                "sellerGstin": {"type": "string"},
                "sellerPan": {"type": "string"},
                "sellerAddress": {"type": "string"},
                "sellerPincode": {"type": "string"},
            },
        },
    ),
    "buyer_identity": _with_detected_labels_schema(
        "Read ONLY this Buyer / Billed-To box carefully and extract JSON with exact buyerName, "
        "15-char buyerGstin, 10-char buyerPan, buyerAddress, and buyerPincode (6 digits).",
        {
            "type": "object",
            "required": ["buyerName", "buyerGstin", "buyerPan", "detectedLabels"],
            "properties": {
                "buyerName": {"type": "string"},
                "buyerGstin": {"type": "string"},
                "buyerPan": {"type": "string"},
                "buyerAddress": {"type": "string"},
                "buyerPincode": {"type": "string"},
            },
        },
    ),
    "invoice_header": _with_detected_labels_schema(
        "Read ONLY this Invoice metadata region carefully and extract JSON with invoiceNumber, "
        "invoiceDate (YYYY-MM-DD; Indian dates are ALWAYS DD/MM/YYYY day-first, NEVER US MM/DD/YYYY; leave empty string \"\" if no invoice date is literally printed), "
        "placeOfSupply, documentType, and reverseCharge (boolean).",
        {
            "type": "object",
            "required": ["invoiceNumber", "invoiceDate", "documentType", "detectedLabels"],
            "properties": {
                "invoiceNumber": {"type": "string"},
                "invoiceDate": {"type": "string"},
                "placeOfSupply": {"type": "string"},
                "documentType": {"type": "string"},
                "reverseCharge": {"type": "boolean"},
            },
        },
    ),
    "item_table": _with_detected_labels_schema(
        "Read EVERY row in this cropped invoice line-item table carefully (printed or handwritten, including regional scripts). "
        "Do NOT skip rows and do NOT split a wrapped item description into multiple rows. "
        "Read handwritten digits carefully and verify Qty * Rate == Amount/Taxable when both are shown. "
        "Preserve explicit 0% GST rates; if no GST % or tax column is shown in this table crop, set gstRate/cgst/sgst/igst to 0. "
        "Return JSON with taxBasis ('Exclusive' or 'Inclusive') and rows in order: "
        "[{description, hsnSac, quantity, unit, rate, discount, taxable, gstRate, cgst, sgst, igst, cess, lineTotal}].",
        {
            "type": "object",
            "required": ["taxBasis", "rows", "detectedLabels"],
            "properties": {
                "taxBasis": {"type": "string"},
                "rows": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": [
                            "description",
                            "hsnSac",
                            "quantity",
                            "unit",
                            "rate",
                            "discount",
                            "taxable",
                            "gstRate",
                            "cgst",
                            "sgst",
                            "igst",
                            "cess",
                            "lineTotal",
                        ],
                        "properties": {
                            "description": {"type": "string"},
                            "hsnSac": {"type": "string"},
                            "quantity": {"type": "number"},
                            "unit": {"type": "string"},
                            "rate": {"type": "number"},
                            "discount": {"type": "number"},
                            "taxable": {"type": "number"},
                            "gstRate": {"type": "number"},
                            "cgst": {"type": "number"},
                            "sgst": {"type": "number"},
                            "igst": {"type": "number"},
                            "cess": {"type": "number"},
                            "lineTotal": {"type": "number"},
                        },
                    },
                },
            },
        },
    ),
    "hsn_classification": _with_detected_labels_schema(
        "Read ONLY the HSN / GST % rate columns in this cropped region carefully. Preserve explicit 0% rates. "
        "Return JSON with rows: [{description, hsnSac, taxable, gstRate, cgst, sgst, igst}].",
        {
            "type": "object",
            "required": ["rows", "detectedLabels"],
            "properties": {
                "rows": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["description", "hsnSac", "taxable", "gstRate", "cgst", "sgst", "igst"],
                        "properties": {
                            "description": {"type": "string"},
                            "hsnSac": {"type": "string"},
                            "taxable": {"type": "number"},
                            "gstRate": {"type": "number"},
                            "cgst": {"type": "number"},
                            "sgst": {"type": "number"},
                            "igst": {"type": "number"},
                        },
                    },
                },
            },
        },
    ),
    "tax_summary_slab": _with_detected_labels_schema(
        "Read ONLY the Tax / HSN Summary & GST Slab region carefully. Return JSON with "
        "taxableTotal, cgstTotal, sgstTotal, igstTotal, cessTotal, taxBasis ('Exclusive' or 'Inclusive'), "
        "and gstSlabs: [{gstRate, taxable, cgst, sgst, igst, cess}].",
        {
            "type": "object",
            "required": ["taxableTotal", "cgstTotal", "sgstTotal", "igstTotal", "taxBasis", "detectedLabels"],
            "properties": {
                "taxableTotal": {"type": "number"},
                "cgstTotal": {"type": "number"},
                "sgstTotal": {"type": "number"},
                "igstTotal": {"type": "number"},
                "cessTotal": {"type": "number"},
                "taxBasis": {"type": "string"},
                "gstSlabs": {"type": "array"},
            },
        },
    ),
    "discount_charges": _with_detected_labels_schema(
        "The user marked this cropped region specifically as a DISCOUNT / SCHEME / REBATE / CREDIT NOTE area "
        "(labels such as Total Sch(INR), Total Scheme, Scheme Disc, Other Disc, DB Disc, Special Disc, Cash Disc, CD, TD, Rebate, Less, Cr.Note). "
        "Extract ONLY the rupee discount/scheme/credit-note amount(s) — NEVER put percentage values (such as 3.00% under Sch(%)) into discountTotal. "
        "If a Total / -Total / Sub Total row is shown at the bottom of a scheme/discount table, return ONLY that total amount (NEVER add detail rows on top of their own Total row). "
        "Note whether this discount is deducted BEFORE tax on line items ('PreTax') or deducted AFTER tax from invoice total ('PostTax'). "
        "Return JSON with discountTotal, invoiceDiscount, discountMode ('PreTax' or 'PostTax'), and creditNoteTotal.",
        {
            "type": "object",
            "required": ["discountTotal", "invoiceDiscount", "discountMode", "creditNoteTotal", "detectedLabels"],
            "properties": {
                "discountTotal": {"type": "number"},
                "invoiceDiscount": {"type": "number"},
                "discountMode": {"type": "string"},
                "creditNoteTotal": {"type": "number"},
            },
        },
    ),
    "round_off": _with_detected_labels_schema(
        "Read ONLY the Round Off line in this cropped region carefully. "
        "Return roundOff as a POSITIVE number (e.g. 0.08) unless a minus sign '-', '(-)', '(0.08)', or 'Less' is literally printed next to the value.",
        {
            "type": "object",
            "required": ["roundOff", "detectedLabels"],
            "properties": {
                "roundOff": {"type": "number"},
            },
        },
    ),
    "footer_grand_total": _with_detected_labels_schema(
        "Read ONLY the Grand Total / Net Payable / Amount in Words region carefully. Return JSON with "
        "invoiceTotal, roundOff (signed), creditNoteTotal, and amountInWordsText.",
        TARGETED_FOOTER_SCHEMA,
    ),
    "qr_cross_check": _with_detected_labels_schema(
        "Read ONLY the NIC e-Invoice / IRN / Acknowledgement details printed in this cropped region carefully. "
        "Copy the exact 64-character hex IRN (digits 0-9 and letters a-f only, never invent characters), "
        "the numeric Ack No. (10 to 20 digits), and Ack Date (YYYY-MM-DD; Indian dates are ALWAYS DD/MM/YYYY day-first, NEVER US MM/DD/YYYY). "
        "Leave any absent field empty.",
        {
            "type": "object",
            "required": ["irn", "ackNo", "ackDate", "detectedLabels"],
            "properties": {
                "irn": {"type": "string"},
                "ackNo": {"type": "string"},
                "ackDate": {"type": "string"},
            },
        },
    ),
}


def _crop_normalized_region_png(
    image_path: Path,
    out_png: Path,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    *,
    min_width: int = 900,
    orient_deg: int = 0,
    mask_boxes_norm: Optional[List[Tuple[float, float, float, float]]] = None,
) -> Path:
    """Losslessly crop normalized [0..1] box from image_path to out_png, masking overlapping genuine peer zones and rotating upright."""
    import math
    from PIL import Image, ImageDraw

    out_png.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(image_path) as raw_im:
        im = raw_im.convert("RGB")
        w, h = im.size
        fx1 = max(0.0, min(0.98, float(x1)))
        fy1 = max(0.0, min(0.98, float(y1)))
        fx2 = max(fx1 + 0.02, min(1.0, float(x2)))
        fy2 = max(fy1 + 0.02, min(1.0, float(y2)))
        px1 = max(0, int(round(fx1 * w)))
        py1 = max(0, int(round(fy1 * h)))
        px2 = min(w, max(px1 + 16, int(round(fx2 * w))))
        py2 = min(h, max(py1 + 16, int(round(fy2 * h))))
        crop = im.crop((px1, py1, px2, py2))
        cw, ch = crop.size
        if mask_boxes_norm and cw > 0 and ch > 0:
            draw = ImageDraw.Draw(crop)
            crop_area = float(cw * ch)
            for mb in mask_boxes_norm:
                if not mb or len(mb) != 4:
                    continue
                mx1 = max(0, int(math.floor(float(mb[0]) * w)) - px1)
                my1 = max(0, int(math.floor(float(mb[1]) * h)) - py1)
                mx2 = min(cw, int(math.ceil(float(mb[2]) * w)) - px1)
                my2 = min(ch, int(math.ceil(float(mb[3]) * h)) - py1)
                if mx2 <= mx1 + 2 or my2 <= my1 + 2:
                    continue
                inter_area = float((mx2 - mx1) * (my2 - my1))
                if inter_area >= 0.95 * crop_area:
                    continue
                draw.rectangle((mx1, my1, mx2, my2), fill=(255, 255, 255))

        rot = ((int(orient_deg or 0) % 360) + 360) % 360
        if rot == 90:
            crop = crop.transpose(Image.Transpose.ROTATE_270)
        elif rot == 180:
            crop = crop.transpose(Image.Transpose.ROTATE_180)
        elif rot == 270:
            crop = crop.transpose(Image.Transpose.ROTATE_90)

        cw, ch = crop.size
        if cw < min_width and cw > 0:
            scale = min(3.0, float(min_width) / float(cw))
            crop = crop.resize((int(round(cw * scale)), max(16, int(round(ch * scale)))), Image.Resampling.LANCZOS)
        crop.save(out_png, format="PNG")
    return out_png


def _clean_candidate_label_text(raw_lbl: str) -> str:
    txt = re.sub(r"\s+", " ", str(raw_lbl or "").strip())
    txt = re.sub(r"\s*[:\-–]+\s*(?:₹|rs\.?|inr)?\s*-?[0-9][0-9,]*(?:\.\d+)?\s*$", "", txt, flags=re.IGNORECASE)
    txt = re.sub(r"\s+(?:₹|rs\.?)?\s*-?[0-9][0-9,]*\.\d{2}\s*$", "", txt, flags=re.IGNORECASE)
    return txt.strip(" :-–|\t")


def _extract_candidate_labels_from_ocr_and_obj(
    obj: Optional[Dict[str, Any]],
    raw_txt: str,
    *,
    prefer_obj_labels: bool = False,
) -> List[str]:
    from ai_self_learning import is_noise_region_label

    seen_norm: set[str] = set()
    out: List[str] = []
    raw_s = str(raw_txt or "")
    raw_alpha_tokens = {t for t in re.findall(r"[a-z]{2,}", raw_s.lower())}
    raw_norm = re.sub(r"[^a-z0-9]+", "", raw_s.lower())

    def _add(cand: str, verify_against_ocr: bool = False) -> None:
        cleaned = _clean_candidate_label_text(cand)
        if not cleaned or not re.search(r"[A-Za-z]{2,}", cleaned):
            return
        if is_noise_region_label(cleaned):
            return
        if verify_against_ocr and raw_alpha_tokens:
            c_toks = [t for t in re.findall(r"[a-z]{2,}", cleaned.lower())]
            if c_toks and not any((t in raw_alpha_tokens) or (len(t) >= 3 and t in raw_norm) for t in c_toks):
                return
        nrm = re.sub(r"[^a-z0-9]+", "", cleaned.lower())
        if len(nrm) < 3 or nrm in seen_norm:
            return
        seen_norm.add(nrm)
        out.append(cleaned[:80])

    if isinstance(obj, dict):
        raw_det = obj.get("detectedLabels")
        if isinstance(raw_det, list):
            for entry in raw_det:
                _add(str(entry or ""), verify_against_ocr=True)
        elif isinstance(raw_det, str) and raw_det.strip():
            _add(raw_det, verify_against_ocr=True)
        if prefer_obj_labels and out:
            return out

    if prefer_obj_labels:
        # Never scrape arbitrary body text / handwritten OCR tokens from item_table crops when structured headers weren't returned.
        return out

    for ln in raw_s.splitlines():
        s = ln.strip()
        if not s:
            continue
        m_kv = re.match(r"^([A-Za-z][A-Za-z0-9\s/().%\-]{2,48}?)\s*[:\-–]\s*.+$", s)
        if m_kv:
            _add(m_kv.group(1))
            continue
        m_num = re.match(r"^([A-Za-z][A-Za-z0-9\s/().%\-]{2,48}?)\s+-?[0-9][0-9,]*\.\d{2}\s*$", s)
        if m_num:
            _add(m_num.group(1))
            continue
        if len(s) <= 42 and not re.search(r"\d", s):
            _add(s)

    return out


def _is_noise_discount_learned_label(label: str) -> bool:
    s = re.sub(r"\s+", " ", str(label or "").strip())
    if not s or re.search(r"\d{2,}", s):
        return True
    low = s.lower()
    if any(
        bad in low
        for bad in (
            "free product",
            "initiative name",
            "initiativename",
            "product name",
            "particulars",
            "credit note number",
            "wslaundry",
            "abtmk",
            "abtmik",
        )
    ):
        return True
    toks = re.findall(r"[A-Za-z]+", s)
    if not toks:
        return True
    if len(toks) == 1 and len(toks[0]) <= 4 and toks[0].lower() not in ("disc", "less", "sch", "cd", "td", "cn"):
        return True
    if re.search(r"[a-z][A-Z][a-z]|[A-Z]{2,}[a-z]+[A-Z]", s) and not any(
        k in low for k in ("disc", "scheme", "rebate", "credit", "round", "charge", "less", "payout", "deduct")
    ):
        return True
    return False


def _infer_learned_field_role(canon_agent: str, label_text: str) -> str:
    from ai_self_learning import canonical_label_signature, label_has_percent_semantics, normalize_region_label

    sig = canonical_label_signature(label_text)
    norm = normalize_region_label(label_text)
    if canon_agent == "discount_charges":
        if "roundoff" in sig or "rounding" in norm or "roundoff" in norm:
            return "round_off"
        if "creditnote" in sig or "crnote" in norm:
            return "credit_note"
        if label_has_percent_semantics(label_text):
            return "disc_pct"
        return "disc"
    if canon_agent == "tax_summary_slab":
        if "taxable" in sig:
            return "taxable_total"
        if "cgst" in sig:
            return "cgst_total"
        if "sgst" in sig or "utgst" in sig:
            return "sgst_total"
        if "igst" in sig:
            return "igst_total"
        return "tax_summary"
    if canon_agent == "line_items":
        if "quantity" in sig or "qty" in norm:
            return "qty"
        if any(k in sig or k in norm for k in ("rate", "price", "mrp")):
            return "rate"
        if any(k in sig or k in norm for k in ("taxable", "assessable")):
            return "taxable"
        if any(k in sig or k in norm for k in ("description", "particular", "item", "product", "goods")):
            return "desc"
        if any(k in sig or k in norm for k in ("amount", "amt", "total", "value", "net")):
            return "total"
        return ""
    if canon_agent == "hsn_classification":
        return "hsn" if "hsn" in norm or "sac" in norm else "gstrate"
    if canon_agent == "totals_words":
        return "grand_total"
    return canon_agent


def _parse_discount_text_fallback(crop_text: str) -> Optional[Dict[str, Any]]:
    from ai_self_learning import label_has_percent_semantics

    if not str(crop_text or "").strip():
        return None
    out: Dict[str, Any] = {}
    disc_vals: List[float] = []
    labels: List[str] = []
    non_disc_re = re.compile(
        r"\b(?:material|gross|taxable|net\s*payable|invoice\s*amt|total\s*amt|cgst|sgst|igst|utgst|cess|round|tcs|collectable|sub\s*total)\b",
        re.IGNORECASE,
    )
    disc_kw_re = re.compile(
        r"\b(?:sch(?:eme)?|disc(?:ount)?|rebate|prom(?:o)?|trade|cash|special|other\s*disc|db\s*disc|bngws)\b",
        re.IGNORECASE,
    )
    lines = [ln.strip() for ln in crop_text.splitlines() if ln.strip()]
    pending_label = ""
    for s in lines:
        m = re.search(
            r"^([A-Za-z][A-Za-z0-9\s/().&%\-:]*?)\s*[:\-–]?\s*(?:₹|rs\.?|inr)?\s*(-?[0-9][0-9,]*\.\d{2})\s*-?$",
            s,
            re.IGNORECASE,
        )
        if m:
            lbl_raw = m.group(1)
            lbl = _clean_candidate_label_text(lbl_raw)
            val = clean_num(m.group(2))
            low_l = lbl.lower()
            is_pct = label_has_percent_semantics(lbl_raw) and "inr" not in low_l and "amt" not in low_l
            pending_label = ""
            if "credit" in low_l or "cr note" in low_l or "cr.note" in low_l:
                if lbl:
                    labels.append(lbl)
                out["creditNoteTotal"] = round2(abs(val))
            elif not is_pct and not non_disc_re.search(low_l) and (disc_kw_re.search(low_l) or len(lines) <= 2):
                if lbl:
                    labels.append(lbl)
                if abs(val) > 0.0:
                    disc_vals.append(round2(abs(val)))
            continue

        m_num = re.fullmatch(r"(?:₹|rs\.?|inr)?\s*(-?[0-9][0-9,]*\.\d{2})\s*-?", s, re.IGNORECASE)
        if m_num:
            if pending_label:
                lbl = _clean_candidate_label_text(pending_label)
                low_l = lbl.lower()
                is_pct = label_has_percent_semantics(pending_label) and "inr" not in low_l and "amt" not in low_l
                val = clean_num(m_num.group(1))
                if "credit" in low_l or "cr note" in low_l or "cr.note" in low_l:
                    if lbl:
                        labels.append(lbl)
                    out["creditNoteTotal"] = round2(abs(val))
                elif not is_pct and not non_disc_re.search(low_l) and disc_kw_re.search(low_l):
                    if lbl:
                        labels.append(lbl)
                    if abs(val) > 0.0:
                        disc_vals.append(round2(abs(val)))
                pending_label = ""
            continue

        if re.fullmatch(r"\(\s*(?:inr|rs\.?|₹)\s*\)", s, re.IGNORECASE) and pending_label:
            pending_label = f"{pending_label} {s}".strip()
        elif re.search(r"[A-Za-z]{2,}", s):
            cand_lbl = _clean_candidate_label_text(s)
            if cand_lbl and "round" not in cand_lbl.lower():
                pending_label = cand_lbl
            else:
                pending_label = ""
        else:
            pending_label = ""

    if disc_vals:
        if len(disc_vals) >= 2 and sum(disc_vals[:-1]) > 0.0 and abs(disc_vals[-1] - sum(disc_vals[:-1])) <= 0.05:
            disc_sum = round2(disc_vals[-1])
        else:
            disc_sum = round2(sum(disc_vals))
        out["discountTotal"] = disc_sum
        out["invoiceDiscount"] = disc_sum
        out["discountMode"] = "PreTax"
    if labels:
        out["detectedLabels"] = labels
    return out if (out.get("discountTotal") or out.get("creditNoteTotal") is not None) else None


def _rapidocr_boxes_fallback(crop_png: Path) -> Tuple[str, List[Dict[str, Any]]]:
    try:
        from PIL import Image

        with Image.open(crop_png) as cim:
            cw, ch = cim.size
        cw = max(1, cw)
        ch = max(1, ch)
        res = None
        try:
            import region_locator

            ocr_eng = region_locator._get_rapid_ocr()
            if ocr_eng is not None:
                with region_locator._RAPID_OCR_LOCK:
                    res, _ = ocr_eng(str(crop_png))
        except Exception:
            res = None
        if res is None:
            from rapidocr_onnxruntime import RapidOCR

            try:
                engine = RapidOCR(use_cls=False, intra_op_num_threads=4, inter_op_num_threads=1)
            except TypeError:
                engine = RapidOCR()
            res, _ = engine(str(crop_png))
        if not res:
            return "", []
        boxes: List[Dict[str, Any]] = []
        lines_out: List[str] = []
        for item in res:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            poly, txt = item[0], str(item[1] or "").strip()
            if not txt:
                continue
            lines_out.append(txt)
            if isinstance(poly, (list, tuple)) and poly:
                xs = [float(pt[0]) / cw for pt in poly]
                ys = [float(pt[1]) / ch for pt in poly]
                x1, x2 = max(0.0, min(xs)), min(1.0, max(xs))
                y1, y2 = max(0.0, min(ys)), min(1.0, max(ys))
            else:
                x1, y1, x2, y2 = 0.0, 0.0, 1.0, 1.0
            boxes.append({"text": txt, "x1": x1, "y1": y1, "x2": x2, "y2": y2, "xc": 0.5 * (x1 + x2), "yc": 0.5 * (y1 + y2)})
        boxes.sort(key=lambda b: (b["yc"], b["x1"]))
        return "\n".join(lines_out), boxes
    except Exception:
        return "", []


def _rapidocr_text_fallback(crop_png: Path) -> str:
    txt, _ = _rapidocr_boxes_fallback(crop_png)
    return txt


def _extract_discount_rupee_from_crop(
    crop_text: str,
    word_boxes: List[Dict[str, Any]],
    active_row_count: int = 0,
) -> float:
    from ai_self_learning import label_has_percent_semantics

    if not word_boxes and not crop_text:
        return 0.0
    if word_boxes:
        norm_boxes: List[Dict[str, Any]] = []
        for raw_b in word_boxes:
            x1 = float(raw_b.get("x1", 0.0) or 0.0)
            y1 = float(raw_b.get("y1", 0.0) or 0.0)
            x2 = float(raw_b.get("x2", x1) or x1)
            y2 = float(raw_b.get("y2", y1) or y1)
            norm_boxes.append({
                **raw_b,
                "x1": x1,
                "y1": y1,
                "x2": x2,
                "y2": y2,
                "xc": float(raw_b.get("xc", 0.5 * (x1 + x2))),
                "yc": float(raw_b.get("yc", 0.5 * (y1 + y2))),
                "text": str(raw_b.get("text") or ""),
            })
        pct_headers: List[Dict[str, Any]] = []
        rupee_headers: List[Dict[str, Any]] = []
        for b in norm_boxes:
            t = str(b.get("text") or "").strip()
            if not t or re.fullmatch(r"[\d.,\-+%₹]+", t):
                continue
            if (b["x2"] - b["x1"]) > 0.65:
                continue
            if label_has_percent_semantics(t):
                pct_headers.append(b)
            elif any(k in t.lower() for k in ("inr", "sch", "disc", "scheme", "amt", "rebate", "cr.note", "credit")):
                rupee_headers.append(b)

        def _is_under_pct_col(bx: Dict[str, Any]) -> bool:
            if "%" in bx["text"]:
                return True
            if not pct_headers:
                return False
            near_pct = min(abs(bx["xc"] - ph["xc"]) for ph in pct_headers)
            near_inr = min((abs(bx["xc"] - rh["xc"]) for rh in rupee_headers), default=99.0)
            in_pct_span = any((ph["x1"] - 0.04) <= bx["xc"] <= (ph["x2"] + 0.04) for ph in pct_headers)
            return (in_pct_span or near_pct <= 0.14) and near_pct < near_inr

        # Horizontal key-value row pass (e.g. "Total Scheme (INR) | 16.64" on the same y-band) before vertical hdr_floor
        rows_kv: List[List[Dict[str, Any]]] = []
        for b in sorted(norm_boxes, key=lambda bx: (bx["yc"], bx["x1"])):
            placed_kv = False
            for r_grp in rows_kv:
                avg_yc = sum(x["yc"] for x in r_grp) / len(r_grp)
                if abs(b["yc"] - avg_yc) <= 0.055:
                    r_grp.append(b)
                    placed_kv = True
                    break
            if not placed_kv:
                rows_kv.append([b])

        kv_nums: List[float] = []
        kv_saw_pair = False
        _kv_disc_re = re.compile(r"(?:sch|disc|scheme|rebate|prom|trade|cash|special|other)", re.IGNORECASE)
        _kv_reject_re = re.compile(
            r"(?:material|gross|taxable|net\s*payable|invoice\s*amt|total\s*amt|cgst|sgst|igst|utgst|cess|round|tcs|collectable)",
            re.IGNORECASE,
        )
        for r_grp in rows_kv:
            r_sorted = sorted(r_grp, key=lambda bx: bx["x1"])
            amt_boxes: List[Tuple[Dict[str, Any], float]] = []
            lbl_boxes: List[Dict[str, Any]] = []
            for bx in r_sorted:
                t_bx = str(bx.get("text") or "").strip()
                m_kv = re.fullmatch(r"(?:₹|rs\.?|inr)?\s*(-?[0-9][0-9,]*\.\d{2})\s*-?", t_bx, re.IGNORECASE)
                if m_kv:
                    amt_boxes.append((bx, round2(abs(clean_num(m_kv.group(1))))))
                elif not re.fullmatch(r"[\d.,\-+%₹]+", t_bx):
                    lbl_boxes.append(bx)
            if not amt_boxes or not lbl_boxes:
                continue
            for v_bx, v_val in amt_boxes:
                left_toks = [lb["text"] for lb in lbl_boxes if lb["x1"] < v_bx["x1"] - 0.01 and lb["x2"] <= v_bx["x1"] + 0.04]
                left_lbl = " ".join(left_toks).strip()
                if not left_lbl:
                    continue
                low_left = left_lbl.lower()
                if _kv_reject_re.search(low_left):
                    continue
                if label_has_percent_semantics(left_lbl) and "inr" not in low_left and "amt" not in low_left:
                    continue
                if _kv_disc_re.search(low_left):
                    kv_saw_pair = True
                    kv_nums.append(v_val)
                    break

        if kv_saw_pair:
            pos_kv = [v for v in kv_nums if v > 0.0]
            if pos_kv:
                if len(pos_kv) >= 2 and sum(pos_kv[:-1]) > 0.0 and abs(pos_kv[-1] - sum(pos_kv[:-1])) <= 0.05:
                    return round2(pos_kv[-1])
                return round2(sum(pos_kv))

        hdr_floor = max((b["y2"] for b in (pct_headers + rupee_headers) if b["yc"] <= 0.38), default=0.0)
        all_col_nums: List[float] = []
        for b in norm_boxes:
            if hdr_floor > 0.0 and b["yc"] < hdr_floor - 0.01:
                continue
            t = str(b.get("text") or "").strip()
            m_n = re.fullmatch(r"(?:₹|rs\.?|inr)?\s*(-?[0-9][0-9,]*\.\d{2})\s*-?", t, re.IGNORECASE)
            if not m_n:
                continue
            if _is_under_pct_col(b):
                continue
            val = round2(abs(clean_num(m_n.group(1))))
            all_col_nums.append(val)

        if all_col_nums:
            if (
                (len(all_col_nums) >= 3 or (len(all_col_nums) == 2 and active_row_count == 1))
                and sum(all_col_nums[:-1]) > 0.0
                and abs(all_col_nums[-1] - sum(all_col_nums[:-1])) <= 0.05
            ):
                return round2(all_col_nums[-1])
            pos_nums = [v for v in all_col_nums if v > 0.0]
            if pos_nums:
                if len(pos_nums) >= 2 and sum(pos_nums[:-1]) > 0.0 and abs(pos_nums[-1] - sum(pos_nums[:-1])) <= 0.05 and len(all_col_nums) > len(pos_nums):
                    return round2(pos_nums[-1])
                return round2(sum(pos_nums))

    kv_fallback = _parse_discount_text_fallback(crop_text)
    if kv_fallback and float(kv_fallback.get("discountTotal") or 0.0) > 0.0:
        return round2(float(kv_fallback["discountTotal"]))
    return 0.0


def _extract_roundoff_from_crop(crop_text: str) -> Tuple[Optional[float], bool]:
    if not str(crop_text or "").strip():
        return None, False
    for ln in crop_text.splitlines():
        s = ln.strip()
        if not s:
            continue
        low_s = s.lower()
        if "round" not in low_s and len(crop_text.splitlines()) > 3:
            continue
        m = re.search(r"(\(\s*-?\s*\d+(?:\.\d{1,2})?\s*\)|[-+]?\s*0?\.\d{2}\s*-?|[-+]?\s*[0-2]\.\d{2}\s*-?)", s)
        if not m:
            continue
        tok = m.group(1).strip()
        has_neg = (
            tok.startswith("-")
            or tok.endswith("-")
            or ("(" in tok and ")" in tok)
            or bool(re.search(r"\(\s*-\s*\)|\bless\b", low_s))
        )
        val = round2(abs(clean_num(tok.replace("(", "").replace(")", "").rstrip("-"))))
        if val <= 5.0:
            return (-val if has_neg else val), has_neg
    return None, False


def run_user_region_reocr(
    wo: Dict[str, Any],
    region_items: List[Dict[str, Any]],
    *,
    llama_server: Path,
    qwen_model: Path,
    qwen_mmproj: Optional[Path],
    work_dir: Path,
    client_gstin: str = "",
    direction: str = "Auto",
    memory_db: str = "",
    threads: int = 8,
    cache_dir: Optional[Path] = None,
    server_session: Optional[Any] = None,
    existing_regions: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Crop and re-OCR ONLY user-selected/adjusted agent bounding boxes without re-running the whole invoice."""
    from ai_self_learning import canonical_agent_name, canonical_label_signature, check_label_ownership_conflict, label_has_percent_semantics, normalize_region_label
    from gst_parser import build_gst_slabs

    t0 = time.perf_counter()
    if not region_items:
        return {"ok": False, "improved": False, "reason": "no_regions_requested", "regionsUpdated": []}

    img_candidates = [
        Path(str(p))
        for p in (wo.get("preprocessedImages") or wo.get("renderedPageImages") or [])
        if str(p).strip() and Path(str(p)).is_file()
    ]
    if not img_candidates:
        return {"ok": False, "improved": False, "reason": "no_source_images", "regionsUpdated": []}

    own_session: Optional[Any] = None
    sess = server_session
    remote_fallback_used = False

    def _start_local_qwen_session() -> Optional[Any]:
        nonlocal own_session, sess
        if not (qwen_model and Path(qwen_model).is_file() and llama_server and Path(llama_server).is_file()):
            return None
        log_dir = Path(work_dir) / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        local_sess = LlamaServerSession(
            str(llama_server),
            str(qwen_model),
            str(qwen_mmproj) if (qwen_mmproj and Path(qwen_mmproj).is_file()) else None,
            log_dir,
            threads=threads,
            ctx=8192,
            parallel=1,
            flash_attn="on",
            kv_quant="q8_0",
            no_warmup=True,
        )
        local_sess.__enter__()
        own_session = local_sess
        sess = local_sess
        return local_sess

    if sess is None:
        rcfg = get_remote_gpu_config(cache_dir)
        if rcfg:
            own_session = RemoteLlamaSession(str(rcfg["url"]), role="qwen", api_key=str(rcfg.get("apiKey") or ""))
            sess = own_session
        elif qwen_model and Path(qwen_model).is_file():
            _start_local_qwen_session()

    def _call_region_vlm(
        crop_path: Path,
        prompt_text: str,
        *,
        max_tokens: int,
        timeout_s: int,
        json_schema: Optional[Dict[str, Any]],
        warnings_out: List[str],
    ) -> Optional[Dict[str, Any]]:
        nonlocal sess, own_session, remote_fallback_used
        if sess is None:
            return None
        data_url = img_to_data_url(str(crop_path))
        try:
            return sess.chat_image_stream(
                data_url,
                prompt_text,
                max_tokens=max_tokens,
                timeout_s=timeout_s,
                json_schema=json_schema,
            )
        except Exception as vlm_ex:
            if isinstance(sess, RemoteLlamaSession) and server_session is None and not remote_fallback_used:
                remote_fallback_used = True
                warnings_out.append(f"Remote GPU Qwen failed ({vlm_ex}); fell back to local CPU Qwen.")
                try:
                    local_s = _start_local_qwen_session()
                    if local_s is not None:
                        return local_s.chat_image_stream(
                            data_url,
                            prompt_text,
                            max_tokens=max_tokens,
                            timeout_s=timeout_s,
                            json_schema=json_schema,
                        )
                except Exception as loc_ex:
                    warnings_out.append(f"Local Qwen fallback failed ({loc_ex}); using RapidOCR fallback.")
                    return None
            else:
                warnings_out.append(f"VLM region call failed ({vlm_ex}); using RapidOCR fallback.")
            return None

    try:
        cand_canon = json.loads(json.dumps(wo.get("canonical") or {}))
        cand_canon.setdefault("seller", {"name": "", "gstin": "", "address": "", "pan": "", "pincode": ""})
        cand_canon.setdefault("buyer", {"name": "", "gstin": "", "address": "", "pan": "", "pincode": ""})
        new_raw = str(wo.get("rawOcrText") or "")
        prep_dir = Path(work_dir) / "user_reocr"
        regions_updated: List[str] = []
        corrections: List[str] = []
        reocr_warnings: List[str] = []
        parsed_ok_indices: set[int] = set()
        failed_warning_by_idx: Dict[int, str] = {}
        amt_words_override: Optional[float] = None
        printed_total_override: Optional[bool] = None

        regions_pool = [
            r for r in (existing_regions if existing_regions is not None else (wo.get("agentRegions") or []))
            if isinstance(r, dict)
        ]
        genuine_agents = {
            canonical_agent_name(str(r.get("agentName") or ""))
            for r in regions_pool
            if bool(r.get("hasRegion")) and bool(r.get("passed", True))
        }
        _CONTAINER_PAIRS = {
            ("discount_charges", "line_items"),
            ("round_off", "line_items"),
            ("hsn_classification", "line_items"),
            ("line_items", "hsn_classification"),
        }

        sup_gstin = str((cand_canon.get("seller") or {}).get("gstin") or "").strip().upper()
        pending_learned_labels: List[Dict[str, Any]] = []
        skipped_conflict_labels: List[Dict[str, str]] = []
        excluded_overlaps: List[Dict[str, Any]] = []
        seen_pending: set[Tuple[str, str, str]] = set()
        orient_by_page: Dict[int, int] = {}
        discount_box_entries: List[Dict[str, Any]] = []
        discount_entry_by_req_idx: Dict[int, Dict[str, Any]] = {}
        discount_entry_by_rid: Dict[str, Dict[str, Any]] = {}
        requested_disc_rids: set[str] = {
            str(it.get("regionId") or "").strip().lower()
            for it in region_items
            if canonical_agent_name(str(it.get("agentName") or "")) == "discount_charges"
            and str(it.get("regionId") or "").strip()
        }
        has_disc_request = any(canonical_agent_name(str(it.get("agentName") or "")) == "discount_charges" for it in region_items)
        untouched_disc_prs = [
            pr for pr in regions_pool
            if canonical_agent_name(str(pr.get("agentName") or "")) == "discount_charges"
            and bool(pr.get("hasRegion"))
            and not (str(pr.get("regionId") or "").strip() and str(pr.get("regionId") or "").strip().lower() in requested_disc_rids)
        ]
        for pr in untouched_disc_prs:
            pr_rid = str(pr.get("regionId") or "").strip()
            p_props = pr.get("properties") if isinstance(pr.get("properties"), dict) else {}
            if "boxDiscountAmount" not in p_props and "boxCreditNoteAmount" not in p_props:
                if has_disc_request and len(untouched_disc_prs) == 1:
                    d_mode_seed = "PostTax" if str(cand_canon.get("discountMode") or "").strip().lower() == "posttax" else "PreTax"
                    seed_disc = round2(abs(float(
                        (cand_canon.get("postTaxDiscountTotal") if d_mode_seed == "PostTax" else cand_canon.get("invoiceDiscount")) or 0.0
                    )))
                    seed_cn = round2(abs(float(cand_canon.get("creditNoteTotal") or 0.0)))
                    p_props["boxDiscountAmount"] = f"{seed_disc:.2f}"
                    p_props["boxDiscountMode"] = d_mode_seed
                    p_props["boxCreditNoteAmount"] = f"{seed_cn:.2f}"
                    p_props["boxAlreadyNetted"] = "false"
                    pr["properties"] = p_props
                else:
                    continue
            try:
                s_disc = round2(abs(float(p_props.get("boxDiscountAmount") or 0.0)))
            except Exception:
                s_disc = 0.0
            try:
                raw_cn_s = str(p_props.get("boxCreditNoteAmount") or "").strip()
                s_cn = round2(abs(float(raw_cn_s))) if raw_cn_s != "" else -1.0
            except Exception:
                s_cn = -1.0
            s_dm = "PostTax" if str(p_props.get("boxDiscountMode") or "").strip().lower() == "posttax" else "PreTax"
            s_sigs = {
                canonical_label_signature(lbl)
                for lbl in re.split(r"[,;]+", str(p_props.get("boxLabels") or ""))
                if lbl.strip()
            }
            s_sigs.discard("")
            sib_entry = {
                "regionId": pr_rid,
                "reqIdx": -1,
                "disc": s_disc,
                "sigs": s_sigs,
                "mode": s_dm,
                "cn": s_cn,
                "alreadyNetted": str(p_props.get("boxAlreadyNetted") or "").lower() == "true",
                "isUntouchedSibling": True,
                "labels": [lbl.strip() for lbl in re.split(r"[,;]+", str(p_props.get("boxLabels") or "")) if lbl.strip()],
            }
            discount_box_entries.append(sib_entry)
            if pr_rid:
                discount_entry_by_rid[pr_rid.lower()] = sib_entry
        explicit_roundoff_updated = False
        reocr_item_results: List[Tuple[Dict[str, Any], str, str]] = []

        for idx, item in enumerate(region_items):
            raw_agent_name = str(item.get("agentName") or "").strip()
            if not raw_agent_name:
                continue
            agent_name = _AGENT_NAME_ALIASES.get(raw_agent_name, raw_agent_name)
            canon_agent = canonical_agent_name(raw_agent_name)
            page_idx = max(0, min(len(img_candidates) - 1, int(item.get("pageIndex") or 0)))
            explicit_img = str(item.get("imagePath") or "").strip()
            src_img = Path(explicit_img) if (explicit_img and Path(explicit_img).is_file()) else img_candidates[page_idx]

            bx1 = max(0.0, min(0.98, float(item.get("x1") or 0.0)))
            by1 = max(0.0, min(0.98, float(item.get("y1") or 0.0)))
            bx2 = max(bx1 + 0.02, min(1.0, float(item.get("x2") or 1.0)))
            by2 = max(by1 + 0.02, min(1.0, float(item.get("y2") or 1.0)))
            box_area = max(1e-6, (bx2 - bx1) * (by2 - by1))

            orient_deg = int(item.get("detectedOrientationDeg") or 0)
            if orient_deg == 0:
                orient_deg = next(
                    (
                        int(r.get("detectedOrientationDeg") or 0)
                        for r in regions_pool
                        if int(r.get("pageIndex") or 0) == page_idx
                        and int(r.get("detectedOrientationDeg") or 0) in (90, 180, 270)
                    ),
                    0,
                )
            if orient_deg != 0:
                orient_by_page[page_idx] = orient_deg

            # Layer 1: Geometric exclusion / masking of already-genuine peer zones
            mask_boxes_norm: List[Tuple[float, float, float, float]] = []
            fully_inside_peer: Optional[str] = None
            box_w = max(1e-6, bx2 - bx1)
            box_h = max(1e-6, by2 - by1)
            for pr in regions_pool:
                if not bool(pr.get("hasRegion")) or not bool(pr.get("passed", True)):
                    continue
                if int(pr.get("pageIndex") or 0) != page_idx:
                    continue
                peer_ag = canonical_agent_name(str(pr.get("agentName") or ""))
                if not peer_ag or peer_ag == canon_agent:
                    continue
                if (canon_agent, peer_ag) in _CONTAINER_PAIRS:
                    continue
                peer_src = f"{pr.get('sourceEngine') or ''} {pr.get('extractedBy') or ''}".lower()
                if "heuristic_fallback" in peer_src:
                    continue
                px1 = float(pr.get("x1") or 0.0)
                py1 = float(pr.get("y1") or 0.0)
                px2 = float(pr.get("x2") or 0.0)
                py2 = float(pr.get("y2") or 0.0)
                if (px2 - px1) <= 0.005 or (py2 - py1) <= 0.005:
                    continue
                ix1 = max(bx1, px1)
                iy1 = max(by1, py1)
                ix2 = min(bx2, px2)
                iy2 = min(by2, py2)
                if ix2 <= ix1 or iy2 <= iy1:
                    continue
                inter_w = ix2 - ix1
                inter_h = iy2 - iy1
                inter_ratio = (inter_w * inter_h) / box_area
                if inter_ratio >= 0.95:
                    fully_inside_peer = peer_ag
                    break
                if inter_ratio < 0.04 or inter_w < 0.04 * box_w or inter_h < 0.04 * box_h:
                    continue
                mask_boxes_norm.append((px1, py1, px2, py2))
                excluded_overlaps.append({
                    "targetAgent": canon_agent,
                    "maskedPeerAgent": peer_ag,
                    "overlapRatio": round(inter_ratio, 3),
                })

            if fully_inside_peer is not None:
                skipped_conflict_labels.append({
                    "labelText": f"Drawn area already owned by genuine {fully_inside_peer}",
                    "requestedAgent": canon_agent,
                    "ownerAgent": fully_inside_peer,
                    "reason": "box_inside_genuine_zone",
                })
                corrections.append(f"{canon_agent}: skipped because drawn box fell entirely inside genuine {fully_inside_peer} zone")
                continue

            crop_png = _crop_normalized_region_png(
                src_img,
                prep_dir / f"{src_img.stem}_{agent_name}_{idx}.png",
                bx1,
                by1,
                bx2,
                by2,
                orient_deg=orient_deg,
                mask_boxes_norm=mask_boxes_norm,
            )
            hint = str(item.get("userHint") or "").strip()

            qr_handled = False
            if agent_name == "qr_cross_check":
                from qr_decode import decode_qr_from_image
                from gst_parser import extract_einvoice_details

                qr_decoded = False
                einv_qr: Dict[str, Any] = {}
                try:
                    qr_res = decode_qr_from_image(str(crop_png))
                except Exception:
                    qr_res = {}
                if isinstance(qr_res, dict) and (qr_res.get("einvoice_found") or qr_res.get("detected")):
                    qr_decoded = True
                    qr_res_copy = dict(qr_res)
                    qr_res_copy.setdefault("detected", True)
                    wo["qrInfo"] = qr_res_copy
                    einv_qr = qr_res.get("einvoice") if isinstance(qr_res.get("einvoice"), dict) else {}
                    einv_tot = round2(clean_num(einv_qr.get("totalValue") or einv_qr.get("TotInvVal")))
                    if einv_tot > 0.0:
                        cand_canon["invoiceTotal"] = einv_tot

                def _norm_irn_64(raw_irn: Any) -> str:
                    s_irn = re.sub(r"[^0-9A-Za-z]", "", str(raw_irn or "").strip())
                    if len(s_irn) != 64:
                        return ""
                    s_irn = s_irn.replace("O", "0").replace("o", "0").replace("I", "1").replace("l", "1").lower()
                    if re.fullmatch(r"[0-9a-f]{64}", s_irn) and re.search(r"[0-9]", s_irn) and re.search(r"[a-f]", s_irn):
                        return s_irn
                    return ""

                qr_irn_v = _norm_irn_64(einv_qr.get("irn") or einv_qr.get("Irn") or "")
                qr_ack_v = re.sub(r"[^0-9]", "", str(einv_qr.get("ackNo") or einv_qr.get("AckNo") or ""))
                if not (10 <= len(qr_ack_v) <= 20):
                    qr_ack_v = ""
                qr_dt_raw = str(einv_qr.get("ackDate") or einv_qr.get("AckDt") or "").strip()
                qr_dt_v = normalize_date(qr_dt_raw) if qr_dt_raw else ""
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", qr_dt_v):
                    qr_dt_v = ""

                crop_text = ""
                obj = None
                if (not qr_decoded) or (not qr_irn_v) or (not qr_ack_v) or (not qr_dt_v):
                    crop_text, _ = _rapidocr_boxes_fallback(crop_png)
                    if sess is not None:
                        p_qr, s_qr = _USER_REGION_PROMPTS["qr_cross_check"]
                        full_qr_prompt = p_qr + (f"\nUser instruction / hint: {hint}" if hint else "")
                        res_qr = _call_region_vlm(
                            crop_png,
                            full_qr_prompt,
                            max_tokens=512,
                            timeout_s=180,
                            json_schema=s_qr,
                            warnings_out=reocr_warnings,
                        )
                        obj = _parse_json_object_reply(str((res_qr or {}).get("text") or ""))

                parsed_einv_txt = extract_einvoice_details(crop_text, qr_einvoice=einv_qr if einv_qr else None)
                q_irn_v = _norm_irn_64((obj or {}).get("irn") or "")
                q_ack_v = re.sub(r"[^0-9]", "", str((obj or {}).get("ackNo") or ""))
                if not (10 <= len(q_ack_v) <= 20):
                    q_ack_v = ""
                q_dt_raw = str((obj or {}).get("ackDate") or "").strip()
                q_dt_v = _guard_indian_ddmm_date(q_dt_raw, crop_text or new_raw) if q_dt_raw else ""
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", q_dt_v):
                    q_dt_v = ""

                final_irn = qr_irn_v or q_irn_v or _norm_irn_64(parsed_einv_txt.get("irn") or "")
                final_ack = qr_ack_v or q_ack_v or str(parsed_einv_txt.get("ackNo") or "").strip()
                final_dt = qr_dt_v or q_dt_v or str(parsed_einv_txt.get("ackDate") or "").strip()
                if final_irn:
                    cand_canon["irn"] = final_irn
                if final_ack:
                    cand_canon["ackNo"] = final_ack
                if final_dt:
                    cand_canon["ackDate"] = final_dt

                cand_labels = _extract_candidate_labels_from_ocr_and_obj(obj, crop_text, prefer_obj_labels=True)
                if qr_decoded or final_irn or final_ack or final_dt:
                    parsed_ok_indices.add(idx)
                    regions_updated.append(agent_name)
                    parts_desc = []
                    if qr_decoded:
                        parts_desc.append("QR decoded")
                    if final_irn:
                        parts_desc.append(f"IRN {final_irn[:12]}...")
                    if final_ack:
                        parts_desc.append(f"Ack# {final_ack}")
                    if final_dt:
                        parts_desc.append(f"Date {final_dt}")
                    corrections.append(f"qr_cross_check: {', '.join(parts_desc)} from user crop")
                else:
                    w_msg = f"{canon_agent}: No e-Invoice QR, IRN, Ack No, or Ack Date found in the cropped area."
                    reocr_warnings.append(w_msg)
                    failed_warning_by_idx[idx] = w_msg
                qr_handled = True

            if not qr_handled:
                prompt_tpl, schema_tpl = _USER_REGION_PROMPTS.get(
                    agent_name,
                    _with_detected_labels_schema(
                        f"Read this invoice region ({agent_name}) carefully and return clean JSON matching invoice fields.",
                        {"type": "object", "properties": {}},
                    ),
                )
                full_prompt = prompt_tpl + (f"\nUser instruction / hint: {hint}" if hint else "")
                obj = None
                crop_text, crop_word_boxes = _rapidocr_boxes_fallback(crop_png)
                if sess is not None:
                    res = _call_region_vlm(
                        crop_png,
                        full_prompt,
                        max_tokens=2048 if agent_name == "item_table" else (1536 if agent_name in ("hsn_classification", "tax_summary_slab") else 512),
                        timeout_s=180,
                        json_schema=schema_tpl,
                        warnings_out=reocr_warnings,
                    )
                    obj = _parse_json_object_reply(str((res or {}).get("text") or ""))

                fb_ro_val: Optional[float] = None
                fb_ro_neg = False
                if agent_name == "discount_charges":
                    if obj is None and crop_text:
                        obj = _parse_discount_text_fallback(crop_text)
                    qwen_disc = round2(
                        max(
                            abs(clean_num((obj or {}).get("discountTotal"))),
                            abs(clean_num((obj or {}).get("invoiceDiscount"))),
                        )
                    )
                    if qwen_disc <= 0.0:
                        cur_pos_cnt = sum(
                            1
                            for r in (cand_canon.get("rows") or [])
                            if isinstance(r, dict)
                            and str(r.get("rowKind") or "Item") != "IgnoredSummary"
                            and (float(r.get("taxable") or 0.0) > 0.0 or float(r.get("ocrBaseAmount") or 0.0) > 0.0)
                        )
                        fb_disc = _extract_discount_rupee_from_crop(crop_text, crop_word_boxes, active_row_count=cur_pos_cnt)
                        if fb_disc > 0.0:
                            obj = dict(obj) if isinstance(obj, dict) else {}
                            obj["discountTotal"] = fb_disc
                            obj["invoiceDiscount"] = fb_disc
                elif agent_name == "round_off":
                    fb_ro_val, fb_ro_neg = _extract_roundoff_from_crop(crop_text)
                    if obj is None and fb_ro_val is not None:
                        obj = {"roundOff": fb_ro_val}

                cand_labels = _extract_candidate_labels_from_ocr_and_obj(
                    obj,
                    crop_text,
                    prefer_obj_labels=(canon_agent in ("line_items", "discount_charges")),
                )

            if agent_name == "supplier_identity":
                if obj:
                    sg_raw = str(obj.get("sellerGstin") or "")
                    sg, sg_ok, _ = repair_gstin(sg_raw)
                    if sg_ok:
                        cand_canon["seller"]["gstin"] = sg
                    sname = clean_party_name_candidate(str(obj.get("sellerName") or ""))
                    if sname:
                        cand_canon["seller"]["name"] = sname
                    span = re.sub(r"[^A-Z0-9]", "", str(obj.get("sellerPan") or "").upper())
                    if len(span) == 10:
                        cand_canon["seller"]["pan"] = span
                    elif sg_ok:
                        cand_canon["seller"]["pan"] = sg[2:12]
                    saddr = str(obj.get("sellerAddress") or "").strip()
                    if saddr:
                        cand_canon["seller"]["address"] = saddr
                    spin = re.sub(r"\D", "", str(obj.get("sellerPincode") or ""))
                    if len(spin) == 6:
                        cand_canon["seller"]["pincode"] = spin
                    corrections.append("supplier_identity updated from cropped region")
                    parsed_ok_indices.add(idx)
                    regions_updated.append(agent_name)
                elif crop_text:
                    from gst_parser import extract_party_address_and_pan, find_gstins_in_text

                    g_hits = find_gstins_in_text(crop_text)
                    if g_hits:
                        cand_canon["seller"]["gstin"] = g_hits[0]
                    info = extract_party_address_and_pan(crop_text, cand_canon["seller"].get("gstin") or "", role="seller")
                    for k in ("address", "pan", "pincode"):
                        if info.get(k):
                            cand_canon["seller"][k] = info[k]
                    if g_hits or any(info.get(k) for k in ("address", "pan", "pincode")):
                        corrections.append("supplier_identity parsed via RapidOCR fallback")
                        parsed_ok_indices.add(idx)
                        regions_updated.append(agent_name)
                    else:
                        w_msg = f"{canon_agent}: Region Re-OCR could not extract supplier details from the cropped area."
                        reocr_warnings.append(w_msg)
                        failed_warning_by_idx[idx] = w_msg
                else:
                    w_msg = f"{canon_agent}: Region Re-OCR could not extract supplier details from the cropped area."
                    reocr_warnings.append(w_msg)
                    failed_warning_by_idx[idx] = w_msg

            elif agent_name == "buyer_identity":
                if obj:
                    bg, bg_ok, _ = repair_gstin(str(obj.get("buyerGstin") or ""))
                    if bg_ok:
                        cand_canon["buyer"]["gstin"] = bg
                    bname = clean_party_name_candidate(str(obj.get("buyerName") or ""))
                    if bname:
                        cand_canon["buyer"]["name"] = bname
                    bpan = re.sub(r"[^A-Z0-9]", "", str(obj.get("buyerPan") or "").upper())
                    if len(bpan) == 10:
                        cand_canon["buyer"]["pan"] = bpan
                    elif bg_ok:
                        cand_canon["buyer"]["pan"] = bg[2:12]
                    baddr = str(obj.get("buyerAddress") or "").strip()
                    if baddr:
                        cand_canon["buyer"]["address"] = baddr
                    bpin = re.sub(r"\D", "", str(obj.get("buyerPincode") or ""))
                    if len(bpin) == 6:
                        cand_canon["buyer"]["pincode"] = bpin
                    corrections.append("buyer_identity updated from cropped region")
                    parsed_ok_indices.add(idx)
                    regions_updated.append(agent_name)
                else:
                    w_msg = f"{canon_agent}: Region Re-OCR could not extract buyer details from the cropped area."
                    reocr_warnings.append(w_msg)
                    failed_warning_by_idx[idx] = w_msg

            elif agent_name == "invoice_header":
                if obj:
                    if str(obj.get("invoiceNumber") or "").strip():
                        cand_canon["invoiceNumber"] = str(obj["invoiceNumber"]).strip()
                    dt = _guard_indian_ddmm_date(str(obj.get("invoiceDate") or ""), crop_text or new_raw)
                    if dt:
                        cand_canon["invoiceDate"] = dt
                    if str(obj.get("placeOfSupply") or "").strip():
                        cand_canon["placeOfSupply"] = str(obj["placeOfSupply"]).strip()
                    if str(obj.get("documentType") or "").strip():
                        cand_canon["documentType"] = str(obj["documentType"]).strip()
                    if "reverseCharge" in obj:
                        cand_canon["reverseCharge"] = bool(obj["reverseCharge"])
                    corrections.append("invoice_header updated from cropped region")
                    parsed_ok_indices.add(idx)
                    regions_updated.append(agent_name)
                else:
                    w_msg = f"{canon_agent}: Region Re-OCR could not extract invoice header fields from the cropped area."
                    reocr_warnings.append(w_msg)
                    failed_warning_by_idx[idx] = w_msg

            elif agent_name == "item_table":
                raw_rows = obj.get("rows") if (obj and isinstance(obj.get("rows"), list)) else None
                new_rows: List[Dict[str, Any]] = []
                if raw_rows:
                    basis = str(obj.get("taxBasis") or "").strip()
                    if basis in ("Exclusive", "Inclusive"):
                        cand_canon["taxBasis"] = basis
                    old_rows = cand_canon.get("rows") or []
                    crop_has_tax = any(
                        clean_num(rr.get("gstRate")) > 0.0
                        or clean_num(rr.get("cgst")) > 0.0
                        or clean_num(rr.get("sgst")) > 0.0
                        or clean_num(rr.get("igst")) > 0.0
                        for rr in raw_rows
                        if isinstance(rr, dict)
                    )
                    sg_h = str((cand_canon.get("seller") or {}).get("gstin") or "")
                    bg_h = str((cand_canon.get("buyer") or {}).get("gstin") or "")
                    is_interstate = (
                        float(cand_canon.get("igstTotal") or 0.0) > 0.01
                        and float(cand_canon.get("cgstTotal") or 0.0) <= 0.01
                        and float(cand_canon.get("sgstTotal") or 0.0) <= 0.01
                    ) or (len(sg_h) >= 2 and len(bg_h) >= 2 and sg_h[:2].upper() != bg_h[:2].upper())
                    locked_pos_rates = {
                        round2(float(r.get("gstRate") or 0.0))
                        for r in old_rows
                        if isinstance(r, dict) and r.get("lockGstRate") and float(r.get("gstRate") or 0.0) > 0.0
                    }
                    uniform_locked_rate = next(iter(locked_pos_rates)) if len(locked_pos_rates) == 1 else 0.0
                    header_has_tax = (
                        float(cand_canon.get("cgstTotal") or 0.0)
                        + float(cand_canon.get("sgstTotal") or 0.0)
                        + float(cand_canon.get("igstTotal") or 0.0)
                    ) > 0.01

                    for r_i, rr in enumerate(raw_rows):
                        if not isinstance(rr, dict):
                            continue
                        prev_row = old_rows[r_i] if r_i < len(old_rows) and isinstance(old_rows[r_i], dict) else {}
                        locked_zero = bool(prev_row.get("lockGstRate") and float(prev_row.get("gstRate") or 0.0) == 0.0)
                        tx_v = round2(clean_num(rr.get("taxable")))
                        lt_v = round2(clean_num(rr.get("lineTotal")))
                        gr_v = 0.0 if locked_zero else round2(clean_num(rr.get("gstRate")))
                        cg_v = 0.0 if locked_zero else round2(clean_num(rr.get("cgst")))
                        sg_v = 0.0 if locked_zero else round2(clean_num(rr.get("sgst")))
                        ig_v = 0.0 if locked_zero else round2(clean_num(rr.get("igst")))
                        cs_v = round2(clean_num(rr.get("cess")))

                        rate_preserved = False
                        if not crop_has_tax and not locked_zero:
                            prev_rate = round2(float(prev_row.get("gstRate") or 0.0))
                            preserved_rate = 0.0
                            if prev_row.get("lockGstRate") and prev_rate > 0.0:
                                preserved_rate = prev_rate
                            elif uniform_locked_rate > 0.0:
                                preserved_rate = uniform_locked_rate
                            elif header_has_tax and prev_rate > 0.0:
                                preserved_rate = prev_rate
                            if preserved_rate > 0.0:
                                gr_v = preserved_rate
                                rate_preserved = True
                                if tx_v > 0.0:
                                    if is_interstate:
                                        cg_v = 0.0
                                        sg_v = 0.0
                                        ig_v = round2(tx_v * gr_v / 100.0)
                                    else:
                                        half_t = round2(tx_v * (gr_v / 2.0) / 100.0)
                                        cg_v = half_t
                                        sg_v = half_t
                                        ig_v = 0.0
                                    lt_v = round2(tx_v + cg_v + sg_v + ig_v + cs_v)

                        if lt_v <= 0.0 and tx_v > 0.0:
                            lt_v = round2(tx_v + cg_v + sg_v + ig_v + cs_v)
                        rate_src = (
                            "explicit_zero"
                            if gr_v == 0.0
                            else (str(prev_row.get("gstRateSource") or "user_override") if rate_preserved else "user_region_reocr")
                        )
                        lock_rate = bool(
                            locked_zero
                            or prev_row.get("lockGstRate")
                            or (rate_preserved and uniform_locked_rate > 0.0)
                        )
                        row_dict = {
                            "description": str(rr.get("description") or "").strip(),
                            "hsnSac": str(rr.get("hsnSac") or "").strip(),
                            "quantity": clean_num(rr.get("quantity")),
                            "unit": str(rr.get("unit") or "").strip(),
                            "rate": clean_num(rr.get("rate")),
                            "discount": round2(clean_num(rr.get("discount"))),
                            "taxable": tx_v,
                            "gstRate": gr_v,
                            "cgst": cg_v,
                            "sgst": sg_v,
                            "igst": ig_v,
                            "cess": cs_v,
                            "lineTotal": lt_v,
                            "ocrBaseAmount": lt_v if str(cand_canon.get("taxBasis") or "").lower() == "inclusive" else tx_v,
                            "ocrRawGstRate": gr_v,
                            "gstRateSource": rate_src,
                            "rowKind": "Item",
                            "lockGstRate": lock_rate,
                        }
                        if row_dict["description"] or tx_v > 0.0 or lt_v > 0.0:
                            new_rows.append(row_dict)
                if new_rows:
                    cand_canon["rows"] = new_rows
                    cand_canon["taxableTotal"] = round2(sum(r["taxable"] for r in new_rows))
                    cand_canon["cgstTotal"] = round2(sum(r["cgst"] for r in new_rows))
                    cand_canon["sgstTotal"] = round2(sum(r["sgst"] for r in new_rows))
                    cand_canon["igstTotal"] = round2(sum(r["igst"] for r in new_rows))
                    cand_canon["cessTotal"] = round2(sum(r["cess"] for r in new_rows))
                    cand_canon["gstSlabs"] = build_gst_slabs(new_rows)
                    corrections.append(f"item_table re-read {len(new_rows)} row(s) from cropped region")
                    parsed_ok_indices.add(idx)
                    regions_updated.append(agent_name)
                else:
                    w_msg = f"{canon_agent}: Region Re-OCR could not extract line item rows from the cropped area; previous rows were kept."
                    reocr_warnings.append(w_msg)
                    failed_warning_by_idx[idx] = w_msg

            elif agent_name == "hsn_classification":
                if obj and isinstance(obj.get("rows"), list) and obj["rows"]:
                    cur_rows = cand_canon.get("rows") or []
                    for idx_r, rr in enumerate(obj["rows"]):
                        if idx_r >= len(cur_rows) or not isinstance(rr, dict):
                            continue
                        cur_r = cur_rows[idx_r]
                        if str(rr.get("hsnSac") or "").strip():
                            cur_r["hsnSac"] = str(rr["hsnSac"]).strip()
                        if not (bool(cur_r.get("lockGstRate")) and float(cur_r.get("gstRate") or 0.0) == 0.0):
                            if rr.get("gstRate") is not None:
                                cur_r["gstRate"] = round2(clean_num(rr.get("gstRate")))
                                cur_r["ocrRawGstRate"] = cur_r["gstRate"]
                                cur_r["gstRateSource"] = "explicit_zero" if cur_r["gstRate"] == 0.0 else "user_region_reocr"
                    corrections.append("hsn_classification updated from cropped region")
                    parsed_ok_indices.add(idx)
                    regions_updated.append(agent_name)
                else:
                    w_msg = f"{canon_agent}: Region Re-OCR could not extract HSN/GST rows from the cropped area."
                    reocr_warnings.append(w_msg)
                    failed_warning_by_idx[idx] = w_msg

            elif agent_name == "tax_summary_slab":
                if obj:
                    for k in ("taxableTotal", "cgstTotal", "sgstTotal", "igstTotal", "cessTotal"):
                        if obj.get(k) is not None and clean_num(obj.get(k)) >= 0.0:
                            cand_canon[k] = round2(clean_num(obj.get(k)))
                    if str(obj.get("taxBasis") or "") in ("Exclusive", "Inclusive"):
                        cand_canon["taxBasis"] = str(obj["taxBasis"])
                    if isinstance(obj.get("gstSlabs"), list) and obj["gstSlabs"]:
                        cand_canon["gstSlabs"] = obj["gstSlabs"]
                    corrections.append("tax_summary_slab updated from cropped region")
                    parsed_ok_indices.add(idx)
                    regions_updated.append(agent_name)
                else:
                    w_msg = f"{canon_agent}: Region Re-OCR could not extract tax slab totals from the cropped area."
                    reocr_warnings.append(w_msg)
                    failed_warning_by_idx[idx] = w_msg

            elif agent_name == "discount_charges":
                if obj is not None:
                    b_disc = round2(
                        max(
                            abs(clean_num(obj.get("discountTotal"))),
                            abs(clean_num(obj.get("invoiceDiscount"))),
                            abs(clean_num(obj.get("discountAmount"))),
                        )
                    )
                    raw_cn_obj = obj.get("creditNoteTotal") if obj.get("creditNoteTotal") is not None else obj.get("creditNoteAmount")
                    b_cn = round2(abs(clean_num(raw_cn_obj))) if raw_cn_obj is not None else -1.0
                    explicit_item_dm = str(item.get("discountMode") or "").strip()
                    raw_dm = str(explicit_item_dm or obj.get("discountMode") or cand_canon.get("discountMode") or "PreTax").strip()
                    b_dm = "PostTax" if raw_dm.lower() == "posttax" else "PreTax"
                    b_sigs = {
                        canonical_label_signature(lbl)
                        for lbl in cand_labels
                        if not label_has_percent_semantics(lbl)
                        and not _is_noise_discount_learned_label(lbl)
                        and _infer_learned_field_role("discount_charges", lbl) in ("disc", "discount_charges")
                    }
                    b_sigs.discard("")
                    req_rid_d = str(item.get("regionId") or "").strip()
                    d_entry = {
                        "regionId": req_rid_d,
                        "reqIdx": idx,
                        "disc": b_disc,
                        "sigs": b_sigs,
                        "mode": b_dm,
                        "cn": b_cn,
                        "alreadyNetted": False,
                        "isUntouchedSibling": False,
                        "labels": [l for l in cand_labels if not _is_noise_discount_learned_label(l)][:6],
                    }
                    discount_box_entries.append(d_entry)
                    discount_entry_by_req_idx[idx] = d_entry
                    if req_rid_d:
                        discount_entry_by_rid[req_rid_d.lower()] = d_entry
                    reocr_item_results.append((item, canon_agent, agent_name))
                    parsed_ok_indices.add(idx)
                    regions_updated.append(agent_name)
                else:
                    w_msg = f"{canon_agent}: Region Re-OCR could not extract discount/scheme values from the cropped area."
                    reocr_warnings.append(w_msg)
                    failed_warning_by_idx[idx] = w_msg

            elif agent_name == "round_off":
                if obj and obj.get("roundOff") is not None:
                    explicit_roundoff_updated = True
                    ro_v = round2(clean_num(obj.get("roundOff")))
                    if fb_ro_val is not None and not fb_ro_neg and ro_v < 0.0:
                        post_d = (
                            abs(float(cand_canon.get("invoiceDiscount") or 0.0))
                            if str(cand_canon.get("discountMode") or "").lower() == "posttax"
                            else 0.0
                        )
                        base_g = round2(
                            float(cand_canon.get("taxableTotal") or 0.0)
                            + float(cand_canon.get("cgstTotal") or 0.0)
                            + float(cand_canon.get("sgstTotal") or 0.0)
                            + float(cand_canon.get("igstTotal") or 0.0)
                            + float(cand_canon.get("cessTotal") or 0.0)
                            - float(cand_canon.get("creditNoteTotal") or 0.0)
                            - post_d
                        )
                        cur_inv = float(cand_canon.get("invoiceTotal") or 0.0)
                        neg_fits = cur_inv > 0.0 and abs((base_g - abs(ro_v)) - cur_inv) <= 0.02 < abs((base_g + abs(ro_v)) - cur_inv)
                        if not neg_fits:
                            ro_v = round2(abs(ro_v))
                    cand_canon["roundOff"] = ro_v
                    corrections.append(f"round_off updated to {ro_v:+.2f} from cropped region")
                    reocr_item_results.append((item, canon_agent, agent_name))
                    parsed_ok_indices.add(idx)
                    regions_updated.append(agent_name)
                else:
                    w_msg = f"{canon_agent}: Region Re-OCR could not extract a round-off value from the cropped area."
                    reocr_warnings.append(w_msg)
                    failed_warning_by_idx[idx] = w_msg

            elif agent_name == "footer_grand_total":
                if obj:
                    f_inv = round2(clean_num(obj.get("invoiceTotal")))
                    if f_inv > 0.0:
                        cand_canon["invoiceTotal"] = f_inv
                        printed_total_override = True
                    if obj.get("roundOff") is not None:
                        cand_canon["roundOff"] = round2(clean_num(obj.get("roundOff")))
                    if obj.get("creditNoteTotal") is not None:
                        cand_canon["creditNoteTotal"] = round2(abs(clean_num(obj.get("creditNoteTotal"))))
                    f_words = str(obj.get("amountInWordsText") or "").strip()
                    if f_words:
                        phrase = f_words if re.search(r"\b(?:rupees|inr|rs\.?)\b", f_words, re.I) else f"Rupees {f_words} Only"
                        w_val = extract_amount_in_words(phrase)
                        if w_val and w_val > 0.0:
                            amt_words_override = round2(w_val)
                        new_raw = new_raw.rstrip() + f"\n{phrase}\n"
                    corrections.append("footer_grand_total updated from cropped region")
                    parsed_ok_indices.add(idx)
                    regions_updated.append(agent_name)
                else:
                    w_msg = f"{canon_agent}: Region Re-OCR could not extract grand total from the cropped area."
                    reocr_warnings.append(w_msg)
                    failed_warning_by_idx[idx] = w_msg
            elif agent_name == "qr_cross_check":
                pass
            else:
                if obj is not None:
                    parsed_ok_indices.add(idx)
                    regions_updated.append(agent_name)
                else:
                    w_msg = f"{canon_agent}: Region Re-OCR could not parse structured fields from the cropped area."
                    reocr_warnings.append(w_msg)
                    failed_warning_by_idx[idx] = w_msg

            # Layer 2 + Staged Learning: extract candidate printed labels, check ownership conflict,
            # and stage into pendingLearnedLabels (NEVER commit to DB on Re-OCR — commit ONLY on confirmation!).
            if idx not in parsed_ok_indices:
                continue
            for lbl in cand_labels:
                if canon_agent == "discount_charges" and _is_noise_discount_learned_label(lbl):
                    continue
                is_conf, owner_ag, c_reason = check_label_ownership_conflict(
                    lbl,
                    canon_agent,
                    db_path=memory_db,
                    supplier_gstin=sup_gstin,
                    genuine_agents=genuine_agents,
                )
                if is_conf:
                    if owner_ag and c_reason != "noise_label":
                        skipped_conflict_labels.append({
                            "labelText": lbl,
                            "requestedAgent": canon_agent,
                            "ownerAgent": owner_ag,
                            "reason": c_reason,
                        })
                    continue
                f_role = _infer_learned_field_role(canon_agent, lbl)
                if not f_role:
                    continue
                l_norm = normalize_region_label(lbl)
                k_pend = (canon_agent, f_role, l_norm)
                if l_norm and k_pend not in seen_pending:
                    seen_pending.add(k_pend)
                    d_mode_val = ""
                    if canon_agent == "discount_charges":
                        d_mode_val = str(
                            (obj.get("discountMode") if isinstance(obj, dict) else "")
                            or cand_canon.get("discountMode")
                            or "PreTax"
                        )
                        # Mathematically guard against staging a PreTax row/scheme discount as PostTax
                        if d_mode_val.strip().lower() == "posttax":
                            _c_tx = float(cand_canon.get("taxableTotal") or 0.0)
                            _c_tax = (
                                float(cand_canon.get("cgstTotal") or 0.0)
                                + float(cand_canon.get("sgstTotal") or 0.0)
                                + float(cand_canon.get("igstTotal") or 0.0)
                                + float(cand_canon.get("cessTotal") or 0.0)
                            )
                            _c_cn = float(cand_canon.get("creditNoteTotal") or 0.0)
                            _c_ro = float(cand_canon.get("roundOff") or 0.0)
                            _c_tot = float(cand_canon.get("invoiceTotal") or 0.0)
                            _c_post = float(cand_canon.get("postTaxDiscountTotal") or 0.0)
                            _c_disc = float(cand_canon.get("discountTotal") or 0.0)
                            if (
                                _c_tot > 0.0
                                and _c_post <= 0.0
                                and _c_disc > 0.0
                                and abs((_c_tx + _c_tax - _c_cn + _c_ro) - _c_tot) <= 0.50
                            ):
                                d_mode_val = "PreTax"
                    pending_learned_labels.append({
                        "agentName": canon_agent,
                        "fieldRole": f_role,
                        "labelText": lbl,
                        "labelNorm": l_norm,
                        "userHint": hint,
                        "discountMode": d_mode_val,
                        "source": "user_region_reocr",
                    })

        # Combined multi-box discount recalculation (isolated per-box PreTax vs PostTax, anti-double-counting)
        if discount_box_entries:
            chosen_entries: List[Dict[str, Any]] = []
            for entry in discount_box_entries:
                b_disc = float(entry["disc"])
                b_sigs = entry["sigs"]
                b_dm = str(entry["mode"] or "PreTax")
                is_dup = False
                if b_disc > 0.0:
                    for existing in chosen_entries:
                        if abs(b_disc - float(existing["disc"])) <= 0.02 and (
                            (b_sigs and existing["sigs"] and (b_sigs & existing["sigs"]))
                            or ((not b_sigs or not existing["sigs"]) and b_dm == existing["mode"])
                        ):
                            is_dup = True
                            break
                if not is_dup:
                    chosen_entries.append(entry)

            pre_entries = [e for e in chosen_entries if str(e["mode"]).lower() != "posttax" and float(e["disc"]) > 0.0]
            post_entries = [e for e in chosen_entries if str(e["mode"]).lower() == "posttax" and float(e["disc"]) > 0.0]
            pre_tax_disc = round2(sum(float(e["disc"]) for e in pre_entries))
            post_tax_disc = round2(sum(float(e["disc"]) for e in post_entries))
            eff_disc = round2(pre_tax_disc + post_tax_disc)

            cn_pos_vals: List[float] = []
            for e in chosen_entries:
                cv = float(e.get("cn", -1.0))
                if cv > 0.0 and not any(abs(cv - pcv) <= 0.02 for pcv in cn_pos_vals):
                    cn_pos_vals.append(round2(cv))
            if any(float(e.get("cn", -1.0)) >= 0.0 for e in chosen_entries):
                cand_canon["creditNoteTotal"] = round2(sum(cn_pos_vals))

            d_mode = "PostTax" if (post_tax_disc > 0.0 and pre_tax_disc <= 0.0) else "PreTax"
            cand_canon["discountMode"] = d_mode
            cand_canon["postTaxDiscountTotal"] = post_tax_disc
            cand_canon["discountTotal"] = eff_disc
            cand_canon["invoiceDiscount"] = post_tax_disc if d_mode == "PostTax" else pre_tax_disc

            cur_rows = [r for r in (cand_canon.get("rows") or []) if isinstance(r, dict)]
            pos_rows = [
                r for r in cur_rows
                if str(r.get("rowKind") or "Item") != "IgnoredSummary"
                and (float(r.get("taxable") or 0.0) > 0.0 or float(r.get("ocrBaseAmount") or 0.0) > 0.0)
            ]
            pre_already_netted = False
            use_cur_as_netted = False
            if eff_disc > 0.0 and pos_rows:
                is_incl = str(cand_canon.get("taxBasis") or "Exclusive").lower() == "inclusive"
                base_vals = []
                cur_tx_vals = []
                for r in pos_rows:
                    tx_cur = float(r.get("taxable") or 0.0)
                    d_cur = float(r.get("discount") or 0.0)
                    obase = float(r.get("ocrBaseAmount") or 0.0)
                    cur_tx_vals.append(round2(tx_cur))
                    if obase > 0.0 and (not is_incl or obase >= tx_cur):
                        base_vals.append(round2(obase))
                    else:
                        base_vals.append(round2(tx_cur + d_cur))
                sum_base = round2(sum(base_vals))
                sum_cur = round2(sum(cur_tx_vals))
                sg_c = str((cand_canon.get("seller") or {}).get("gstin") or "")
                bg_c = str((cand_canon.get("buyer") or {}).get("gstin") or "")
                is_igst_doc = (
                    float(cand_canon.get("igstTotal") or 0.0) > 0.0
                    and float(cand_canon.get("cgstTotal") or 0.0) == 0.0
                    and float(cand_canon.get("sgstTotal") or 0.0) == 0.0
                ) or (len(sg_c) >= 2 and len(bg_c) >= 2 and sg_c[:2].upper() != bg_c[:2].upper())

                def _row_taxes_for_tx(rw_d: Dict[str, Any], tx_amt: float) -> Tuple[float, float, float]:
                    gr_x = float(rw_d.get("gstRate") or 0.0)
                    if gr_x > 0.0 and tx_amt > 0.0:
                        if is_igst_doc:
                            return 0.0, 0.0, round2(tx_amt * gr_x / 100.0)
                        half_x = round2(tx_amt * gr_x / 200.0)
                        return half_x, half_x, 0.0
                    return 0.0, 0.0, 0.0

                cur_tot_chk = float(cand_canon.get("invoiceTotal") or 0.0)
                cn_v = float(cand_canon.get("creditNoteTotal") or 0.0)
                ro_v = float(cand_canon.get("roundOff") or 0.0)
                cess_v = round2(sum(float(r.get("cess") or 0.0) for r in cur_rows if str(r.get("rowKind") or "Item") != "IgnoredSummary"))

                if pre_tax_disc > 0.0 and sum_base > pre_tax_disc:
                    tax_cur = 0.0
                    for rw, c_val in zip(pos_rows, cur_tx_vals):
                        cg_c, sg_c2, ig_c = _row_taxes_for_tx(rw, c_val)
                        tax_cur = round2(tax_cur + cg_c + sg_c2 + ig_c)
                    grand_cur = round2(sum_cur + tax_cur + cess_v - cn_v - post_tax_disc)

                    tax_a = 0.0
                    for rw, b_val in zip(pos_rows, base_vals):
                        cg_a, sg_a, ig_a = _row_taxes_for_tx(rw, b_val)
                        tax_a = round2(tax_a + cg_a + sg_a + ig_a)
                    grand_a = round2(sum_base + tax_a + cess_v - cn_v - post_tax_disc)

                    rem_tmp = pre_tax_disc
                    tx_b_sum = 0.0
                    tax_b = 0.0
                    for ri, (rw, b_val) in enumerate(zip(pos_rows, base_vals)):
                        if ri == len(pos_rows) - 1:
                            dp_b = round2(rem_tmp)
                        else:
                            dp_b = round2(pre_tax_disc * b_val / sum_base)
                            rem_tmp = round2(rem_tmp - dp_b)
                        tx_b = round2(max(0.0, b_val - dp_b))
                        tx_b_sum = round2(tx_b_sum + tx_b)
                        cg_b, sg_b, ig_b = _row_taxes_for_tx(rw, tx_b)
                        tax_b = round2(tax_b + cg_b + sg_b + ig_b)
                    grand_b = round2(tx_b_sum + tax_b + cess_v - cn_v - post_tax_disc)

                    words_chk = extract_amount_in_words(new_raw)
                    ref_tot = cur_tot_chk if cur_tot_chk > 0.0 else (words_chk if words_chk and words_chk > 0.0 else 0.0)
                    if ref_tot > 0.0:
                        best_diff_cur = min(abs((grand_cur + ro_v) - ref_tot), abs(grand_cur - ref_tot))
                        best_diff_a = min(abs((grand_a + ro_v) - ref_tot), abs(grand_a - ref_tot))
                        best_diff_b = min(abs((grand_b + ro_v) - ref_tot), abs(grand_b - ref_tot))
                        if best_diff_cur <= 1.50 and best_diff_b > best_diff_cur + 1.00:
                            pre_already_netted = True
                            use_cur_as_netted = True
                        elif best_diff_a <= 1.50 and best_diff_b > best_diff_a + 1.00:
                            pre_already_netted = True

                apply_pre_ded = pre_tax_disc > 0.0 and not pre_already_netted and sum_base > pre_tax_disc
                if apply_pre_ded or pre_already_netted or post_tax_disc > 0.0:
                    rem_d = pre_tax_disc
                    for ri, (rw, b_val) in enumerate(zip(pos_rows, base_vals)):
                        if apply_pre_ded:
                            if ri == len(pos_rows) - 1:
                                d_part = round2(rem_d)
                            else:
                                d_part = round2(pre_tax_disc * b_val / sum_base)
                                rem_d = round2(rem_d - d_part)
                            new_tx = round2(max(0.0, b_val - d_part))
                            rw["discount"] = round2(d_part)
                        else:
                            new_tx = round2(cur_tx_vals[ri]) if use_cur_as_netted else round2(b_val)
                            if not pre_already_netted:
                                rw["discount"] = 0.0
                        rw["taxable"] = new_tx
                        if not is_incl:
                            rw["ocrBaseAmount"] = round2(cur_tx_vals[ri]) if use_cur_as_netted else round2(b_val)
                        cs_r = round2(float(rw.get("cess") or 0.0))
                        cg_n, sg_n, ig_n = _row_taxes_for_tx(rw, new_tx)
                        rw["cgst"] = cg_n
                        rw["sgst"] = sg_n
                        rw["igst"] = ig_n
                        rw["lineTotal"] = round2(new_tx + cg_n + sg_n + ig_n + cs_r)

                    for pe in pre_entries:
                        pe["alreadyNetted"] = bool(pre_already_netted)

                    cand_canon["taxableTotal"] = round2(sum(float(r.get("taxable") or 0.0) for r in cur_rows if str(r.get("rowKind") or "Item") != "IgnoredSummary"))
                    cand_canon["invoiceDiscount"] = (
                        post_tax_disc if d_mode == "PostTax" else (0.0 if pre_already_netted else pre_tax_disc)
                    )
                    row_disc_sum = round2(sum(float(r.get("discount") or 0.0) for r in cur_rows if str(r.get("rowKind") or "Item") != "IgnoredSummary"))
                    cand_canon["discountTotal"] = round2(max(pre_tax_disc, row_disc_sum) + post_tax_disc) if pre_already_netted else (
                        round2(post_tax_disc) if d_mode == "PostTax" else round2(row_disc_sum + post_tax_disc)
                    )
                    cand_canon["cgstTotal"] = round2(sum(float(r.get("cgst") or 0.0) for r in cur_rows if str(r.get("rowKind") or "Item") != "IgnoredSummary"))
                    cand_canon["sgstTotal"] = round2(sum(float(r.get("sgst") or 0.0) for r in cur_rows if str(r.get("rowKind") or "Item") != "IgnoredSummary"))
                    cand_canon["igstTotal"] = round2(sum(float(r.get("igst") or 0.0) for r in cur_rows if str(r.get("rowKind") or "Item") != "IgnoredSummary"))
                    cand_canon["cessTotal"] = round2(sum(float(r.get("cess") or 0.0) for r in cur_rows if str(r.get("rowKind") or "Item") != "IgnoredSummary"))
                    cand_canon["gstSlabs"] = build_gst_slabs(cur_rows)
                    new_no_ro = round2(
                        cand_canon["taxableTotal"]
                        + cand_canon["cgstTotal"]
                        + cand_canon["sgstTotal"]
                        + cand_canon["igstTotal"]
                        + cand_canon["cessTotal"]
                        - float(cand_canon.get("creditNoteTotal") or 0.0)
                        - post_tax_disc
                    )
                    words_tot = extract_amount_in_words(new_raw)
                    cur_tot = float(cand_canon.get("invoiceTotal") or 0.0)
                    if words_tot and words_tot > 0.0 and abs(words_tot - new_no_ro) <= 1.00:
                        if cur_tot <= 0.0 or abs(cur_tot - new_no_ro) > 1.50:
                            cand_canon["invoiceTotal"] = round2(words_tot)
                            amt_words_override = round2(words_tot)
                            printed_total_override = True
                    cur_tot = float(cand_canon.get("invoiceTotal") or 0.0)
                    if not explicit_roundoff_updated and cur_tot > 0.0 and abs(cur_tot - new_no_ro) <= 1.00:
                        if abs((new_no_ro + float(cand_canon.get("roundOff") or 0.0)) - cur_tot) > 0.01:
                            cand_canon["roundOff"] = round2(cur_tot - new_no_ro)
            net_note = " (already netted in Taxable Amt)" if pre_already_netted else ""
            corrections.append(f"discount_charges ({d_mode}) = {eff_disc:.2f}{net_note} updated from {len(chosen_entries)} cropped region(s)")

        qr_info = wo.get("qrInfo") or {}
        from gst_math import normalize_half_gst_rates
        normalize_half_gst_rates(cand_canon)
        enforce_post_extraction_ground_rules(
            cand_canon,
            raw_text=new_raw,
            known_client_gstin=client_gstin,
            direction_hint=direction,
            memory_db=memory_db,
        )
        normalize_half_gst_rates(cand_canon)
        if memory_db:
            cand_mem = apply_supplier_memory(cand_canon, memory_db, client_gstin=client_gstin)
            wo["supplierMemory"] = cand_mem
        cand_audit = audit_invoice_math(
            cand_canon,
            raw_text=new_raw,
            amount_in_words=amt_words_override,
            qr_einvoice=qr_info.get("einvoice"),
            printed_total_found=printed_total_override,
            known_client_gstin=client_gstin,
            direction_hint=direction,
        )
        cand_canon.pop("_audit", None)
        wo["rawOcrText"] = new_raw
        wo["canonical"] = cand_canon
        wo["audit"] = cand_audit
        wo["pendingLearnedLabels"] = pending_learned_labels
        wo["skippedConflictLabels"] = skipped_conflict_labels
        if reocr_warnings:
            wo["reocrWarnings"] = reocr_warnings
        else:
            wo.pop("reocrWarnings", None)
        if excluded_overlaps:
            wo["excludedPeerOverlaps"] = excluded_overlaps
        cur_eng = str(wo.get("engineUsed") or "")
        if parsed_ok_indices and "UserRegionReOCR" not in cur_eng:
            wo["engineUsed"] = f"{cur_eng}+UserRegionReOCR" if cur_eng else "UserRegionReOCR"

        try:
            from region_locator import AGENT_DISPLAY_NAMES, _summarize_agent, locate_agent_regions

            if regions_pool:
                # Cropped-only region preservation: NEVER re-run full-page locate_agent_regions when existing regions are present!
                located: List[Dict[str, Any]] = [json.loads(json.dumps(r)) for r in regions_pool]
                for lr in located:
                    cn = canonical_agent_name(str(lr.get("agentName") or ""))
                    if cn:
                        lr["agentName"] = cn
                used_ids: set[int] = set()
                for idx_it, item in enumerate(region_items):
                    an_raw = str(item.get("agentName") or "")
                    an_canon = canonical_agent_name(an_raw)
                    req_rid = str(item.get("regionId") or "").strip()
                    hit_obj: Optional[Dict[str, Any]] = None
                    if req_rid:
                        for kr in located:
                            if id(kr) not in used_ids and str(kr.get("regionId") or "").strip().lower() == req_rid.lower():
                                hit_obj = kr
                                break
                    if hit_obj is None and (not req_rid or req_rid.lower().endswith("#1")):
                        for kr in located:
                            kr_rid = str(kr.get("regionId") or "").strip().lower()
                            if (
                                id(kr) not in used_ids
                                and canonical_agent_name(str(kr.get("agentName") or "")) == an_canon
                                and (not req_rid or not kr_rid or kr_rid == req_rid.lower())
                            ):
                                hit_obj = kr
                                break

                    did_parse_ok = idx_it in parsed_ok_indices
                    fail_warn = failed_warning_by_idx.get(idx_it, "")
                    d_ent = discount_entry_by_req_idx.get(idx_it) or (discount_entry_by_rid.get(req_rid.lower()) if req_rid else None)

                    def _apply_item_to_box(box_d: Dict[str, Any], rid_val: str, disp_val: str) -> None:
                        box_d["regionId"] = rid_val
                        box_d["agentName"] = an_canon
                        if disp_val:
                            box_d["displayName"] = disp_val
                        box_d["pageIndex"] = max(0, int(item.get("pageIndex") or 0))
                        box_d["x1"] = float(item.get("x1") or box_d.get("x1") or 0.0)
                        box_d["y1"] = float(item.get("y1") or box_d.get("y1") or 0.0)
                        box_d["x2"] = float(item.get("x2") or box_d.get("x2") or 0.0)
                        box_d["y2"] = float(item.get("y2") or box_d.get("y2") or 0.0)
                        box_d["hasRegion"] = True
                        box_d["isUserDrawn"] = True
                        if int(box_d.get("detectedOrientationDeg") or 0) == 0:
                            box_d["detectedOrientationDeg"] = int(item.get("detectedOrientationDeg") or orient_by_page.get(box_d["pageIndex"], 0))
                        box_d["zoneMethod"] = "user_drawn"
                        box_d["userHint"] = str(item.get("userHint") or "")
                        props_d = box_d.get("properties") if isinstance(box_d.get("properties"), dict) else {}
                        props_d["zoneMethod"] = "user_drawn"
                        if an_canon == "discount_charges" and d_ent is not None:
                            props_d["boxDiscountAmount"] = f"{float(d_ent.get('disc') or 0.0):.2f}"
                            props_d["boxDiscountMode"] = str(d_ent.get("mode") or "PreTax")
                            if float(d_ent.get("cn", -1.0)) >= 0.0:
                                props_d["boxCreditNoteAmount"] = f"{float(d_ent['cn']):.2f}"
                            props_d["boxAlreadyNetted"] = "true" if d_ent.get("alreadyNetted") else "false"
                            if d_ent.get("labels"):
                                props_d["boxLabels"] = ", ".join(str(x) for x in d_ent["labels"])
                        box_d["properties"] = props_d
                        if did_parse_ok:
                            box_d["extractedBy"] = "User Region Re-OCR"
                            box_d["sourceEngine"] = "User Region Re-OCR"
                            sub_a = str(box_d.get("subAgent") or f"{an_canon} (Category Sub-Agent)")
                            ch_a = str(box_d.get("childAgent") or f"audit_{an_canon}")
                            box_d["provenanceChain"] = f"Engine: User Region Re-OCR -> Sub-Agent: {sub_a} -> Child Audit: {ch_a}"
                            box_d["isModified"] = False
                        else:
                            if fail_warn:
                                box_d["issueText"] = fail_warn
                            box_d["isModified"] = True

                    if hit_obj is not None:
                        used_ids.add(id(hit_obj))
                        eff_rid = req_rid or str(hit_obj.get("regionId") or "") or f"{an_canon}#1"
                        _apply_item_to_box(hit_obj, eff_rid, str(hit_obj.get("displayName") or AGENT_DISPLAY_NAMES.get(an_canon, an_canon)))
                    else:
                        same_count = sum(1 for kr in located if canonical_agent_name(str(kr.get("agentName") or "")) == an_canon)
                        base_tpl = next((dict(kr) for kr in located if canonical_agent_name(str(kr.get("agentName") or "")) == an_canon), None)
                        new_box = json.loads(json.dumps(base_tpl)) if base_tpl else {
                            "agentName": an_canon,
                            "subAgent": f"{an_canon} (Category Sub-Agent)",
                            "childAgent": f"audit_{an_canon} [Not Run]",
                            "passed": True,
                            "properties": {},
                        }
                        if isinstance(new_box.get("properties"), dict):
                            for k_clr in ("boxDiscountAmount", "boxDiscountMode", "boxDiscountModeUserSet", "boxCreditNoteAmount", "boxAlreadyNetted", "boxLabels"):
                                new_box["properties"].pop(k_clr, None)
                        eff_rid = req_rid or f"{an_canon}#{same_count + 1}"
                        base_disp = AGENT_DISPLAY_NAMES.get(an_canon, an_canon)
                        eff_disp = base_disp if same_count == 0 else f"{base_disp} #{same_count + 1}"
                        _apply_item_to_box(new_box, eff_rid, eff_disp)
                        last_same_idx = max((ki for ki, kr in enumerate(located) if canonical_agent_name(str(kr.get("agentName") or "")) == an_canon), default=len(located) - 1)
                        located.insert(last_same_idx + 1, new_box)
                        used_ids.add(id(new_box))

                for lr in located:
                    an_c = canonical_agent_name(str(lr.get("agentName") or ""))
                    if an_c == "discount_charges":
                        lr_rid = str(lr.get("regionId") or "").strip().lower()
                        sib = discount_entry_by_rid.get(lr_rid) if lr_rid else None
                        if sib is not None:
                            lp = lr.get("properties") if isinstance(lr.get("properties"), dict) else {}
                            lp["boxAlreadyNetted"] = "true" if sib.get("alreadyNetted") else "false"
                            lr["properties"] = lp
                    lr["summary"] = _summarize_agent(an_c, cand_canon, cand_audit, lr.get("properties") or {})
                wo["agentRegions"] = located
            else:
                from ai_self_learning import load_learned_region_labels

                trace = wo.get("agentPipelineTrace") if isinstance(wo.get("agentPipelineTrace"), dict) else {}
                existing_learned = load_learned_region_labels(memory_db, supplier_gstin=sup_gstin) if memory_db else []
                located = locate_agent_regions(
                    [str(p) for p in img_candidates],
                    cand_canon,
                    audit=cand_audit,
                    agent_notes=trace.get("agentNotes") if isinstance(trace, dict) else None,
                    qr_info=qr_info,
                    cache_dir=cache_dir,
                    audit_child_agents=trace.get("auditChildAgents") if isinstance(trace, dict) else None,
                    engine_used=str(wo.get("engineUsed") or ""),
                    pipeline_trace=trace,
                    supplier_memory=wo.get("supplierMemory"),
                    learned_region_labels=existing_learned,
                )
                by_name = {str(r.get("agentName") or ""): r for r in located}
                used_fallback: set[str] = set()
                for idx_it, item in enumerate(region_items):
                    an_raw = str(item.get("agentName") or "")
                    an = an_raw if an_raw in by_name else canonical_agent_name(an_raw)
                    if an and an in by_name and an not in used_fallback:
                        used_fallback.add(an)
                        target = by_name[an]
                        target["regionId"] = str(item.get("regionId") or f"{an}#1")
                        target["x1"] = float(item.get("x1") or target["x1"])
                        target["y1"] = float(item.get("y1") or target["y1"])
                        target["x2"] = float(item.get("x2") or target["x2"])
                        target["y2"] = float(item.get("y2") or target["y2"])
                        target["hasRegion"] = True
                        target["isUserDrawn"] = True
                        if int(target.get("detectedOrientationDeg") or 0) == 0:
                            target["detectedOrientationDeg"] = int(item.get("detectedOrientationDeg") or orient_by_page.get(int(item.get("pageIndex") or 0), 0))
                        target["userHint"] = str(item.get("userHint") or "")
                        if idx_it in parsed_ok_indices:
                            target["extractedBy"] = "User Region Re-OCR"
                            target["sourceEngine"] = "User Region Re-OCR"
                            sub_a = str(target.get("subAgent") or an)
                            ch_a = str(target.get("childAgent") or f"audit_{an}")
                            target["provenanceChain"] = f"Engine: User Region Re-OCR -> Sub-Agent: {sub_a} -> Child Audit: {ch_a}"
                            target["isModified"] = False
                        else:
                            fail_warn = failed_warning_by_idx.get(idx_it, "")
                            if fail_warn:
                                target["issueText"] = fail_warn
                            target["isModified"] = True
                wo["agentRegions"] = located
        except Exception:
            pass

        return {
            "ok": True,
            "improved": bool(corrections),
            "regionsUpdated": regions_updated,
            "corrections": corrections,
            "reocrWarnings": reocr_warnings,
            "canonical": cand_canon,
            "audit": cand_audit,
            "agentRegions": wo.get("agentRegions") or [],
            "pendingLearnedLabels": pending_learned_labels,
            "skippedConflictLabels": skipped_conflict_labels,
            "excludedPeerOverlaps": excluded_overlaps,
            "elapsedSec": round(time.perf_counter() - t0, 2),
        }
    finally:
        if own_session is not None:
            try:
                own_session.__exit__(None, None, None)
            except Exception:
                pass
