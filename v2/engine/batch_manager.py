#!/usr/bin/env python3
"""Continuous pipelined batch multi-agent orchestrator for InvoiceVisionChild v2.

Stages run continuously across the batch without stalling upstream stages:
  1. ManagerAgent            -> Receives job(s), hands to Stage 1, tracks stages/agents, receives from FinalHandoffAgent, cleanly exits at 0 remaining.
  2. Continuous Prep+QR      -> Renders PDFs/images, runs P2 orientation/crop/dewarp/LAB, multi-pass QR decode; checks SHA-256 OCR cache.
  3. Continuous Visual OCR   -> Single warm LightOnOCR-2-1B (-np 1 -c 16384, unlimited EOS + loop guard) runs ONCE per uncached photo; never blocks on downstream agents.
  4. Dynamic Category Pool   -> `discover_bill_categories()` spawns needed category sub-agents on a reusable ThreadPoolExecutor(6); sub-agents communicate via `PeerBus`.
  5. Continuous AuditorAgent -> Audits 7 invariants; sends direct `CorrectionDirective` over `PeerBus` for Pass 2 targeted repair; continuously moves to next invoice.
  6. Continuous FinalHandoff -> Saves per-agent + supplier memory on verified bills, stamps `AAH-INVOICEVISION-WORKER-V1`, atomically writes output JSON, notifies ManagerAgent.
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import requests
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from agent_bus import InvoiceStageTracker, PeerBus
from category_agents import (
    REGISTRY,
    InvoiceWorkContext,
    discover_bill_categories,
    initialize_base_parse,
    persist_learned_agent_memories,
)
from gst_math import audit_invoice_math, enforce_post_extraction_ground_rules, run_parallel_category_audits
from gst_parser import normalize_canonical_dict, parse_document_text_to_canonical
from hybrid_merger import (
    LlamaServerSession,
    RemoteLlamaSession,
    apply_qwen_escalation_to_worker_payload,
    apply_table_helper_to_worker_payload,
    apply_targeted_region_reocr_to_worker_payload,
    apply_text_ai_repair_to_worker_payload,
    apply_two_stage_cross_verify_to_worker_payload,
    classify_disagreement_regions,
    get_remote_gpu_config,
    get_remote_gpu_pool,
    img_to_data_url,
    is_partial_continuation_payload,
    mark_remote_gpu_unhealthy,
    resolve_table_helper_model_paths,
    run_primary_table_analyzer_on_pages,
    select_best_gpu_for_role,
    should_attempt_stage25_text_ai,
    should_attempt_table_helper,
)
import cv2
from preprocess import configure_isolated_paddlex, crop_footer_strip, crop_vertical_band, orient_image_upright, preprocess_pages_p2, render_input_to_images
from qr_decode import decode_qr_from_image
from region_locator import (
    apply_upright_rotation_to_doc_index_page,
    build_document_line_index,
    locate_agent_regions,
    prune_region_box_cache,
)
from supplier_memory import apply_supplier_memory, resolve_upi_remaining_tax_gap
from field_table_memory import (
    cross_check_tables_against_memory,
    otsl_to_html_table,
    run_three_round_verification,
)
from table_verifier import verify_and_repair_table_html
from logo_matcher import match_supplier_logo, suppress_colored_letterhead_overprint

_OCR_CACHE_VERSION = "v5"
_CACHE_MAX_AGE_DAYS = 30.0
_CACHE_MAX_TOTAL_BYTES = 500 * 1024 * 1024
_PRESTAGE_TTL_SEC = 600.0
_PRESTAGE_MAX_ENTRIES = 32


def prune_cache_directory(
    cache_subdir: Path,
    *,
    max_age_days: float = _CACHE_MAX_AGE_DAYS,
    max_total_bytes: int = _CACHE_MAX_TOTAL_BYTES,
) -> int:
    """Prune stale (>max_age_days) and oldest-used (>max_total_bytes) JSON cache files."""
    d = Path(cache_subdir)
    if not d.is_dir():
        return 0
    now = time.time()
    cutoff = now - max(0.0, float(max_age_days)) * 86400.0
    removed = 0
    entries: List[Tuple[float, int, Path]] = []
    total_bytes = 0
    try:
        for p in d.iterdir():
            if not p.is_file() or p.suffix.lower() != ".json":
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if max_age_days >= 0.0 and st.st_mtime < cutoff:
                try:
                    p.unlink(missing_ok=True)
                    removed += 1
                    continue
                except OSError:
                    pass
            total_bytes += int(st.st_size)
            entries.append((max(float(st.st_atime), float(st.st_mtime)), int(st.st_size), p))
    except OSError:
        return removed
    if max_total_bytes > 0 and total_bytes > max_total_bytes:
        entries.sort(key=lambda item: item[0])
        for _ts, sz, p in entries:
            if total_bytes <= max_total_bytes:
                break
            try:
                p.unlink(missing_ok=True)
                total_bytes -= sz
                removed += 1
            except OSError:
                continue
    return removed


def prune_invoicevision_caches(
    cache_dir: Path,
    *,
    max_age_days: float = _CACHE_MAX_AGE_DAYS,
    max_total_bytes: int = _CACHE_MAX_TOTAL_BYTES,
) -> int:
    """Prune both Cache/ocr_cache and Cache/region_boxes under a combined 30-day / 500 MB LRU cap."""
    root = Path(cache_dir)
    subdirs = [root / "ocr_cache", root / "region_boxes"]
    now = time.time()
    cutoff = now - max(0.0, float(max_age_days)) * 86400.0
    removed = 0
    entries: List[Tuple[float, int, Path]] = []
    total_bytes = 0
    for d in subdirs:
        if not d.is_dir():
            continue
        try:
            for p in d.iterdir():
                if not p.is_file() or p.suffix.lower() != ".json":
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                if max_age_days >= 0.0 and st.st_mtime < cutoff:
                    try:
                        p.unlink(missing_ok=True)
                        removed += 1
                        continue
                    except OSError:
                        pass
                total_bytes += int(st.st_size)
                entries.append((max(float(st.st_atime), float(st.st_mtime)), int(st.st_size), p))
        except OSError:
            continue
    if max_total_bytes > 0 and total_bytes > max_total_bytes:
        entries.sort(key=lambda item: item[0])
        for _ts, sz, p in entries:
            if total_bytes <= max_total_bytes:
                break
            try:
                p.unlink(missing_ok=True)
                total_bytes -= sz
                removed += 1
            except OSError:
                continue
    return removed

LIGHTON_PROMPT = "Extract all text and tables from this invoice accurately."
LIGHTON_RERUN_PROMPT = (
    "Carefully re-read this invoice from scratch. Extract every header field (seller, buyer, GSTIN, invoice number, invoice date), "
    "every line item row (description, HSN, qty, rate, pre-tax discount, taxable, GST rate, CGST, SGST, IGST, total), "
    "any post-tax / cash / bill discount, credit note, round off, grand total, and amount in words verbatim in HTML/Markdown."
)


def _should_fallback_to_local_cpu(exc: Exception, cache_dir: Optional[Path] = None) -> bool:
    """Only fall back to local CPU llama-server when the remote GPU worker is genuinely unreachable/down."""
    msg = str(exc or "").lower()
    is_net_err = isinstance(exc, (requests.RequestException, ConnectionError, TimeoutError, OSError)) or any(
        tok in msg for tok in ("connection", "timed out", "timeout", "unreachable", "refused", "reset by peer", "winerror 100")
    )
    if not is_net_err:
        return False
    return get_remote_gpu_config(cache_dir) is None


def _trigger_remote_gpu_warmup(rcfg: Optional[Dict[str, Any]], role: str = "ocr") -> None:
    """Fire-and-forget POST /warmup so a cold LAN GPU worker starts loading while local P2 prep runs."""
    if not isinstance(rcfg, dict):
        return
    url = str(rcfg.get("url") or "").strip().rstrip("/")
    if not url:
        return
    health = rcfg.get("health") if isinstance(rcfg.get("health"), dict) else {}
    loaded = [str(r or "").strip().lower() for r in (health.get("loadedRoles") or [])]
    if role.lower() in loaded or bool(health.get("swapping")):
        return
    api_key = str(rcfg.get("apiKey") or "").strip()
    hdrs = {"X-API-Key": api_key} if api_key else {}

    def _fire() -> None:
        try:
            requests.post(f"{url}/warmup", json={"role": role}, headers=hdrs, timeout=2.0)
        except Exception:
            pass

    threading.Thread(target=_fire, daemon=True, name=f"gpu-warmup-{role}").start()


@dataclass
class BatchJob:
    invoice_id: str
    input_paths: List[Path]
    output_path: Path
    work_dir: Path
    mode: str = "auto"
    client_gstin: str = ""
    client_name: str = ""
    client_additional_gstins: str = ""
    financial_year: str = ""
    direction: str = "Auto"
    memory_db: Optional[Path] = None
    cached_ocr_json: Optional[Path] = None
    bypass_ocr_cache: bool = False
    force_deep: bool = False
    text_model: Optional[Path] = None
    qwen_mmproj: Optional[Path] = None
    source_sha256: List[Dict[str, Any]] = field(default_factory=list)
    done_event: threading.Event = field(default_factory=threading.Event)
    result_payload: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class _PriorityPacketQueue:
    """Queue wrapper that preserves plain-dict put()/get() API while dequeuing Priority-0 PREP_READY packets first."""

    def __init__(self) -> None:
        self._pq: queue.PriorityQueue[Tuple[int, int, Optional[Dict[str, Any]]]] = queue.PriorityQueue()
        self._seq_lock = threading.Lock()
        self._seq = 0

    def put(self, item: Optional[Dict[str, Any]]) -> None:
        prio = 99 if item is None else int(item.get("_ocr_priority", 1))
        with self._seq_lock:
            self._seq += 1
            seq = self._seq
        self._pq.put((prio, seq, item))

    def get(self, block: bool = True, timeout: Optional[float] = None) -> Optional[Dict[str, Any]]:
        _prio, _seq, item = self._pq.get(block=block, timeout=timeout)
        return item

    def get_nowait(self) -> Optional[Dict[str, Any]]:
        _prio, _seq, item = self._pq.get_nowait()
        return item

    def empty(self) -> bool:
        return self._pq.empty()

    def qsize(self) -> int:
        return self._pq.qsize()


class ManagerAgent:
    """Keeps live stage/agent status across a batch, feeds Stage 1, receives from FinalHandoffAgent, and shuts down cleanly."""

    def __init__(
        self,
        llama_server: Path,
        lighton_model: Path,
        lighton_mmproj: Path,
        paddlex_cache: Path,
        cache_dir: Path,
        threads: int = 8,
        subagent_workers: int = 6,
        progress_cb: Optional[Callable[[str, str, Dict[str, Any]], None]] = None,
        daemon_log_dir: Optional[Path] = None,
        text_model: Optional[Path] = None,
        qwen_mmproj: Optional[Path] = None,
    ) -> None:
        self.llama_server = Path(llama_server)
        self.lighton_model = Path(lighton_model)
        self.lighton_mmproj = Path(lighton_mmproj)
        self.paddlex_cache = Path(paddlex_cache)
        self.cache_dir = Path(cache_dir)
        self.daemon_log_dir = Path(daemon_log_dir) if daemon_log_dir else None
        self.default_text_model = Path(text_model) if text_model else None
        self.qwen_mmproj = Path(qwen_mmproj) if qwen_mmproj else None
        self.ocr_cache_dir = self.cache_dir / "ocr_cache"
        self.ocr_cache_dir.mkdir(parents=True, exist_ok=True)
        self.threads = max(2, int(threads))
        # Local CPU stays single-slot (-np 1); remote LAN GPU auto-scales via /health ocrParallelSlots.
        self.llama_parallel = 1
        self._last_ocr_parallel_slots = 1

        self.bus = PeerBus()
        self.tracker = InvoiceStageTracker(progress_cb=progress_cb)
        self._prep_job_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="PrepJob")
        self._prep_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="PrepQRChild")
        self._prestage_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="CpuPreStage")
        self._ocr_job_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="OCRJob")
        self._table_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="TableAnalyzer")
        self._cache_ocr_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="CacheOCRJob")
        self._ocr_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="VisualOCRChild")
        self._dispatch_job_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="DispatchJob")
        self.pool = ThreadPoolExecutor(max_workers=max(2, subagent_workers), thread_name_prefix="SubAgent")
        self._audit_job_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="AuditJob")
        self._audit_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="AuditChild")
        self._handoff_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="FinalHandoff")
        self._ocr_slot_sem = threading.Semaphore(1)
        self._table_slot_sem = threading.Semaphore(1)
        self._remote_ocr_lock = threading.Lock()
        self._remote_ocr_cond = threading.Condition(self._remote_ocr_lock)
        self._remote_ocr_active = 0
        self._remote_ocr_active_by_url: Dict[str, int] = {}
        self._infer_lock = threading.Lock()
        self._infer_cond = threading.Condition(self._infer_lock)
        self._active_ocr_slots = 0
        self._active_table_slots = 0
        self._qwen_active = False
        self._qwen_waiters = 0

        self._q_prep: queue.Queue[Optional[Dict[str, Any]]] = queue.Queue()
        self._q_ocr: _PriorityPacketQueue = _PriorityPacketQueue()
        self._q_table: queue.Queue[Optional[Dict[str, Any]]] = queue.Queue()
        self._q_dispatch: queue.Queue[Optional[Dict[str, Any]]] = queue.Queue()
        self._q_audit: queue.Queue[Optional[Dict[str, Any]]] = queue.Queue()
        self._q_handoff: queue.Queue[Optional[Dict[str, Any]]] = queue.Queue()

        self._prestage_lock = threading.Lock()
        self._prestaged_bundles: Dict[str, Dict[str, Any]] = {}
        self._prestage_in_progress: set[str] = set()
        self._prestaged_total_count = 0
        self._cache_writes_since_prune = 0
        self._last_cache_prune_mono = time.monotonic()

        try:
            threading.Thread(
                target=prune_invoicevision_caches,
                args=(self.cache_dir,),
                daemon=True,
                name="CachePrunerStartup",
            ).start()
        except Exception:
            pass

        self._server_lock = threading.Lock()
        self._ocr_session: Optional[LlamaServerSession] = None
        self._local_ocr_last_used: float = 0.0
        self._cpu_overflow_lock = threading.Lock()
        self._text_session: Optional[LlamaServerSession] = None
        self._text_session_model: Optional[Path] = None
        self.llama_boot_count = 0
        self.text_boot_count = 0

        self._active_lock = threading.Lock()
        self._pending_count = 0
        self._all_done_cond = threading.Condition(self._active_lock)
        self._stopped = False

        self._threads = [
            threading.Thread(target=self._run_prep_stage, name="PrepQRStage", daemon=True),
            threading.Thread(target=self._run_visual_ocr_stage, name="VisualOCRStage", daemon=True),
            threading.Thread(target=self._run_table_stage, name="TableAnalyzerStage", daemon=True),
            threading.Thread(target=self._run_dispatch_stage, name="CategoryDispatchStage", daemon=True),
            threading.Thread(target=self._run_audit_stage, name="AuditorAgent", daemon=True),
            threading.Thread(target=self._run_handoff_stage, name="FinalHandoffAgent", daemon=True),
        ]
        for t in self._threads:
            t.start()

    def submit(self, job: BatchJob) -> BatchJob:
        with self._active_lock:
            if self._stopped:
                raise RuntimeError("ManagerAgent is stopped")
            self._pending_count += 1
        self.tracker.register(job.invoice_id, job.input_paths[0].name if job.input_paths else job.invoice_id, [str(p) for p in job.input_paths])
        self._q_prep.put({"job": job, "started": time.perf_counter()})
        return job

    def wait_all(self) -> None:
        with self._active_lock:
            while self._pending_count > 0:
                self._all_done_cond.wait(timeout=0.5)

    def _enqueue_ocr(self, pkt: Optional[Dict[str, Any]], *, priority: int = 1) -> None:
        if pkt is not None:
            pkt["_ocr_priority"] = int(priority)
        self._q_ocr.put(pkt)

    def shutdown(self) -> None:
        with self._active_lock:
            self._stopped = True
        for q in (self._q_prep, self._q_table, self._q_dispatch, self._q_audit, self._q_handoff):
            q.put(None)
        self._enqueue_ocr(None, priority=99)
        for t in self._threads:
            t.join(timeout=15)
        for p in (
            self._prep_job_pool,
            self._prep_pool,
            self._prestage_pool,
            self._ocr_job_pool,
            self._table_pool,
            self._cache_ocr_pool,
            self._ocr_pool,
            self._dispatch_job_pool,
            self.pool,
            self._audit_job_pool,
            self._audit_pool,
            self._handoff_pool,
        ):
            p.shutdown(wait=True)
        self._close_ocr_session()
        self._close_text_session()

    @staticmethod
    def _probe_local_memory_gb() -> Tuple[float, float]:
        """Return (total_ram_gb, available_ram_gb) on Windows without third-party packages."""
        if os.name != "nt":
            return (16.0, 8.0)
        try:
            import ctypes

            class _MemStatEx(ctypes.Structure):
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

            ms = _MemStatEx()
            ms.dwLength = ctypes.sizeof(ms)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)) and ms.ullTotalPhys > 0:
                return (
                    round(ms.ullTotalPhys / (1024.0 ** 3), 2),
                    round(ms.ullAvailPhys / (1024.0 ** 3), 2),
                )
        except Exception:
            pass
        return (0.0, 0.0)

    def _pick_gpu_for_role(
        self,
        role: str = "ocr",
        *,
        exclude_urls: Optional[set[str]] = None,
        force_refresh: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Role-aware Multi-GPU pool selection (backwards-compatible with 1-arg test mocks of get_remote_gpu_config)."""
        if exclude_urls:
            try:
                return select_best_gpu_for_role(
                    role=role,
                    cache_dir=self.cache_dir,
                    exclude_urls=exclude_urls,
                    force_refresh=force_refresh,
                )
            except TypeError:
                return select_best_gpu_for_role(role=role, cache_dir=self.cache_dir, exclude_urls=exclude_urls)
        try:
            return get_remote_gpu_config(self.cache_dir, role=role, force_refresh=force_refresh)
        except TypeError:
            try:
                return get_remote_gpu_config(self.cache_dir, role=role)
            except TypeError:
                return get_remote_gpu_config(self.cache_dir)

    def _can_smart_cpu_ocr_overflow(self, rcfg: Optional[Dict[str, Any]], *, small_crop: bool = False) -> bool:
        """v2.10.40: CPU AutoSwitch permanently removed — Remote GPU handles 100% of OCR whenever online."""
        return False

    def _ensure_local_ocr_session(self, log_dir: Path) -> LlamaServerSession:
        with self._server_lock:
            if self._ocr_session is None or not self._ocr_session.is_alive():
                eff_log_dir = self.daemon_log_dir or log_dir
                eff_log_dir.mkdir(parents=True, exist_ok=True)
                eff_ctx = 8192 if self.llama_parallel <= 1 else (16384 * self.llama_parallel)
                # Leave >=2 CPU cores free for Windows/AAH UI and Stage-1 pre-staging
                cpu_cnt = os.cpu_count() or 8
                eff_threads = max(2, min(self.threads, max(2, cpu_cnt - 2), 6))
                sess = LlamaServerSession(
                    str(self.llama_server),
                    str(self.lighton_model),
                    str(self.lighton_mmproj),
                    eff_log_dir,
                    threads=eff_threads,
                    ctx=eff_ctx,
                    repeat_penalty=1.0,
                    parallel=self.llama_parallel,
                    flash_attn="on",
                    no_warmup=True,
                )
                sess.__enter__()
                self._ocr_session = sess
                self.llama_boot_count += 1
            return self._ocr_session

    @staticmethod
    def _is_remote_session(srv: Any) -> bool:
        if isinstance(RemoteLlamaSession, type) and isinstance(srv, RemoteLlamaSession):
            return True
        return bool(getattr(srv, "_is_remote_gpu_session", False))

    def _close_text_session(self) -> None:
        with self._server_lock:
            if self._text_session is not None:
                try:
                    self._text_session.__exit__(None, None, None)
                finally:
                    self._text_session = None
                    self._text_session_model = None

    def _ensure_ocr_session(self, log_dir: Path, *, exclude_urls: Optional[set[str]] = None) -> Any:
        rcfg = self._pick_gpu_for_role("ocr", exclude_urls=exclude_urls)
        if rcfg:
            # v2.10.40: Always reclaim any local CPU Qwen or LightOnOCR session immediately when Remote GPU is healthy.
            if self._text_session is not None:
                try:
                    self._close_text_session()
                except Exception:
                    pass
            if self._ocr_session is not None:
                try:
                    self._close_ocr_session()
                except Exception:
                    pass
            sess = RemoteLlamaSession(str(rcfg["url"]), role="ocr", api_key=str(rcfg.get("apiKey") or ""))
            try:
                sess._is_remote_gpu_session = True  # type: ignore[attr-defined]
                sess._remote_ocr_slots = self._resolve_remote_ocr_slots(rcfg)  # type: ignore[attr-defined]
                sess._remote_gpu_cfg = rcfg  # type: ignore[attr-defined]
                sess._remote_gpu_url = str(rcfg["url"]).strip().rstrip("/")  # type: ignore[attr-defined]
            except Exception:
                pass
            return sess
        return self._ensure_local_ocr_session(log_dir)

    def _close_ocr_session(self) -> None:
        with self._server_lock:
            if self._ocr_session is not None:
                try:
                    self._ocr_session.__exit__(None, None, None)
                finally:
                    self._ocr_session = None
                    self._local_ocr_last_used = 0.0

    def _resolve_qwen_mmproj(self, resolved_model: Path, explicit_mmproj: Optional[Path] = None) -> Optional[Path]:
        if explicit_mmproj is not None and Path(explicit_mmproj).is_file():
            return Path(explicit_mmproj).resolve()
        if self.qwen_mmproj is not None and self.qwen_mmproj.is_file():
            return self.qwen_mmproj.resolve()
        if "vl" in resolved_model.name.lower():
            sib = resolved_model.parent / "mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf"
            if sib.is_file():
                return sib.resolve()
        return None

    def _ensure_local_text_session(
        self,
        text_model: Path,
        log_dir: Path,
        mmproj_path: Optional[Path] = None,
    ) -> LlamaServerSession:
        resolved_model = Path(text_model).resolve()
        eff_mm = self._resolve_qwen_mmproj(resolved_model, mmproj_path)
        with self._server_lock:
            alive = (
                self._text_session is not None
                and self._text_session.is_alive()
                and self._text_session_model == resolved_model
            )
            if not alive:
                if self._text_session is not None:
                    try:
                        self._text_session.__exit__(None, None, None)
                    except Exception:
                        pass
                    self._text_session = None
                eff_log_dir = self.daemon_log_dir or log_dir
                eff_log_dir.mkdir(parents=True, exist_ok=True)
                sess = LlamaServerSession(
                    str(self.llama_server),
                    str(resolved_model),
                    str(eff_mm) if eff_mm is not None else None,
                    eff_log_dir,
                    threads=self.threads,
                    ctx=8192,
                    parallel=1,
                    flash_attn="on",
                    no_warmup=True,
                    cache_reuse=256,
                    kv_quant="q8_0",
                )
                sess.__enter__()
                self._text_session = sess
                self._text_session_model = resolved_model
                self.text_boot_count += 1
            return self._text_session  # type: ignore[return-value]

    def _ensure_text_session(
        self,
        text_model: Path,
        log_dir: Path,
        mmproj_path: Optional[Path] = None,
        exclude_urls: Optional[set[str]] = None,
    ) -> Any:
        rcfg = self._pick_gpu_for_role("qwen", exclude_urls=exclude_urls)
        if rcfg:
            sess = RemoteLlamaSession(str(rcfg["url"]), role="qwen", api_key=str(rcfg.get("apiKey") or ""))
            try:
                sess._is_remote_gpu_session = True  # type: ignore[attr-defined]
                sess._remote_gpu_url = str(rcfg["url"]).strip().rstrip("/")  # type: ignore[attr-defined]
            except Exception:
                pass
            return sess
        return self._ensure_local_text_session(text_model, log_dir, mmproj_path=mmproj_path)

    def _run_text_or_remote(
        self,
        text_model: Path,
        log_dir: Path,
        fn: Callable[[Any], Any],
        *,
        mmproj_path: Optional[Path] = None,
    ) -> Any:
        """Execute fn on highest-ranked GPU in pool (with multi-GPU failover) or under exclusive local CPU Qwen gate."""
        tried_urls: set[str] = set()
        for _ in range(4):
            srv = self._ensure_text_session(
                text_model,
                log_dir,
                mmproj_path=mmproj_path,
                exclude_urls=tried_urls if tried_urls else None,
            )
            if not self._is_remote_session(srv):
                handoff_remote = False
                with self.exclusive_qwen_gate():
                    # v2.10.41: Re-check Remote GPU after acquiring the local gate in case a GPU came online while waiting.
                    if self._pick_gpu_for_role("qwen", exclude_urls=tried_urls if tried_urls else None, force_refresh=True) is not None:
                        try:
                            self._close_text_session()
                        except Exception:
                            pass
                        try:
                            self._close_ocr_session()
                        except Exception:
                            pass
                        handoff_remote = True
                    else:
                        srv_local = self._ensure_local_text_session(text_model, log_dir, mmproj_path=mmproj_path)
                        return fn(srv_local)
                if handoff_remote:
                    continue
            u_cur = str(getattr(srv, "_remote_gpu_url", "") or getattr(srv, "base_url", "")).strip().rstrip("/")
            try:
                return fn(srv)
            except Exception as ex:
                msg = str(ex or "").lower()
                is_net_err = isinstance(ex, (requests.RequestException, ConnectionError, TimeoutError, OSError)) or any(
                    tok in msg for tok in ("connection", "timed out", "timeout", "unreachable", "refused", "reset by peer", "winerror 100")
                )
                if not is_net_err:
                    raise
                if u_cur:
                    tried_urls.add(u_cur)
                    mark_remote_gpu_unhealthy(u_cur, cooldown_sec=3.0)
                alt = self._pick_gpu_for_role("qwen", exclude_urls=tried_urls)
                if alt is not None:
                    continue
                if not _should_fallback_to_local_cpu(ex, self.cache_dir):
                    raise
                break
        with self.exclusive_qwen_gate():
            srv_local = self._ensure_local_text_session(text_model, log_dir, mmproj_path=mmproj_path)
            return fn(srv_local)

    def _run_table_helper_or_remote(
        self,
        log_dir: Path,
        fn: Callable[[Any], Any],
    ) -> Any:
        """Execute GLM-OCR table analyzer via best co-resident GPU in pool or local exclusive gate."""
        rcfg = self._pick_gpu_for_role("table_helper")
        if rcfg:
            health = rcfg.get("health") or {}
            if not bool(health.get("tableHelperReady")):
                return {"improved": False, "skipped": True, "reason": "remote_table_helper_not_ready"}
            srv = RemoteLlamaSession(str(rcfg["url"]), role="table_helper", api_key=str(rcfg.get("apiKey") or ""))
            return fn(srv)
        th_m, th_mm = resolve_table_helper_model_paths(self.llama_server)
        if th_m is None or th_mm is None:
            return {"improved": False, "skipped": True, "reason": "local_table_helper_missing"}
        with self.exclusive_qwen_gate():
            with LlamaServerSession(
                str(self.llama_server),
                str(th_m),
                str(th_mm),
                log_dir,
                threads=self.threads,
                ctx=12288,
                parallel=1,
                repeat_penalty=1.05,
                flash_attn="on",
                kv_quant="q8_0",
                no_warmup=True,
            ) as srv_local:
                return fn(srv_local)

    def _release_bill_sem(self, pkt: Dict[str, Any]) -> None:
        pkt.pop("holds_bill_sem", None)

    def _ocr_cache_path(self, img_sha: str) -> Path:
        return self.ocr_cache_dir / f"{img_sha}.json"

    @staticmethod
    def _is_hallucinated_band_output(txt: str) -> bool:
        """Reject boilerplate / fake USD example hallucinations emitted when LightOnOCR reads a mostly-blank crop."""
        low = str(txt or "").lower()
        if not low.strip():
            return True
        if any(
            k in low
            for k in (
                "simplified representation",
                "actual invoice may contain",
                "not captured in this example",
                "not captured here",
                "based on the visible text and structure",
            )
        ):
            return True
        if "$1,000.00" in low or "$2,000.00" in low:
            return True
        return False

    @staticmethod
    def _splice_truncated_page_band(base_page_text: str, band_text: str) -> str:
        """Merge a bottom-half continuation crop directly into a truncated HTML table without duplicating rows."""
        base = str(base_page_text or "")
        band = str(band_text or "").strip()
        if not band or ManagerAgent._is_hallucinated_band_output(band):
            return base
        # Strip any dangling incomplete tag at tail of band
        clean_band = re.sub(r"<(?:/?t[rdh]|/?tbody|/?thead|/?table)[^>]*$", "", band, flags=re.IGNORECASE).strip()
        if clean_band.lower().count("<table") > clean_band.lower().count("</table>"):
            clean_band += "</table>"

        has_unclosed = base.lower().count("<table") > base.lower().count("</table>")
        if not has_unclosed:
            return base + "\n\n" + clean_band

        # Drop partial incomplete final <tr>... fragment after the last complete </tr>
        last_tr_end = base.lower().rfind("</tr>")
        if last_tr_end != -1:
            base_clean = base[: last_tr_end + 5]
        else:
            base_clean = base

        def _row_cells(tr_html: str) -> List[str]:
            return [
                re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", c)).strip()
                for c in re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]\s*>", tr_html, re.IGNORECASE | re.DOTALL)
            ]

        def _extract_sl(cells: List[str]) -> Optional[int]:
            for c in cells[:2]:
                if re.fullmatch(r"\d{1,3}", c):
                    v = int(c)
                    if 1 <= v <= 200:
                        return v
            return None

        base_trs = re.findall(r"<tr\b[^>]*>.*?</tr\s*>", base_clean, re.IGNORECASE | re.DOTALL)
        last_sl = 0
        seen_sigs: set[str] = set()
        for tr in base_trs:
            cells = _row_cells(tr)
            sl = _extract_sl(cells)
            if sl is not None and sl > last_sl:
                last_sl = sl
            if len(cells) >= 4:
                nums = [c for c in cells[-5:] if re.search(r"\d+\.\d{2}", c)]
                if nums:
                    seen_sigs.add("|".join(nums[-3:]))

        # Find the first table in clean_band that carries continuation item rows (and keep any trailing text/tables)
        tbl_m = re.search(r"<table\b[^>]*>.*?</table\s*>", clean_band, re.IGNORECASE | re.DOTALL)
        if not tbl_m:
            return base_clean + "\n</tbody></table>\n\n" + clean_band

        band_tbl = tbl_m.group(0)
        band_after = clean_band[tbl_m.end():].strip()
        band_trs = re.findall(r"<tr\b[^>]*>.*?</tr\s*>", band_tbl, re.IGNORECASE | re.DOTALL)
        new_trs: List[str] = []
        for tr in band_trs:
            cells = _row_cells(tr)
            joined_low = " ".join(cells).lower()
            # Skip repeated header rows
            if "<th" in tr.lower() or ("hsn" in joined_low and ("product" in joined_low or "description" in joined_low or "taxable" in joined_low)):
                continue
            sl = _extract_sl(cells)
            is_summary_row = any(k in joined_low for k in ("total", "adjustment", "sub total", "subtotal", "round off", "net payable"))
            if not is_summary_row:
                nums = [c for c in cells[-5:] if re.search(r"\d+\.\d{2}", c)]
                sig = "|".join(nums[-3:]) if nums else ""
                if sl is not None and last_sl > 0:
                    if sl <= last_sl:
                        continue
                    # Strictly higher serial number is always a new row even when price/tax matches previous item
                elif sig and sig in seen_sigs:
                    continue
                if sl is not None and sl > last_sl:
                    last_sl = sl
                if sig:
                    seen_sigs.add(sig)
            new_trs.append(tr)

        stitched = base_clean
        if new_trs:
            stitched = stitched + "\n" + "\n".join(new_trs)
        stitched = stitched + "\n</tbody></table>"
        if band_after:
            stitched = stitched + "\n\n" + band_after
        return stitched

    @staticmethod
    def _has_unclosed_html_table(text: str) -> bool:
        s = str(text or "")
        if not s:
            return False
        open_t = len(re.findall(r"<table\b", s, flags=re.IGNORECASE))
        close_t = len(re.findall(r"</table\s*>", s, flags=re.IGNORECASE))
        return open_t > close_t

    @staticmethod
    def _close_dangling_html_tables(text: str) -> str:
        s = str(text or "")
        open_t = len(re.findall(r"<table\b", s, flags=re.IGNORECASE))
        close_t = len(re.findall(r"</table\s*>", s, flags=re.IGNORECASE))
        if open_t > close_t:
            s = s.rstrip() + ("\n</tbody></table>" * (open_t - close_t))
        return s

    def _read_ocr_cache(self, img_sha: str) -> Optional[Dict[str, Any]]:
        cp = self._ocr_cache_path(img_sha)
        if cp.is_file():
            try:
                data = json.loads(cp.read_text(encoding="utf-8"))
                txt = data.get("text")
                if str(data.get("cacheVersion") or "") != _OCR_CACHE_VERSION:
                    return None
                if data.get("finish_reason") == "band_recovered":
                    if not data.get("verifiedBalanced"):
                        return None
                    if isinstance(txt, str) and self._has_unclosed_html_table(txt):
                        return None
                if data.get("model") == self.lighton_model.name and isinstance(txt, str) and not data.get("truncated"):
                    return data
            except Exception:
                pass
        return None

    def _write_ocr_cache(
        self,
        img_sha: str,
        text: str,
        finish_reason: str,
        truncated: bool,
        verified_balanced: bool = False,
        ori_label: Optional[str] = None,
    ) -> None:
        if finish_reason == "band_recovered" and self._has_unclosed_html_table(text):
            return
        cp = self._ocr_cache_path(img_sha)
        cp.parent.mkdir(parents=True, exist_ok=True)
        tmp = cp.with_suffix(".tmp")
        rec: Dict[str, Any] = {
            "cacheVersion": _OCR_CACHE_VERSION,
            "sha256": img_sha,
            "model": self.lighton_model.name,
            "text": text,
            "finish_reason": finish_reason,
            "truncated": truncated,
            "verifiedBalanced": bool(verified_balanced),
            "ts": round(time.time(), 3),
        }
        ori_s = str(ori_label or "").strip()
        if ori_s in ("0", "90", "180", "270"):
            rec["oriLabel"] = ori_s
        tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, cp)
        self._cache_writes_since_prune += 1
        now_m = time.monotonic()
        if self._cache_writes_since_prune >= 50 or (now_m - self._last_cache_prune_mono) >= 3600.0:
            self._cache_writes_since_prune = 0
            self._last_cache_prune_mono = now_m
            try:
                prune_invoicevision_caches(self.cache_dir)
            except Exception:
                pass

    def _backfill_ocr_cache_ori_label(self, img_sha: str, ori_label: str) -> None:
        ori_s = str(ori_label or "").strip()
        if ori_s not in ("0", "90", "180", "270"):
            return
        cp = self._ocr_cache_path(img_sha)
        if not cp.is_file():
            return
        try:
            data = json.loads(cp.read_text(encoding="utf-8"))
            if str(data.get("oriLabel") or "").strip() == ori_s:
                return
            data["oriLabel"] = ori_s
            cp.parent.mkdir(parents=True, exist_ok=True)
            tmp = cp.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, cp)
        except Exception:
            pass

    def pending_count(self) -> int:
        with self._active_lock:
            return int(self._pending_count)

    def _mark_job_failed(self, pkt: Dict[str, Any], err: str) -> None:
        self._release_bill_sem(pkt)
        job: BatchJob = pkt["job"]
        job.error = err
        self.tracker.transition(job.invoice_id, "FAILED", {"error": err})
        job.done_event.set()
        with self._active_lock:
            self._pending_count = max(0, self._pending_count - 1)
            self._all_done_cond.notify_all()

    @staticmethod
    def _resolve_remote_ocr_slots(rcfg: Optional[Dict[str, Any]]) -> int:
        if not rcfg:
            return 1
        health = rcfg.get("health") or {}
        try:
            slots = int(health.get("ocrParallelSlots") or 1)
        except Exception:
            slots = 1
        return max(1, min(8, slots))

    @contextmanager
    def _remote_ocr_inference_slot(self, max_slots: int = 1, node_url: str = ""):
        eff = max(1, min(16, int(max_slots or 1)))
        key = str(node_url or "_default").strip().rstrip("/").lower()
        with self._remote_ocr_cond:
            while self._remote_ocr_active_by_url.get(key, 0) >= eff:
                self._remote_ocr_cond.wait(timeout=0.5)
            self._remote_ocr_active_by_url[key] = self._remote_ocr_active_by_url.get(key, 0) + 1
            self._remote_ocr_active += 1
        try:
            yield
        finally:
            with self._remote_ocr_cond:
                cur_n = max(0, self._remote_ocr_active_by_url.get(key, 1) - 1)
                if cur_n == 0:
                    self._remote_ocr_active_by_url.pop(key, None)
                else:
                    self._remote_ocr_active_by_url[key] = cur_n
                self._remote_ocr_active = max(0, self._remote_ocr_active - 1)
                self._remote_ocr_cond.notify_all()

    @contextmanager
    def _lighton_inference_slot(self):
        with self._ocr_slot_sem:
            with self._infer_cond:
                while self._qwen_active or self._qwen_waiters > 0:
                    self._infer_cond.wait(timeout=0.5)
                self._active_ocr_slots += 1
            try:
                yield
            finally:
                with self._infer_cond:
                    self._active_ocr_slots = max(0, self._active_ocr_slots - 1)
                    self._infer_cond.notify_all()

    @contextmanager
    def _table_helper_inference_slot(self):
        with self._table_slot_sem:
            with self._infer_cond:
                while self._qwen_active or self._qwen_waiters > 0:
                    self._infer_cond.wait(timeout=0.5)
                self._active_table_slots += 1
            try:
                yield
            finally:
                with self._infer_cond:
                    self._active_table_slots = max(0, self._active_table_slots - 1)
                    self._infer_cond.notify_all()

    @contextmanager
    def exclusive_qwen_gate(self):
        with self._infer_cond:
            self._qwen_waiters += 1
            try:
                while self._qwen_active or self._active_ocr_slots > 0 or self._active_table_slots > 0:
                    self._infer_cond.wait(timeout=0.5)
                self._qwen_active = True
            finally:
                self._qwen_waiters = max(0, self._qwen_waiters - 1)
        try:
            yield
        finally:
            with self._infer_cond:
                self._qwen_active = False
                self._infer_cond.notify_all()

    # ---------------- Stage 0/1: Unlimited Continuous CPU Pre-Staging + Prep + QR ----------------
    @staticmethod
    def _compute_prestage_key(
        input_paths: Sequence[Path],
        bypass_ocr_cache: bool = False,
        force_deep: bool = False,
    ) -> str:
        parts: List[str] = [f"b={int(bool(bypass_ocr_cache))}", f"d={int(bool(force_deep))}"]
        for p in input_paths:
            rp = Path(p).resolve()
            try:
                st = rp.stat()
                parts.append(f"{str(rp).lower()}|{st.st_size}|{st.st_mtime_ns}")
            except Exception:
                parts.append(str(rp).lower())
        return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:32]

    def _prune_prestaged_bundles_locked(self, now_ts: Optional[float] = None) -> int:
        """Evict expired (>10 min TTL) and oldest entries above max 32 cap from _prestaged_bundles."""
        now = time.time() if now_ts is None else float(now_ts)
        removed = 0
        expired_keys = [
            k for k, b in self._prestaged_bundles.items()
            if (now - float(b.get("prepared_utc") or 0.0)) > _PRESTAGE_TTL_SEC
        ]
        for k in expired_keys:
            self._prestaged_bundles.pop(k, None)
            removed += 1
        while len(self._prestaged_bundles) > _PRESTAGE_MAX_ENTRIES:
            oldest_k = min(
                self._prestaged_bundles.keys(),
                key=lambda k: float(self._prestaged_bundles[k].get("prepared_utc") or 0.0),
            )
            self._prestaged_bundles.pop(oldest_k, None)
            removed += 1
        return removed

    def prestaged_ready_count(self) -> int:
        with self._prestage_lock:
            self._prune_prestaged_bundles_locked()
            return len(self._prestaged_bundles)

    def _claim_prestaged_bundle(self, job: BatchJob) -> Optional[Dict[str, Any]]:
        """Claim a CPU pre-staged Stage-1 bundle (in-memory or on-disk prep_ready.json) for instant 0ms Stage-1 skip."""
        key = self._compute_prestage_key(
            job.input_paths,
            bypass_ocr_cache=job.bypass_ocr_cache,
            force_deep=job.force_deep,
        )
        bundle: Optional[Dict[str, Any]] = None
        with self._prestage_lock:
            self._prune_prestaged_bundles_locked()
            bundle = self._prestaged_bundles.pop(key, None)
        if bundle is None:
            disk_manifest = Path(job.work_dir) / "prep_ready.json"
            if disk_manifest.is_file():
                try:
                    loaded = json.loads(disk_manifest.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and str(loaded.get("prepKey") or "") == key:
                        bundle = {
                            "prep_key": key,
                            "src_meta": loaded.get("src_meta") or [],
                            "raw_pages": [Path(p) for p in (loaded.get("raw_pages") or [])],
                            "prep_records": loaded.get("prep_records") or [],
                            "p2_paths": [Path(p) for p in (loaded.get("p2_paths") or [])],
                            "page_shas": list(loaded.get("page_shas") or []),
                            "all_cached_ready": bool(loaded.get("all_cached_ready")),
                            "qr_info": loaded.get("qr_info") or {},
                            "document_index": loaded.get("document_index"),
                        }
                except Exception:
                    bundle = None
        if not isinstance(bundle, dict):
            return None
        p2_list = [Path(p) for p in (bundle.get("p2_paths") or [])]
        raw_list = [Path(p) for p in (bundle.get("raw_pages") or [])]
        if not p2_list or not raw_list or not all(p.is_file() for p in p2_list) or not all(p.is_file() for p in raw_list):
            return None
        bundle["p2_paths"] = p2_list
        bundle["raw_pages"] = raw_list
        return bundle

    def prestage_invoice(
        self,
        invoice_id: str,
        input_paths: Sequence[Path],
        work_dir: Path,
        *,
        bypass_ocr_cache: bool = False,
        force_deep: bool = False,
        cached_ocr_json: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """Run CPU-only Stage 1 steps (Render + SHA/Cache + QR + P2 Dewarp + RapidOCR Line Index) ahead of GPU.

        Unlimited queue lookahead (no artificial invoice cap) — pauses only when free system RAM < 2.0 GB.
        """
        t0 = time.perf_counter()
        resolved_inputs = [Path(p).resolve() for p in input_paths if Path(p).is_file()]
        if not resolved_inputs:
            return {"ok": False, "prepared": False, "reason": "missing_inputs"}

        total_gb, avail_gb = self._probe_local_memory_gb()
        if total_gb > 0.0 and avail_gb < 2.0:
            return {"ok": False, "prepared": False, "reason": "low_ram", "availRamGb": avail_gb}

        key = self._compute_prestage_key(
            resolved_inputs,
            bypass_ocr_cache=bypass_ocr_cache,
            force_deep=force_deep,
        )
        with self._prestage_lock:
            self._prune_prestaged_bundles_locked()
            existing = self._prestaged_bundles.get(key)
            if existing is not None:
                return {
                    "ok": True,
                    "prepared": True,
                    "alreadyPrepared": True,
                    "prepKey": key,
                    "allCachedReady": bool(existing.get("all_cached_ready")),
                    "pageCount": len(existing.get("p2_paths") or []),
                    "readyCount": len(self._prestaged_bundles),
                    "elapsedSec": 0.0,
                }
            if key in self._prestage_in_progress:
                return {
                    "ok": True,
                    "prepared": False,
                    "inProgress": True,
                    "prepKey": key,
                    "readyCount": len(self._prestaged_bundles),
                }
            self._prestage_in_progress.add(key)

        try:
            configure_isolated_paddlex(self.paddlex_cache)
            wd = Path(work_dir).resolve()
            pages_dir = wd / "pages"
            wd.mkdir(parents=True, exist_ok=True)
            raw_pages = render_input_to_images(resolved_inputs, pages_dir, pdf_dpi=200)
            if not raw_pages:
                return {"ok": False, "prepared": False, "reason": "no_rendered_pages"}

            src_meta = [
                {"path": str(p), "sha256": sha256_file(p), "fileBytes": p.stat().st_size}
                for p in resolved_inputs
            ]
            page_shas = [sha256_file(p) for p in raw_pages]
            cached_entries = (
                [None for _ in page_shas]
                if (bypass_ocr_cache or force_deep)
                else [self._read_ocr_cache(ps) for ps in page_shas]
            )
            all_cached = bool(cached_entries) and all(ce is not None for ce in cached_entries)
            has_cached_override = bool(cached_ocr_json and Path(cached_ocr_json).is_file())
            all_cached_ready = bool(all_cached or has_cached_override)

            qr_info = decode_qr_from_image(str(raw_pages[0]), extra_paths=[str(p) for p in raw_pages[1:]])

            rot_map_fast = {
                "90": cv2.ROTATE_90_COUNTERCLOCKWISE,
                "180": cv2.ROTATE_180,
                "270": cv2.ROTATE_90_CLOCKWISE,
            }
            known_upright_pages: List[bool] = []
            if all_cached_ready:
                prep_records: List[Dict[str, Any]] = []
                p2_paths: List[Path] = []
                for pi, raw_p in enumerate(raw_pages):
                    ce = cached_entries[pi] if pi < len(cached_entries) else None
                    c_ori = str((ce or {}).get("oriLabel") or "").strip()
                    if c_ori in rot_map_fast:
                        up_dir = wd / "preprocessed"
                        up_dir.mkdir(parents=True, exist_ok=True)
                        up_p = up_dir / f"{raw_p.stem}_upright_{c_ori}.png"
                        im0 = cv2.imread(str(raw_p))
                        if im0 is not None and im0.size > 0:
                            cv2.imwrite(str(up_p), cv2.rotate(im0, rot_map_fast[c_ori]))
                            prep_records.append({"raw_page": str(raw_p), "p2_path": str(up_p), "ori_label": c_ori, "skipped_cached": True})
                            p2_paths.append(up_p)
                            known_upright_pages.append(True)
                            continue
                    if c_ori == "0":
                        prep_records.append({"raw_page": str(raw_p), "p2_path": str(raw_p), "ori_label": "0", "skipped_cached": True})
                        p2_paths.append(raw_p)
                        known_upright_pages.append(True)
                    else:
                        prep_records.append({"raw_page": str(raw_p), "p2_path": str(raw_p), "ori_label": "0", "skipped_cached": True, "ori_unknown": True})
                        p2_paths.append(raw_p)
                        known_upright_pages.append(False)
            else:
                prep_records = preprocess_pages_p2(raw_pages, wd, paddlex_cache_dir=self.paddlex_cache, max_side=1536)
                p2_paths = [Path(str(r["p2_path"])) for r in prep_records]
                known_upright_pages = [True for _ in p2_paths]

            doc_idx: Optional[Dict[str, Any]] = None
            try:
                idx_kw = {"bypass_cache": True} if force_deep else {}
                try:
                    doc_idx = build_document_line_index(
                        p2_paths,
                        canonical={},
                        cache_dir=self.cache_dir,
                        known_upright_pages=known_upright_pages,
                        **idx_kw,
                    )
                except TypeError:
                    doc_idx = build_document_line_index(
                        p2_paths,
                        canonical={},
                        cache_dir=self.cache_dir,
                        **idx_kw,
                    )
                if doc_idx and all_cached_ready:
                    det_to_ori = {"0": "0", "90_cw": "90", "180": "180", "90_ccw": "270"}
                    pages_list = doc_idx.get("pages") or []
                    for pi, prec in enumerate(prep_records):
                        if not prec.get("ori_unknown"):
                            continue
                        prec.pop("ori_unknown", None)
                        det_o = str(pages_list[pi].get("orient") or "0") if pi < len(pages_list) else "0"
                        ori_lbl = det_to_ori.get(det_o, "0")
                        if ori_lbl in rot_map_fast and pi < len(raw_pages):
                            im0 = cv2.imread(str(raw_pages[pi]))
                            if im0 is not None and im0.size > 0:
                                im_rot = cv2.rotate(im0, rot_map_fast[ori_lbl])
                                up_dir = wd / "preprocessed"
                                up_dir.mkdir(parents=True, exist_ok=True)
                                up_p = up_dir / f"{raw_pages[pi].stem}_upright_{ori_lbl}.png"
                                cv2.imwrite(str(up_p), im_rot)
                                p2_paths[pi] = up_p
                                prec["p2_path"] = str(up_p)
                                prec["ori_label"] = ori_lbl
                                nh, nw = im_rot.shape[:2]
                                apply_upright_rotation_to_doc_index_page(
                                    doc_idx, pi, up_p, nw, nh, cache_dir=self.cache_dir
                                )
                        if pi < len(page_shas):
                            self._backfill_ocr_cache_ori_label(page_shas[pi], ori_lbl)
            except Exception:
                doc_idx = None

            elapsed = round(time.perf_counter() - t0, 2)
            bundle = {
                "prep_key": key,
                "invoice_id": invoice_id,
                "src_meta": src_meta,
                "raw_pages": raw_pages,
                "prep_records": prep_records,
                "p2_paths": p2_paths,
                "page_shas": page_shas,
                "all_cached_ready": all_cached_ready,
                "qr_info": qr_info,
                "document_index": doc_idx,
                "prepared_utc": round(time.time(), 3),
                "elapsed_sec": elapsed,
            }
            with self._prestage_lock:
                self._prestaged_bundles[key] = bundle
                self._prune_prestaged_bundles_locked()
                self._prestaged_total_count += 1
                ready_now = len(self._prestaged_bundles)

            try:
                manifest = {
                    "prepKey": key,
                    "invoiceId": invoice_id,
                    "src_meta": src_meta,
                    "raw_pages": [str(p) for p in raw_pages],
                    "prep_records": prep_records,
                    "p2_paths": [str(p) for p in p2_paths],
                    "page_shas": page_shas,
                    "all_cached_ready": all_cached_ready,
                    "qr_info": qr_info,
                    "elapsedSec": elapsed,
                }
                m_path = wd / "prep_ready.json"
                m_path.parent.mkdir(parents=True, exist_ok=True)
                m_tmp = m_path.with_suffix(".json.tmp")
                m_tmp.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
                os.replace(m_tmp, m_path)
            except Exception:
                pass

            return {
                "ok": True,
                "prepared": True,
                "alreadyPrepared": False,
                "prepKey": key,
                "allCachedReady": all_cached_ready,
                "pageCount": len(p2_paths),
                "readyCount": ready_now,
                "elapsedSec": elapsed,
            }
        except Exception as ex:
            return {"ok": False, "prepared": False, "error": str(ex)}
        finally:
            with self._prestage_lock:
                self._prestage_in_progress.discard(key)

    # ---------------- Stage 1: Prep + QR (Parallel Child Agents) ----------------
    def _prep_one_job(self, pkt: Dict[str, Any]) -> None:
        job: BatchJob = pkt["job"]
        try:
            self.tracker.transition(job.invoice_id, "PREP_QR")
            work_dir = Path(job.work_dir)
            pages_dir = work_dir / "pages"
            work_dir.mkdir(parents=True, exist_ok=True)

            # v2.10.36: Instant 0ms Stage-1 handoff when CPU Pre-Staging already prepared this invoice!
            prestaged = self._claim_prestaged_bundle(job)
            if prestaged is not None:
                job.source_sha256 = list(prestaged.get("src_meta") or [])
                all_cached_ready = bool(prestaged.get("all_cached_ready"))
                if not all_cached_ready:
                    rcfg_prep_pre = self._pick_gpu_for_role("ocr")
                    if rcfg_prep_pre is not None:
                        _trigger_remote_gpu_warmup(rcfg_prep_pre, role="ocr")
                pkt.update(
                    {
                        "raw_pages": prestaged["raw_pages"],
                        "prep_records": prestaged["prep_records"],
                        "p2_paths": prestaged["p2_paths"],
                        "page_shas": prestaged["page_shas"],
                        "all_cached_ready": all_cached_ready,
                        "qr_info": prestaged.get("qr_info") or {},
                        "document_index": prestaged.get("document_index"),
                        "prestaged_priority": True,
                    }
                )
                self.tracker.record_child_agent(
                    job.invoice_id,
                    "PREP_QR",
                    "prestage_reuse_child",
                    0.5,
                    detail={
                        "pages": len(prestaged["p2_paths"]),
                        "cacheReady": all_cached_ready,
                        "priority": 0,
                    },
                )
                self._enqueue_ocr(pkt, priority=0)
                return

            t_render = time.perf_counter()
            raw_pages = render_input_to_images(job.input_paths, pages_dir, pdf_dpi=200)
            if not raw_pages:
                raise RuntimeError("No readable pages rendered from input")
            self.tracker.record_child_agent(job.invoice_id, "PREP_QR", "render_pages_child", (time.perf_counter() - t_render) * 1000.0, detail={"pageCount": len(raw_pages)})

            def _cache_probe_child() -> tuple:
                t0 = time.perf_counter()
                src_meta = [
                    {"path": str(p), "sha256": sha256_file(p), "fileBytes": p.stat().st_size}
                    for p in job.input_paths
                ]
                page_shas = [sha256_file(p) for p in raw_pages]
                cached_entries = (
                    [None for _ in page_shas]
                    if (job.bypass_ocr_cache or job.force_deep)
                    else [self._read_ocr_cache(ps) for ps in page_shas]
                )
                all_cached = bool(cached_entries) and all(ce is not None for ce in cached_entries)
                self.tracker.record_child_agent(job.invoice_id, "PREP_QR", "cache_probe_child", (time.perf_counter() - t0) * 1000.0, detail={"cacheReady": all_cached})
                return src_meta, page_shas, all_cached, cached_entries

            def _qr_child() -> Dict[str, Any]:
                t0 = time.perf_counter()
                res = decode_qr_from_image(str(raw_pages[0]), extra_paths=[str(p) for p in raw_pages[1:]])
                self.tracker.record_child_agent(job.invoice_id, "PREP_QR", "qr_decode_child", (time.perf_counter() - t0) * 1000.0, detail={"einvoiceFound": bool(res.get("einvoice_found"))})
                return res

            fut_probe = self._prep_pool.submit(_cache_probe_child)
            fut_qr = self._prep_pool.submit(_qr_child)

            src_meta, page_shas, all_cached, cached_entries = fut_probe.result()
            has_cached_override = bool(job.cached_ocr_json and Path(job.cached_ocr_json).is_file())
            all_cached_ready = bool(all_cached or has_cached_override)
            rcfg_prep = None if all_cached_ready else self._pick_gpu_for_role("ocr")
            if rcfg_prep is not None:
                _trigger_remote_gpu_warmup(rcfg_prep, role="ocr")
            rot_map_fast = {
                "90": cv2.ROTATE_90_COUNTERCLOCKWISE,
                "180": cv2.ROTATE_180,
                "270": cv2.ROTATE_90_CLOCKWISE,
            }
            known_upright_pages: List[bool] = []
            if all_cached_ready:
                # Cache hits or explicit cached OCR skip UVDoc dewarping, but preserve stored P2 orientation
                # via fast deterministic lossless cv2.rotate so zone overlays and region_boxes align cleanly.
                prep_records = []
                p2_paths = []
                for pi, raw_p in enumerate(raw_pages):
                    ce = cached_entries[pi] if pi < len(cached_entries) else None
                    c_ori = str((ce or {}).get("oriLabel") or "").strip()
                    if c_ori in rot_map_fast:
                        up_dir = work_dir / "preprocessed"
                        up_dir.mkdir(parents=True, exist_ok=True)
                        up_p = up_dir / f"{raw_p.stem}_upright_{c_ori}.png"
                        im0 = cv2.imread(str(raw_p))
                        if im0 is not None and im0.size > 0:
                            cv2.imwrite(str(up_p), cv2.rotate(im0, rot_map_fast[c_ori]))
                            prep_records.append({"raw_page": str(raw_p), "p2_path": str(up_p), "ori_label": c_ori, "skipped_cached": True})
                            p2_paths.append(up_p)
                            known_upright_pages.append(True)
                            continue
                    if c_ori == "0":
                        prep_records.append({"raw_page": str(raw_p), "p2_path": str(raw_p), "ori_label": "0", "skipped_cached": True})
                        p2_paths.append(raw_p)
                        known_upright_pages.append(True)
                    else:
                        prep_records.append({"raw_page": str(raw_p), "p2_path": str(raw_p), "ori_label": "0", "skipped_cached": True, "ori_unknown": True})
                        p2_paths.append(raw_p)
                        known_upright_pages.append(False)
                self.tracker.record_child_agent(job.invoice_id, "PREP_QR", "p2_prep_child", 0.0, status="skipped_cache_hit")
            else:
                def _p2_child() -> List[Dict[str, object]]:
                    t0 = time.perf_counter()
                    recs = preprocess_pages_p2(raw_pages, work_dir, paddlex_cache_dir=self.paddlex_cache, max_side=1800)
                    self.tracker.record_child_agent(job.invoice_id, "PREP_QR", "p2_prep_child", (time.perf_counter() - t0) * 1000.0, detail={"pages": len(recs)})
                    return recs

                fut_p2 = self._prep_pool.submit(_p2_child)
                prep_records = fut_p2.result()
                p2_paths = [Path(str(r["p2_path"])) for r in prep_records]
                known_upright_pages = [bool(r.get("ori_detected", True)) for r in prep_records]
                # v2.10.47: Suppress colored pre-printed letterhead logos (e.g. METRO yellow/blue banner)
                # colliding with top-of-page tables on continuation pages BEFORE OCR & Table Analyzer.
                for pi_deov, p2_img in enumerate(list(p2_paths)):
                    if pi_deov >= 1:
                        try:
                            deov_out = work_dir / "preprocessed" / f"{p2_img.stem}_deoverprint.png"
                            deov_res = suppress_colored_letterhead_overprint(p2_img, deov_out, is_continuation_page=True)
                            if deov_res.get("applied") and Path(str(deov_res["outputPath"])).is_file():
                                p2_paths[pi_deov] = Path(str(deov_res["outputPath"]))
                                if pi_deov < len(prep_records) and isinstance(prep_records[pi_deov], dict):
                                    prep_records[pi_deov]["letterheadDeoverprinted"] = True
                                    prep_records[pi_deov]["p2_path"] = str(p2_paths[pi_deov])
                        except Exception:
                            pass
                # Post-UVDoc QR retry: if raw mobile photo missed NIC e-Invoice QR due to paper curl,
                # retry QR decode on UVDoc-dewarped P2 images immediately.
                try:
                    raw_qr_now = fut_qr.result()
                    if isinstance(raw_qr_now, dict) and not raw_qr_now.get("einvoice_found") and p2_paths:
                        def _qr_p2_retry(base_qr: Dict[str, Any]) -> Dict[str, Any]:
                            p2_qr = decode_qr_from_image(str(p2_paths[0]), extra_paths=[str(p) for p in p2_paths[1:]])
                            if p2_qr.get("einvoice_found"):
                                if not p2_qr.get("upi_meta") and base_qr.get("upi_meta"):
                                    p2_qr["upi_meta"] = base_qr["upi_meta"]
                                return p2_qr
                            if not base_qr.get("upi_meta") and p2_qr.get("upi_meta"):
                                base_qr["upi_meta"] = p2_qr["upi_meta"]
                            return base_qr

                        fut_qr = self._prep_pool.submit(_qr_p2_retry, raw_qr_now)
                except Exception:
                    pass

            def _doc_index_child() -> Optional[Dict[str, Any]]:
                try:
                    t_idx = time.perf_counter()
                    idx_kw = {"bypass_cache": True} if job.force_deep else {}
                    try:
                        idx_res = build_document_line_index(
                            p2_paths,
                            canonical={},
                            cache_dir=self.cache_dir,
                            known_upright_pages=known_upright_pages,
                            **idx_kw,
                        )
                    except TypeError:
                        idx_res = build_document_line_index(
                            p2_paths,
                            canonical={},
                            cache_dir=self.cache_dir,
                            **idx_kw,
                        )
                    # Backfill orientation on legacy ocr_cache entries (missing oriLabel) so rotated scans
                    # like 180-deg upside-down bills recover upright p2_path & pagePreprocessOrientations.
                    if idx_res and all_cached_ready:
                        det_to_ori = {"0": "0", "90_cw": "90", "180": "180", "90_ccw": "270"}
                        pages_list = idx_res.get("pages") or []
                        for pi, prec in enumerate(prep_records):
                            if not prec.get("ori_unknown"):
                                continue
                            prec.pop("ori_unknown", None)
                            det_o = str(pages_list[pi].get("orient") or "0") if pi < len(pages_list) else "0"
                            ori_lbl = det_to_ori.get(det_o, "0")
                            if ori_lbl in rot_map_fast and pi < len(raw_pages):
                                im0 = cv2.imread(str(raw_pages[pi]))
                                if im0 is not None and im0.size > 0:
                                    im_rot = cv2.rotate(im0, rot_map_fast[ori_lbl])
                                    up_dir = work_dir / "preprocessed"
                                    up_dir.mkdir(parents=True, exist_ok=True)
                                    up_p = up_dir / f"{raw_pages[pi].stem}_upright_{ori_lbl}.png"
                                    cv2.imwrite(str(up_p), im_rot)
                                    p2_paths[pi] = up_p
                                    prec["p2_path"] = str(up_p)
                                    prec["ori_label"] = ori_lbl
                                    nh, nw = im_rot.shape[:2]
                                    apply_upright_rotation_to_doc_index_page(
                                        idx_res, pi, up_p, nw, nh, cache_dir=self.cache_dir
                                    )
                            if pi < len(page_shas):
                                self._backfill_ocr_cache_ori_label(page_shas[pi], ori_lbl)
                    self.tracker.record_child_agent(
                        job.invoice_id,
                        "PREP_QR",
                        "doc_line_index_child",
                        (time.perf_counter() - t_idx) * 1000.0,
                        detail={"pages": len(p2_paths), "tables": len((idx_res or {}).get("tableCropBoxes") or {})},
                    )
                    return idx_res
                except Exception:
                    return None

            # v2.10.47: Memory-First Supplier Logo Matcher (~20ms CPU, BEFORE OCR)
            logo_match_res: Dict[str, Any] = {"matched": False}
            if job.memory_db and p2_paths:
                try:
                    t_lg = time.perf_counter()
                    logo_match_res = match_supplier_logo(str(job.memory_db), p2_paths[0])
                    self.tracker.record_child_agent(
                        job.invoice_id,
                        "PREP_QR",
                        "logo_matcher_child",
                        (time.perf_counter() - t_lg) * 1000.0,
                        detail={
                            "matched": bool(logo_match_res.get("matched")),
                            "supplierGstin": str(logo_match_res.get("supplierGstin") or ""),
                            "confidence": float(logo_match_res.get("confidence") or 0.0),
                        },
                    )
                except Exception:
                    logo_match_res = {"matched": False}

            job.source_sha256 = src_meta
            pkt.update(
                {
                    "raw_pages": raw_pages,
                    "prep_records": prep_records,
                    "p2_paths": p2_paths,
                    "page_shas": page_shas,
                    "all_cached_ready": all_cached_ready,
                    "logo_match": logo_match_res,
                }
            )
            if rcfg_prep is not None:
                # Overlap CPU QR decode & RapidOCR region indexing with Stage 2 remote GPU inference.
                pkt["qr_info"] = {}
                pkt["document_index"] = None
                pkt["fut_qr"] = fut_qr
                pkt["fut_doc_index"] = self._prep_pool.submit(_doc_index_child)
            else:
                fut_doc = self._prep_pool.submit(_doc_index_child)
                pkt["qr_info"] = fut_qr.result()
                pkt["document_index"] = fut_doc.result()
            self._enqueue_ocr(pkt, priority=1)
        except Exception as ex:
            self._mark_job_failed(pkt, f"Stage1 Prep+QR error: {ex}")

    def _resolve_prep_futures(self, pkt: Dict[str, Any]) -> None:
        """Ensure deferred CPU QR and RapidOCR indexing futures have landed before downstream parsing/zoning."""
        fut_qr = pkt.pop("fut_qr", None)
        if fut_qr is not None:
            try:
                pkt["qr_info"] = fut_qr.result() or {}
            except Exception:
                pkt.setdefault("qr_info", {})
        fut_doc = pkt.pop("fut_doc_index", None)
        if fut_doc is not None:
            try:
                pkt["document_index"] = fut_doc.result()
            except Exception:
                pkt.setdefault("document_index", None)

    def _run_prep_stage(self) -> None:
        configure_isolated_paddlex(self.paddlex_cache)
        while True:
            pkt = self._q_prep.get()
            if pkt is None:
                break
            self._prep_job_pool.submit(self._prep_one_job, pkt)

    # ---------------- Stage 2: Parallel Child Visual OCR (Single Warm Server + Strip Repair) ----------------
    def _run_ocr_stream_with_gpu_takeover(
        self,
        log_dir: Path,
        data_url: str,
        prompt: str,
        *,
        max_tokens: Optional[int] = None,
        timeout_s: int = 300,
        extra_kwargs: Optional[Dict[str, Any]] = None,
        update_parallel_slots: bool = False,
        preempt_interval_s: float = 6.0,
    ) -> Tuple[Dict[str, Any], str]:
        """Run LightOnOCR via Remote GPU (unlimited natural EOS + repetition-loop safeguard, NO artificial max_tokens cap)
        or local CPU fallback with:
        1) Slot-entry GPU re-check (so Page 2 / queued pages never stay bound to stale local CPU),
        2) Mid-stream Remote GPU takeover (aborts slow local CPU grind within ~6s if a LAN GPU comes online),
        3) Local CPU fallback safety cap at 3072 tokens (v2.10.42)."""
        kw = dict(extra_kwargs or {})
        gpu_max_tokens: Optional[int] = int(max_tokens) if (max_tokens is not None and int(max_tokens) > 0) else None
        local_max_tokens: int = min(3072, max(128, int(max_tokens))) if (max_tokens is not None and int(max_tokens) > 0) else 3072
        eff_timeout_s = max(60, int(timeout_s or 300))
        route_override: Optional[str] = None
        max_handoffs = 2
        handoffs = 0

        def _gpu_online_now() -> bool:
            try:
                return self._pick_gpu_for_role("ocr", force_refresh=True) is not None
            except Exception:
                return False

        def _call_local_stream(srv_local: Any, allow_preempt: bool) -> Dict[str, Any]:
            local_kw = dict(kw)
            if allow_preempt:
                try:
                    return srv_local.chat_image_stream(
                        data_url,
                        prompt,
                        max_tokens=local_max_tokens,
                        timeout_s=min(360, eff_timeout_s),
                        preempt_check=_gpu_online_now,
                        preempt_interval_s=preempt_interval_s,
                        **local_kw,
                    )
                except TypeError:
                    # Backwards-compatible fallback for minimal test mock sessions
                    pass
            return srv_local.chat_image_stream(
                data_url,
                prompt,
                max_tokens=local_max_tokens,
                timeout_s=min(360, eff_timeout_s),
                **local_kw,
            )

        while True:
            srv = self._ensure_ocr_session(log_dir)
            if self._is_remote_session(srv):
                rcfg_cur = getattr(srv, "_remote_gpu_cfg", None)
                remote_slots = max(1, min(16, int(getattr(srv, "_remote_ocr_slots", 1) or 1)))
                node_url = str(getattr(srv, "_remote_gpu_url", "") or getattr(srv, "base_url", "")).strip().rstrip("/")
                if update_parallel_slots:
                    pool_sum = (rcfg_cur or {}).get("poolSummary") if isinstance(rcfg_cur, dict) else None
                    self._last_ocr_parallel_slots = int((pool_sum or {}).get("totalOcrSlots") or remote_slots)
                ocr_route = route_override or "remote_gpu"
                tried_urls: set[str] = set()
                cur_srv = srv
                cur_slots = remote_slots
                cur_url = node_url
                res = None
                fell_back_to_local = False
                for _attempt in range(4):
                    try:
                        with self._remote_ocr_inference_slot(cur_slots, node_url=cur_url):
                            res = cur_srv.chat_image_stream(
                                data_url,
                                prompt,
                                max_tokens=gpu_max_tokens,
                                timeout_s=eff_timeout_s,
                                **kw,
                            )
                        return res, ocr_route
                    except Exception as ex:
                        msg = str(ex or "").lower()
                        is_net_err = isinstance(ex, (requests.RequestException, ConnectionError, TimeoutError, OSError)) or any(
                            tok in msg for tok in ("connection", "timed out", "timeout", "unreachable", "refused", "reset by peer", "winerror 100")
                        )
                        if not is_net_err:
                            raise
                        if cur_url:
                            tried_urls.add(cur_url)
                            mark_remote_gpu_unhealthy(cur_url, cooldown_sec=3.0)
                        alt_srv = self._ensure_ocr_session(log_dir, exclude_urls=tried_urls)
                        if self._is_remote_session(alt_srv):
                            cur_srv = alt_srv
                            cur_slots = max(1, min(16, int(getattr(alt_srv, "_remote_ocr_slots", 1) or 1)))
                            cur_url = str(getattr(alt_srv, "_remote_gpu_url", "") or getattr(alt_srv, "base_url", "")).strip().rstrip("/")
                            ocr_route = "remote_gpu_failover"
                            continue
                        if not _should_fallback_to_local_cpu(ex, self.cache_dir):
                            raise
                        fell_back_to_local = True
                        break
                if not fell_back_to_local:
                    raise RuntimeError("No available GPU or local OCR session responded")
                local_route = "local_cpu_fallback"
            else:
                local_route = "local_cpu"

            # Local CPU execution path: always re-check Remote GPU INSIDE the slot AND allow mid-stream GPU preemption!
            if update_parallel_slots:
                self._last_ocr_parallel_slots = self.llama_parallel
            preempted_or_upgraded = False
            res_local: Optional[Dict[str, Any]] = None
            with self._lighton_inference_slot():
                if handoffs < max_handoffs and _gpu_online_now():
                    try:
                        self._close_ocr_session()
                    except Exception:
                        pass
                    handoffs += 1
                    route_override = "remote_gpu_takeover"
                    preempted_or_upgraded = True
                else:
                    if local_route == "local_cpu" and srv is not None and (not hasattr(srv, "is_alive") or srv.is_alive()):
                        srv_local = srv
                    else:
                        srv_local = self._ensure_local_ocr_session(log_dir)
                    res_local = _call_local_stream(srv_local, allow_preempt=(handoffs < max_handoffs))
                    if bool(res_local.get("preempted_by_gpu")):
                        try:
                            self._close_ocr_session()
                        except Exception:
                            pass
                        handoffs += 1
                        route_override = "remote_gpu_takeover"
                        preempted_or_upgraded = True
            if preempted_or_upgraded:
                continue
            if res_local is None:
                raise RuntimeError("Local OCR session returned no result")
            return res_local, local_route

    def _ocr_single_page_child(
        self,
        idx: int,
        p2_img: Path,
        p_sha: str,
        log_dir: Path,
        invoice_id: str,
        cached_text: Optional[str],
        bypass_cache: bool = False,
        force_deep: bool = False,
        ori_label: Optional[str] = None,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        if cached_text is not None and not force_deep:
            self.tracker.record_child_agent(invoice_id, "VISUAL_OCR", f"visual_ocr_cache_p{idx}", (time.perf_counter() - t0) * 1000.0)
            return {"idx": idx, "text": cached_text, "finish_reason": "cache_override", "truncated": False, "cached": True}

        cached = None if (bypass_cache or force_deep) else self._read_ocr_cache(p_sha)
        if cached is not None:
            self.tracker.record_child_agent(invoice_id, "VISUAL_OCR", f"visual_ocr_cache_p{idx}", (time.perf_counter() - t0) * 1000.0)
            return {"idx": idx, "text": cached["text"], "finish_reason": f"cache:{cached.get('finish_reason', 'stop')}", "truncated": False, "cached": True}

        eff_prompt = LIGHTON_RERUN_PROMPT if force_deep else LIGHTON_PROMPT
        # v2.10.51: Keep temperature=0.0 even on deep reruns so LightOnOCR never spins 70-100s in stochastic loops.
        extra_kwargs: Dict[str, Any] = {"temperature": 0.0, "cache_prompt": False} if force_deep else {}

        res, ocr_route = self._run_ocr_stream_with_gpu_takeover(
            log_dir,
            img_to_data_url(str(p2_img)),
            eff_prompt,
            max_tokens=None,
            timeout_s=300,
            extra_kwargs=extra_kwargs,
            update_parallel_slots=True,
        )
        txt = str(res.get("text") or "")
        fr = str(res.get("finish_reason") or "")
        tr = bool(res.get("truncated")) or bool(res.get("truncated_by_loop"))
        if not tr and not force_deep:
            self._write_ocr_cache(p_sha, txt, fr, False, ori_label=ori_label)
        self.tracker.record_child_agent(
            invoice_id,
            "VISUAL_OCR",
            f"visual_ocr_page_child_{idx}",
            (time.perf_counter() - t0) * 1000.0,
            detail={"finishReason": fr, "truncated": tr, "chars": len(txt), "route": ocr_route},
        )
        return {"idx": idx, "text": txt, "finish_reason": fr, "truncated": tr, "cached": False}

    def repair_vertical_band_with_meta(
        self,
        invoice_id: str,
        p2_img_path: Path,
        work_dir: Path,
        top_ratio: float = 0.48,
        bottom_ratio: float = 1.0,
        max_tokens: Optional[int] = None,
        prompt: Optional[str] = None,
        child_name: str = "visual_ocr_band_child",
    ) -> Tuple[str, str]:
        """Spawn a targeted Stage-2 child OCR call on a vertical crop band and return (text, finish_reason)."""
        t0 = time.perf_counter()
        tag = f"{int(round(top_ratio * 100))}_{int(round(bottom_ratio * 100))}"
        src_img = p2_img_path
        if src_img.parent.name != "preprocessed":
            up_path = work_dir / "preprocessed" / f"{p2_img_path.stem}_upright.png"
            src_img = orient_image_upright(p2_img_path, up_path, paddlex_cache_dir=self.paddlex_cache)
        band_path = work_dir / "preprocessed" / f"{p2_img_path.stem}_band_{tag}.png"
        cropped = (
            crop_footer_strip(src_img, band_path, top_ratio=top_ratio)
            if bottom_ratio >= 0.999
            else crop_vertical_band(src_img, band_path, top_ratio=top_ratio, bottom_ratio=bottom_ratio)
        )
        eff_prompt = prompt or "Extract the tax breakdown table, CGST, SGST, IGST, round off, grand total, and amount in words from this invoice bottom section."
        res, band_route = self._run_ocr_stream_with_gpu_takeover(
            work_dir / "logs",
            img_to_data_url(str(cropped)),
            eff_prompt,
            max_tokens=max_tokens,
            timeout_s=180,
            update_parallel_slots=False,
        )
        txt = str(res.get("text") or "")
        fr = str(res.get("finish_reason") or "")
        self.tracker.record_child_agent(
            invoice_id,
            "VISUAL_OCR",
            child_name,
            (time.perf_counter() - t0) * 1000.0,
            detail={"chars": len(txt), "finishReason": fr, "topRatio": top_ratio, "bottomRatio": bottom_ratio, "route": band_route},
        )
        return txt, fr

    def repair_vertical_band(
        self,
        invoice_id: str,
        p2_img_path: Path,
        work_dir: Path,
        top_ratio: float = 0.48,
        bottom_ratio: float = 1.0,
        max_tokens: int = 1200,
        prompt: Optional[str] = None,
        child_name: str = "visual_ocr_band_child",
    ) -> str:
        """Spawn a targeted Stage-2 child OCR call on a vertical crop band."""
        txt, _ = self.repair_vertical_band_with_meta(
            invoice_id,
            p2_img_path,
            work_dir,
            top_ratio=top_ratio,
            bottom_ratio=bottom_ratio,
            max_tokens=max_tokens,
            prompt=prompt,
            child_name=child_name,
        )
        return txt

    def repair_footer_strip_with_meta(
        self,
        invoice_id: str,
        p2_img_path: Path,
        work_dir: Path,
        top_ratio: float = 0.48,
        max_tokens: int = 1200,
        prompt: Optional[str] = None,
        child_name: str = "visual_ocr_footer_strip_child",
    ) -> Tuple[str, str]:
        return self.repair_vertical_band_with_meta(
            invoice_id,
            p2_img_path,
            work_dir,
            top_ratio=top_ratio,
            bottom_ratio=1.0,
            max_tokens=max_tokens,
            prompt=prompt,
            child_name=child_name,
        )

    def repair_footer_strip(
        self,
        invoice_id: str,
        p2_img_path: Path,
        work_dir: Path,
        top_ratio: float = 0.48,
        max_tokens: int = 1200,
        prompt: Optional[str] = None,
        child_name: str = "visual_ocr_footer_strip_child",
    ) -> str:
        """Spawn a fast targeted Stage-2 child OCR call on a bottom footer strip."""
        txt, _ = self.repair_footer_strip_with_meta(
            invoice_id,
            p2_img_path,
            work_dir,
            top_ratio=top_ratio,
            max_tokens=max_tokens,
            prompt=prompt,
            child_name=child_name,
        )
        return txt

    def _ocr_one_job(self, pkt: Dict[str, Any]) -> None:
        job: BatchJob = pkt["job"]
        try:
            self.tracker.transition(job.invoice_id, "VISUAL_OCR")
            p2_paths: List[Path] = pkt["p2_paths"]
            page_shas: List[str] = pkt["page_shas"]

            cached_override: Optional[List[str]] = None
            if job.cached_ocr_json and Path(job.cached_ocr_json).is_file():
                raw_c = json.loads(Path(job.cached_ocr_json).read_text(encoding="utf-8"))
                if isinstance(raw_c, list) and len(raw_c) == len(p2_paths):
                    cached_override = [str(x) for x in raw_c]

            log_dir = Path(job.work_dir) / "logs"
            prep_recs = list(pkt.get("prep_records") or [])
            if len(p2_paths) <= 1:
                ori_0 = str((prep_recs[0] or {}).get("ori_label") or "") if prep_recs else ""
                page_results = [
                    self._ocr_single_page_child(
                        1,
                        p2_paths[0],
                        page_shas[0],
                        log_dir,
                        job.invoice_id,
                        cached_override[0] if cached_override is not None else None,
                        bypass_cache=job.bypass_ocr_cache or job.force_deep,
                        force_deep=job.force_deep,
                        ori_label=ori_0,
                    )
                ]
            else:
                futs = [
                    self._ocr_pool.submit(
                        self._ocr_single_page_child,
                        idx,
                        p2_img,
                        p_sha,
                        log_dir,
                        job.invoice_id,
                        cached_override[idx - 1] if cached_override is not None else None,
                        job.bypass_ocr_cache or job.force_deep,
                        job.force_deep,
                        str((prep_recs[idx - 1] or {}).get("ori_label") or "") if (idx - 1) < len(prep_recs) else "",
                    )
                    for idx, (p2_img, p_sha) in enumerate(zip(p2_paths, page_shas), 1)
                ]
                page_results = [f.result() for f in futs]

            page_texts = [r["text"] for r in page_results]
            finish_reasons = [r["finish_reason"] for r in page_results]
            ocr_truncated = any(r["truncated"] for r in page_results)
            cache_hits = sum(1 for r in page_results if r["cached"])
            combined_ocr = "\n\n<!-- PAGE BREAK -->\n\n".join(page_texts)
            all_cached = cache_hits == len(p2_paths)

            # v2.10.52 (1-Way Zero-Zigzag Pipeline): Heal any truncated / repetition-looped pages
            # RIGHT HERE IN STAGE 2 while LightOnOCR-2-1B is STILL LOADED in VRAM (before Stage 3
            # swaps VRAM to GLM-OCR Q8_0!), eliminating backward GLM-OCR -> LightOnOCR swaps!
            if (
                job.mode in ("auto", "hybrid")
                and not all_cached
                and cached_override is None
                and p2_paths
                and (
                    ocr_truncated
                    or any(
                        str(fr or "").lower() in ("length", "repetition_loop", "wall_timeout")
                        or "repetition_loop" in str(fr or "").lower()
                        for fr in finish_reasons
                    )
                    or any(self._has_unclosed_html_table(pt or "") for pt in page_texts)
                )
            ):
                try:
                    self._resolve_prep_futures(pkt)
                    _qr_s2 = pkt.get("qr_info") or {}
                    _pre_s2 = parse_document_text_to_canonical(
                        combined_ocr,
                        qr_einvoice=_qr_s2.get("einvoice"),
                        known_client_gstin=job.client_gstin,
                        direction_hint=job.direction,
                        qr_upi_meta=_qr_s2.get("upi_meta"),
                        known_client_name=job.client_name,
                        memory_db=str(job.memory_db or ""),
                    )
                    _aud_s2 = (_pre_s2 or {}).get("_audit") or audit_invoice_math(
                        _pre_s2 or {},
                        raw_text=combined_ocr,
                        qr_einvoice=_qr_s2.get("einvoice"),
                        known_client_gstin=job.client_gstin,
                        direction_hint=job.direction,
                        known_client_name=job.client_name,
                        qr_upi_meta=_qr_s2.get("upi_meta"),
                    )
                    if not _aud_s2.get("fully_balanced") and isinstance(_pre_s2, dict):
                        _m_chg = False
                        if job.memory_db and Path(str(job.memory_db)).is_file():
                            try:
                                if apply_supplier_memory(_pre_s2, str(job.memory_db), client_gstin=job.client_gstin).get("appliedRules"):
                                    _m_chg = True
                            except Exception:
                                pass
                        if _qr_s2.get("upi_meta"):
                            try:
                                if resolve_upi_remaining_tax_gap(_pre_s2, qr_upi_meta=_qr_s2.get("upi_meta")):
                                    _m_chg = True
                            except Exception:
                                pass
                        if _m_chg:
                            _aud_s2 = audit_invoice_math(
                                _pre_s2,
                                raw_text=combined_ocr,
                                qr_einvoice=_qr_s2.get("einvoice"),
                                known_client_gstin=job.client_gstin,
                                direction_hint=job.direction,
                                known_client_name=job.client_name,
                                qr_upi_meta=_qr_s2.get("upi_meta"),
                            )
                    if not _aud_s2.get("fully_balanced"):
                        _rcfg_th_s2 = self._pick_gpu_for_role("table_helper")
                        _th_ready_s2 = bool(_rcfg_th_s2 and (_rcfg_th_s2.get("health") or {}).get("tableHelperReady"))
                        _inv_tot_s2 = float((_pre_s2 or {}).get("invoiceTotal") or 0.0)
                        _trunc_idxs = [
                            pi for pi, pt in enumerate(page_texts)
                            if (
                                str(finish_reasons[pi] if pi < len(finish_reasons) else "").lower() in ("length", "repetition_loop", "wall_timeout")
                                or "repetition_loop" in str(finish_reasons[pi] if pi < len(finish_reasons) else "").lower()
                                or self._has_unclosed_html_table(pt or "")
                            )
                        ]
                        # v2.10.53: Eliminate LightOn continuation + GLM-OCR double-work!
                        # When GLM-OCR is ready on GPU, a mid-table LightOn truncation will be replaced cleanly
                        # by GLM-OCR in Stage 2B (~20s) — only run a fast bottom footer crop on the LAST page
                        # if printed grand total is missing, and parallelize multi-page continuations on _ocr_pool!
                        _cont_plan: List[Tuple[int, float, str]] = []
                        for pi in _trunc_idxs:
                            if pi >= len(p2_paths):
                                continue
                            if _th_ready_s2:
                                if pi == (len(p2_paths) - 1) and _inv_tot_s2 <= 0.0:
                                    _cont_plan.append((
                                        pi,
                                        0.68,
                                        "Extract ONLY the tax summary, Round Off, Credit Note, Grand Total / Net Payable, and Amount in Words from this invoice footer.",
                                    ))
                            else:
                                _cont_plan.append((
                                    pi,
                                    0.45,
                                    "Extract ALL remaining item rows, adjustments, subtotal/total rows, tax summary, and grand total from this lower half of the invoice accurately in HTML.",
                                ))

                        def _run_s2_cont(item_plan: Tuple[int, float, str]) -> Tuple[int, str, str]:
                            pi_c, top_r, prm_c = item_plan
                            ct, cfr = self.repair_vertical_band_with_meta(
                                job.invoice_id,
                                p2_paths[pi_c],
                                Path(job.work_dir),
                                top_ratio=top_r,
                                bottom_ratio=1.00,
                                max_tokens=None,
                                prompt=prm_c,
                                child_name=f"visual_ocr_stage2_continuation_p{pi_c + 1}",
                            )
                            return pi_c, ct, cfr

                        if len(_cont_plan) == 1:
                            _cont_results = [_run_s2_cont(_cont_plan[0])]
                        elif len(_cont_plan) > 1:
                            _c_futs = [self._ocr_pool.submit(_run_s2_cont, cp) for cp in _cont_plan]
                            _cont_results = [f.result() for f in _c_futs]
                        else:
                            _cont_results = []

                        for pi_c, cont_txt, cont_fr in _cont_results:
                            if cont_txt.strip() and not self._is_hallucinated_band_output(cont_txt):
                                page_texts[pi_c] = self._splice_truncated_page_band(page_texts[pi_c], cont_txt)
                                if not self._has_unclosed_html_table(page_texts[pi_c]) and "repetition_loop" not in str(cont_fr or "").lower():
                                    finish_reasons[pi_c] = "stage2_continuation_healed"
                        if _cont_results:
                            combined_ocr = "\n\n<!-- PAGE BREAK -->\n\n".join(page_texts)
                            ocr_truncated = any(
                                str(fr or "").lower() in ("length", "repetition_loop", "wall_timeout")
                                or "repetition_loop" in str(fr or "").lower()
                                for fr in finish_reasons
                            ) or any(self._has_unclosed_html_table(pt or "") for pt in page_texts)
                except Exception:
                    pass

            pkt.update(
                {
                    "page_texts": page_texts,
                    "combined_ocr": combined_ocr,
                    "ocr_truncated": ocr_truncated,
                    "finish_reasons": finish_reasons,
                    "cache_hit": all_cached,
                    "has_cached_override": cached_override is not None,
                }
            )
            self.tracker.transition(job.invoice_id, "VISUAL_OCR", {"cacheHit": all_cached})
            self._q_table.put(pkt)
        except Exception as ex:
            self._mark_job_failed(pkt, f"Stage2 VisualOCR error: {ex}")

    def _run_visual_ocr_stage(self) -> None:
        while True:
            pkt = self._q_ocr.get()
            if pkt is None:
                break
            target_pool = self._cache_ocr_pool if pkt.get("all_cached_ready") else self._ocr_job_pool
            target_pool.submit(self._ocr_one_job, pkt)

    # ---------------- Stage 2B/2C: Primary GLM-OCR Table Analyzer + OCR Cross-Verifier ----------------
    def _table_one_job(self, pkt: Dict[str, Any]) -> None:
        job: BatchJob = pkt["job"]
        try:
            self._resolve_prep_futures(pkt)
            pkt.setdefault("table_analyzer_ran", False)
            pkt.setdefault("table_verifier_reports", [])
            page_texts: List[str] = list(pkt.get("page_texts") or [])
            p2_paths: List[Path] = list(pkt.get("p2_paths") or [])
            page_shas: List[str] = [str(s) for s in (pkt.get("page_shas") or []) if s]
            has_override = bool(pkt.get("has_cached_override"))
            if (
                job.mode in ("auto", "hybrid")
                and not has_override
                and p2_paths
                and page_texts
                and any(str(t or "").strip() for t in page_texts)
            ):
                sidecar_path: Optional[Path] = None
                if len(page_shas) == len(p2_paths) and page_shas:
                    tbl_key = hashlib.sha256(("|".join(page_shas)).encode("utf-8")).hexdigest()[:24]
                    sidecar_path = self.ocr_cache_dir / f"{tbl_key}_tbl_v2107.json"
                if pkt.get("cache_hit") and not job.force_deep and sidecar_path is not None and sidecar_path.is_file():
                    try:
                        sc = json.loads(sidecar_path.read_text(encoding="utf-8"))
                        sc_adopted = bool(sc.get("adopted", True))
                        sc_pages = sc.get("page_texts")
                        if not sc_adopted:
                            pkt["table_verifier_reports"] = list(sc.get("verifier_reports") or [])
                            pkt["table_analyzer_ran"] = True
                            self.tracker.record_child_agent(
                                job.invoice_id,
                                "TABLE_ANALYZER",
                                "glm_primary_table_cache",
                                0.0,
                                detail={"cacheHit": True, "adopted": False},
                            )
                            self._q_dispatch.put(pkt)
                            return
                        if isinstance(sc_pages, list) and len(sc_pages) == len(page_texts):
                            pkt["page_texts"] = [str(x or "") for x in sc_pages]
                            pkt["combined_ocr"] = "\n\n<!-- PAGE BREAK -->\n\n".join(pkt["page_texts"])
                            pkt["table_verifier_reports"] = list(sc.get("verifier_reports") or [])
                            pkt["table_analyzer_ran"] = True
                            self.tracker.record_child_agent(
                                job.invoice_id,
                                "TABLE_ANALYZER",
                                "glm_primary_table_cache",
                                0.0,
                                detail={"cacheHit": True, "adopted": True},
                            )
                            self._q_dispatch.put(pkt)
                            return
                    except Exception:
                        pass

                doc_idx_check = pkt.get("document_index") or {}
                combined_str = str(pkt.get("combined_ocr") or "\n\n<!-- PAGE BREAK -->\n\n".join(page_texts))
                has_table_cue = bool(doc_idx_check.get("tableCropBoxes")) or bool(re.search(r"<table\b", combined_str, re.IGNORECASE))
                _had_trunc_or_loop = bool(
                    pkt.get("ocr_truncated")
                    or any("repetition_loop" in str(fr).lower() for fr in (pkt.get("finish_reasons") or []))
                )
                _has_unclosed_tbl = any(self._has_unclosed_html_table(pt or "") for pt in page_texts)
                rcfg = self._pick_gpu_for_role("table_helper")
                _gpu_health = (rcfg.get("health") or {}) if rcfg else {}
                if os.environ.get("IV_FORCE_PRIMARY_TABLE", "") != "1":
                    if not _had_trunc_or_loop and not has_table_cue:
                        self.tracker.record_child_agent(
                            job.invoice_id,
                            "TABLE_ANALYZER",
                            "glm_primary_table_skipped_no_table",
                            0.0,
                            detail={"adopted": False, "reason": "no_table_detected"},
                        )
                        self._q_dispatch.put(pkt)
                        return
                    try:
                        qr_info_pre = pkt.get("qr_info") or {}
                        # v2.10.54: Evaluate balanced check with any dangling trailing footer table tag
                        # closed so a benign footer repetition_loop (e.g. Metro-2p) after all item rows
                        # extracted cleanly doesn't force a wasted 42s GLM-OCR re-scan!
                        closed_pages_pre = [self._close_dangling_html_tables(pt or "") for pt in page_texts]
                        eval_str_pre = "\n\n<!-- PAGE BREAK -->\n\n".join(closed_pages_pre) if _has_unclosed_tbl else combined_str
                        # v2.10.51/52: Keep supplier memory active during Stage-3 pre-check even on deep reruns
                        # (deep rerun should refresh OCR pixels, not discard learned supplier rules).
                        pre_canon = parse_document_text_to_canonical(
                            eval_str_pre,
                            qr_einvoice=qr_info_pre.get("einvoice"),
                            known_client_gstin=job.client_gstin,
                            direction_hint=job.direction,
                            qr_upi_meta=qr_info_pre.get("upi_meta"),
                            known_client_name=job.client_name,
                            memory_db=str(job.memory_db or ""),
                        )
                        pre_audit = (pre_canon or {}).get("_audit") or audit_invoice_math(
                            pre_canon or {},
                            raw_text=eval_str_pre,
                            qr_einvoice=qr_info_pre.get("einvoice"),
                            known_client_gstin=job.client_gstin,
                            direction_hint=job.direction,
                            known_client_name=job.client_name,
                            qr_upi_meta=qr_info_pre.get("upi_meta"),
                        )
                        if isinstance(pre_canon, dict) and (not pre_audit.get("fully_balanced") or pre_audit.get("missing_invoice_date")):
                            try:
                                _m_chg_pre = False
                                if job.memory_db and Path(str(job.memory_db)).is_file():
                                    if apply_supplier_memory(pre_canon, str(job.memory_db), client_gstin=job.client_gstin).get("appliedRules"):
                                        _m_chg_pre = True
                                if qr_info_pre.get("upi_meta"):
                                    if resolve_upi_remaining_tax_gap(pre_canon, qr_upi_meta=qr_info_pre.get("upi_meta")):
                                        _m_chg_pre = True
                                if _m_chg_pre:
                                    pre_audit = audit_invoice_math(
                                        pre_canon,
                                        raw_text=eval_str_pre,
                                        qr_einvoice=qr_info_pre.get("einvoice"),
                                        known_client_gstin=job.client_gstin,
                                        direction_hint=job.direction,
                                        known_client_name=job.client_name,
                                        qr_upi_meta=qr_info_pre.get("upi_meta"),
                                    )
                            except Exception:
                                pass
                        _pre_clean_balanced = bool(
                            pre_audit.get("fully_balanced")
                            and int(pre_audit.get("row_count") or 0) > 0
                            and pre_audit.get("taxable_match")
                            and pre_audit.get("tax_match")
                            and pre_audit.get("grand_balanced")
                            and not pre_audit.get("bad_rows")
                            and pre_audit.get("seller_gstin_valid")
                            and not pre_audit.get("missing_invoice_date")
                            and not pre_audit.get("qr_item_count_mismatch")
                        )
                        _pre_partial = (not _had_trunc_or_loop) and is_partial_continuation_payload({
                            "rawOcrText": combined_str,
                            "canonical": pre_canon or {},
                            "audit": pre_audit or {},
                            "renderedPageImages": [str(p) for p in p2_paths],
                        })
                        if _pre_clean_balanced and (_had_trunc_or_loop or _has_unclosed_tbl):
                            # Footer-only repetition loop after all item tables & totals balanced 100%:
                            # close any dangling footer tag and clear truncation flags so GLM & Stage-4 skip cleanly!
                            if _has_unclosed_tbl:
                                pkt["page_texts"] = closed_pages_pre
                                pkt["combined_ocr"] = eval_str_pre
                            pkt["ocr_truncated"] = False
                            pkt["finish_reasons"] = [
                                "footer_loop_already_balanced"
                                if "repetition_loop" in str(fr or "").lower()
                                else fr
                                for fr in (pkt.get("finish_reasons") or [])
                            ]
                        _pre_needs_tbl = should_attempt_table_helper(pre_audit, combined_str, pre_canon)
                        if (
                            _pre_clean_balanced
                            or _pre_partial
                            or (not _had_trunc_or_loop and not _pre_needs_tbl and int(pre_audit.get("row_count") or 0) > 0)
                        ):
                            _skip_reason = (
                                "partial_continuation_page"
                                if _pre_partial
                                else ("lighton_already_balanced" if _pre_clean_balanced else "table_not_disagreeing")
                            )
                            self.tracker.record_child_agent(
                                job.invoice_id,
                                "TABLE_ANALYZER",
                                "glm_primary_table_skipped_clean",
                                0.0,
                                detail={"adopted": False, "reason": _skip_reason},
                            )
                            self._q_dispatch.put(pkt)
                            return
                    except Exception:
                        pass

                # v2.10.46/52: Full-weight GLM-OCR Q8_0 (table_helper) whenever ready on GPU!
                gpu_th_ready = bool(rcfg and _gpu_health.get("tableHelperReady"))
                cpu_primary = os.environ.get("IV_CPU_PRIMARY_TABLE", "") == "1"
                if gpu_th_ready or cpu_primary:
                    t0 = time.perf_counter()
                    self.tracker.transition(job.invoice_id, "TABLE_ANALYZER")
                    doc_idx = pkt.get("document_index") or {}
                    qr_info = pkt.get("qr_info") or {}
                    log_dir = Path(job.work_dir) / "logs"
                    th_res = self._run_table_helper_or_remote(
                        log_dir,
                        lambda srv: run_primary_table_analyzer_on_pages(
                            p2_paths=p2_paths,
                            page_texts=page_texts,
                            work_dir=Path(job.work_dir),
                            server_session=srv,
                            table_crop_boxes=doc_idx.get("tableCropBoxes"),
                            word_boxes_by_page=doc_idx.get("wordBoxesByPage"),
                            orientation_by_page=doc_idx.get("orientationByPage"),
                            client_gstin=job.client_gstin,
                            direction=job.direction,
                            qr_einvoice=qr_info.get("einvoice"),
                            qr_upi_meta=qr_info.get("upi_meta"),
                        ),
                    )
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    if isinstance(th_res, dict) and th_res.get("ran"):
                        pkt["table_analyzer_ran"] = True
                        pkt["table_verifier_reports"] = list(th_res.get("verifier_reports") or [])
                        sc_adopted = bool(th_res.get("adopted")) and isinstance(th_res.get("page_texts"), list)
                        if sc_adopted:
                            pkt["page_texts"] = th_res["page_texts"]
                            pkt["combined_ocr"] = "\n\n<!-- PAGE BREAK -->\n\n".join(th_res["page_texts"])
                            # v2.10.46: Clear stale truncation flags once GLM-OCR replaced a truncated table cleanly
                            if not any(self._has_unclosed_html_table(pt or "") for pt in pkt["page_texts"]):
                                pkt["ocr_truncated"] = False
                                pkt["finish_reasons"] = [
                                    "table_helper_complete"
                                    if str(fr or "").lower() in ("length", "repetition_loop", "wall_timeout")
                                    or "repetition_loop" in str(fr or "").lower()
                                    else fr
                                    for fr in (pkt.get("finish_reasons") or [])
                                ]
                        if sidecar_path is not None:
                            try:
                                sidecar_path.parent.mkdir(parents=True, exist_ok=True)
                                tmp_sc = sidecar_path.with_suffix(".tmp")
                                tmp_sc.write_text(
                                    json.dumps(
                                        {
                                            "adopted": sc_adopted,
                                            "page_texts": th_res["page_texts"] if sc_adopted else None,
                                            "verifier_reports": pkt["table_verifier_reports"],
                                        },
                                        ensure_ascii=False,
                                    ),
                                    encoding="utf-8",
                                )
                                os.replace(tmp_sc, sidecar_path)
                            except Exception:
                                pass
                        self.tracker.record_child_agent(
                            job.invoice_id,
                            "TABLE_ANALYZER",
                            "glm_primary_table_child",
                            elapsed_ms,
                            detail={
                                "adopted": bool(th_res.get("adopted")),
                                "changedPages": int(th_res.get("changed_pages") or 0),
                                "reason": str(th_res.get("reason") or ""),
                            },
                        )
            self._q_dispatch.put(pkt)
        except Exception as ex:
            # Table analyzer failure must never drop the bill; degrade cleanly to LightOnOCR text
            pkt["table_analyzer_ran"] = False
            pkt["table_analyzer_error"] = str(ex)
            self._q_dispatch.put(pkt)

    def _run_table_stage(self) -> None:
        while True:
            pkt = self._q_table.get()
            if pkt is None:
                break
            self._table_pool.submit(self._table_one_job, pkt)

    # ---------------- Stage 3: Dynamic Category Dispatcher + Reusable Sub-Agent Pool ----------------
    def _run_category_wave(self, ctx: InvoiceWorkContext, categories: List[str], directives: Optional[Dict[str, Dict[str, Any]]] = None) -> None:
        # Ordered dependency waves so upstream peer providers publish before consumers read from PeerBus,
        # while independent sub-agents inside each wave run concurrently in the reusable pool.
        waves = [
            [c for c in ("qr_authority", "multipage_continuity") if c in categories],
            [c for c in ("supplier_identity", "buyer_direction", "invoice_header", "discount_charges", "round_off") if c in categories],
            [c for c in ("line_items",) if c in categories],
            [c for c in ("hsn_classification",) if c in categories],
            [c for c in ("tax_summary_slab",) if c in categories],
            [c for c in ("totals_words",) if c in categories],
        ]
        # Catch any dynamically registered extra category names in a final concurrent wave
        covered = {c for w in waves for c in w}
        extra = [c for c in categories if c not in covered]
        if extra:
            waves.append(extra)

        for wave in waves:
            if not wave:
                continue
            futures: Dict[str, Future] = {}
            for cat in wave:
                handler = REGISTRY.handler_for(cat)
                if handler is None:
                    continue
                self.tracker.agent_started(ctx.invoice_id, cat)
                d_payload = (directives or {}).get(cat)
                futures[cat] = self.pool.submit(handler, ctx, self.bus, d_payload)
            for cat, fut in futures.items():
                try:
                    ctx.agent_notes[cat] = fut.result()
                except Exception as ex:
                    ctx.agent_notes[cat] = {"error": str(ex)}
                finally:
                    self.tracker.agent_finished(ctx.invoice_id, cat)

    def _dispatch_one_job(self, pkt: Dict[str, Any]) -> None:
        job: BatchJob = pkt["job"]
        try:
            self._resolve_prep_futures(pkt)
            # v2.10.51: Keep learned supplier memory active even on deep reruns (only OCR cache is bypassed).
            eff_mem_db = job.memory_db
            ctx = InvoiceWorkContext(
                invoice_id=job.invoice_id,
                raw_ocr_text=pkt["combined_ocr"],
                page_texts=pkt["page_texts"],
                qr_info=pkt["qr_info"],
                client_gstin=job.client_gstin,
                client_name=job.client_name,
                direction=job.direction,
                memory_db=eff_mem_db,
                document_index=pkt.get("document_index"),
            )
            initialize_base_parse(ctx)
            categories = discover_bill_categories(ctx)
            self.tracker.transition(job.invoice_id, "CATEGORY_DISPATCH", {"dispatchedCategories": categories})
            self.tracker.transition(job.invoice_id, "PEER_SUBAGENTS")
            self._run_category_wave(ctx, categories)
            ctx.canonical = normalize_canonical_dict(
                ctx.canonical,
                ctx.raw_ocr_text,
                (ctx.qr_info or {}).get("einvoice"),
                qr_upi_meta=(ctx.qr_info or {}).get("upi_meta"),
                known_client_gstin=job.client_gstin,
                direction_hint=job.direction,
                known_client_name=job.client_name,
                memory_db=str(eff_mem_db or ""),
            )
            pkt["ctx"] = ctx
            pkt["categories"] = categories
            self._q_audit.put(pkt)
        except Exception as ex:
            self._mark_job_failed(pkt, f"Stage3 SubAgents error: {ex}")

    def _run_dispatch_stage(self) -> None:
        while True:
            pkt = self._q_dispatch.get()
            if pkt is None:
                break
            self._dispatch_job_pool.submit(self._dispatch_one_job, pkt)

    # ---------------- Stage 4: Continuous Parallel N->N AuditorAgent ----------------
    def _audit_one_job(self, pkt: Dict[str, Any]) -> None:
        job: BatchJob = pkt["job"]
        ctx: InvoiceWorkContext = pkt["ctx"]
        categories: List[str] = list(pkt.get("categories") or [])
        try:
            self.tracker.transition(job.invoice_id, "AUDIT", {"categoryAgentCount": len(categories)})
            qr_einv = (ctx.qr_info or {}).get("einvoice")
            qr_upi = (ctx.qr_info or {}).get("upi_meta")
            is_trunc = bool(pkt.get("ocr_truncated"))

            audit, audit_children = run_parallel_category_audits(
                ctx.canonical,
                categories,
                pool=self._audit_pool,
                bus=self.bus,
                invoice_id=job.invoice_id,
                pass_no=ctx.pass_no,
                qr_einvoice=qr_einv,
                truncated=is_trunc,
                known_client_gstin=job.client_gstin,
                direction_hint=job.direction,
                known_client_name=job.client_name,
                qr_upi_meta=qr_upi,
            )

            # v2.10.51 (Bug A fix): Apply learned supplier memory & UPI QR tax gap BEFORE deciding whether
            # Stage 4 needs an expensive 30-50s footer-strip LightOnOCR pass!
            if (
                not audit.get("fully_balanced")
                and isinstance(ctx.canonical, dict)
            ):
                _pre_mem_changed = False
                if job.memory_db and Path(str(job.memory_db)).is_file():
                    try:
                        _m_s4 = apply_supplier_memory(ctx.canonical, str(job.memory_db), client_gstin=job.client_gstin)
                        if _m_s4.get("appliedRules"):
                            _pre_mem_changed = True
                    except Exception:
                        pass
                if qr_upi:
                    try:
                        if resolve_upi_remaining_tax_gap(ctx.canonical, qr_upi_meta=qr_upi):
                            _pre_mem_changed = True
                    except Exception:
                        pass
                if _pre_mem_changed:
                    audit, audit_children = run_parallel_category_audits(
                        ctx.canonical,
                        categories,
                        pool=self._audit_pool,
                        bus=self.bus,
                        invoice_id=job.invoice_id,
                        pass_no=ctx.pass_no,
                        qr_einvoice=qr_einv,
                        truncated=is_trunc,
                        known_client_gstin=job.client_gstin,
                        direction_hint=job.direction,
                        known_client_name=job.client_name,
                        qr_upi_meta=qr_upi,
                    )

            # Fast Stage-2 footer-strip child recovery before considering heavier escalation
            issues_low = " ".join(audit.get("blocking_issues") or []).lower()
            raw_low = (ctx.raw_ocr_text or "").lower()
            is_page1_cont = (
                len(pkt.get("p2_paths") or []) <= 1
                and not is_trunc
                and not audit.get("truncated")
                and not audit.get("bad_rows")
                and (
                    float((ctx.canonical or {}).get("invoiceTotal") or 0.0) <= 0.0
                    or "printed grand total was not found" in issues_low
                )
                and bool(re.search(r"\b(?:cont\.?\s*page\s*\d+|page\s*1\s*(?:of|/)\s*[2-9]|carry\s*forward|to\s+be\s+continued)\b", raw_low))
            )
            has_rep_loop = any("repetition_loop" in str(fr).lower() for fr in (pkt.get("finish_reasons") or []))
            _c_ro = float((ctx.canonical or {}).get("roundOff") or 0.0)
            _c_tot = float((ctx.canonical or {}).get("invoiceTotal") or 0.0)
            _c_exp = (
                float((ctx.canonical or {}).get("taxableTotal") or 0.0)
                + float((ctx.canonical or {}).get("cgstTotal") or 0.0)
                + float((ctx.canonical or {}).get("sgstTotal") or 0.0)
                + float((ctx.canonical or {}).get("igstTotal") or 0.0)
                + float((ctx.canonical or {}).get("cessTotal") or 0.0)
                - float((ctx.canonical or {}).get("creditNoteTotal") or 0.0)
                - abs(float((ctx.canonical or {}).get("postTaxDiscountTotal") or 0.0))
            )
            _missing_ro_gap = (
                not audit.get("grand_balanced")
                and abs(_c_ro) < 0.001
                and _c_tot > 0.0
                and 0.04 <= abs(_c_tot - _c_exp) <= 0.99
            )
            # Detect EXACT truncated page indices (e.g. Page 1 of a 2-page 23-row Nandi Marketing invoice
            # where Page 1 truncated mid-table while Page 2 is only a short tax summary!).
            fin_list = list(pkt.get("finish_reasons") or [])
            trunc_page_indices: List[int] = []
            for pi, pt in enumerate(ctx.page_texts or []):
                fr_p = str(fin_list[pi] if pi < len(fin_list) else "").lower()
                if (
                    fr_p in ("length", "repetition_loop", "wall_timeout")
                    or "repetition_loop" in fr_p
                    or self._has_unclosed_html_table(pt or "")
                ):
                    trunc_page_indices.append(pi)
            has_any_trunc_page = bool(trunc_page_indices)

            if (
                not audit.get("fully_balanced")
                and not is_page1_cont
                and (
                    is_trunc
                    or has_rep_loop
                    or has_any_trunc_page
                    or audit.get("truncated")
                    or "printed grand total" in issues_low
                    or "truncated mid-table" in issues_low
                    or ("tax sum" in issues_low and "incl" in raw_low)
                    or _missing_ro_gap
                )
                and pkt.get("p2_paths")
                and (not pkt.get("cache_hit") or has_rep_loop or has_any_trunc_page or "printed grand total" in issues_low or _missing_ro_gap)
            ):
                p2_list = [Path(p) for p in (pkt.get("p2_paths") or [])]
                if trunc_page_indices and len(p2_list) > 1:
                    # Multi-page truncated recovery: recover bottom continuation in PARALLEL on _ocr_pool
                    valid_pi = [pi for pi in trunc_page_indices if pi < len(p2_list) and pi < len(ctx.page_texts)]

                    def _run_s4_cont(pi_s4: int) -> Tuple[int, str]:
                        ct, _ = self.repair_vertical_band_with_meta(
                            job.invoice_id,
                            p2_list[pi_s4],
                            Path(job.work_dir),
                            top_ratio=0.45,
                            bottom_ratio=1.00,
                            max_tokens=None,
                            prompt="Extract ALL remaining item rows, adjustments, subtotal/total rows, tax summary, and grand total from this lower half of the invoice accurately in HTML.",
                            child_name=f"visual_ocr_continuation_band_p{pi_s4 + 1}",
                        )
                        return pi_s4, ct

                    if len(valid_pi) == 1:
                        s4_conts = [_run_s4_cont(valid_pi[0])]
                    else:
                        s4_futs = [self._ocr_pool.submit(_run_s4_cont, pi_s4) for pi_s4 in valid_pi]
                        s4_conts = [f.result() for f in s4_futs]
                    for pi_s4, cont_txt in s4_conts:
                        if not self._is_hallucinated_band_output(cont_txt):
                            ctx.page_texts[pi_s4] = self._splice_truncated_page_band(ctx.page_texts[pi_s4], cont_txt)
                        else:
                            ctx.page_texts[pi_s4] = self._close_dangling_html_tables(ctx.page_texts[pi_s4] or "")
                    ctx.raw_ocr_text = "\n\n<!-- PAGE BREAK -->\n\n".join(ctx.page_texts)
                else:
                    target_img = p2_list[-1]
                    if (is_trunc or has_rep_loop) and len(ctx.canonical.get("rows") or []) <= 1:
                        recovered_parts = [
                            self.repair_vertical_band(
                                job.invoice_id,
                                target_img,
                                Path(job.work_dir),
                                top_ratio=0.20,
                                bottom_ratio=0.72,
                                max_tokens=None,
                                prompt="Extract all item rows and table columns accurately from this invoice table section.",
                                child_name="visual_ocr_items_band_child",
                            ),
                            self.repair_vertical_band(
                                job.invoice_id,
                                target_img,
                                Path(job.work_dir),
                                top_ratio=0.56,
                                bottom_ratio=1.00,
                                max_tokens=None,
                                prompt="Extract the remaining item rows, Gross/GST Totals, tax summary, grand total, and page number from this invoice bottom section.",
                                child_name="visual_ocr_footer_band_child",
                            ),
                        ]
                    else:
                        ft_txt, ft_fr = self.repair_footer_strip_with_meta(
                            job.invoice_id,
                            target_img,
                            Path(job.work_dir),
                            max_tokens=None,
                        )
                        if self._is_hallucinated_band_output(ft_txt):
                            ft_txt = ""
                        ft_low = ft_txt.lower()
                        _ft_s = ft_txt.strip()
                        _ft_trunc_tag = bool(_ft_s.endswith("<") or ft_low.count("<table") > ft_low.count("</table>"))
                        _has_vis_qwen_fb = bool(
                            (job.qwen_mmproj or self.qwen_mmproj) is not None
                            and Path(str(job.qwen_mmproj or self.qwen_mmproj)).is_file()
                        )
                        _need_bottom_retry = (
                            "repetition_loop" in ft_fr.lower()
                            or len(_ft_s) < 40
                            or (_ft_trunc_tag and not (_has_vis_qwen_fb and ft_fr.lower() == "length"))
                            or (
                                not (_has_vis_qwen_fb and ft_fr.lower() == "length")
                                and not any(
                                    k in ft_low
                                    for k in (
                                        "net amount payable",
                                        "net payable",
                                        "grand total",
                                        "round off",
                                        "rounding",
                                        "gross / gst",
                                        "amount in words",
                                        "invoice value",
                                        "bill amount",
                                        "taxable",
                                        "cgst",
                                        "sgst",
                                        "igst",
                                    )
                                )
                            )
                        )
                        if _need_bottom_retry:
                            bot_txt, _ = self.repair_vertical_band_with_meta(
                                job.invoice_id,
                                target_img,
                                Path(job.work_dir),
                                top_ratio=0.64,
                                bottom_ratio=1.00,
                                max_tokens=None,
                                prompt="Extract ONLY the tax summary, Gross/GST totals, Scheme Discount, Round Off, Net Amount Payable, and Amount in Words from this invoice bottom section.",
                                child_name="visual_ocr_footer_bottom_child",
                            )
                            if self._is_hallucinated_band_output(bot_txt):
                                bot_txt = ""
                            if "repetition_loop" in ft_fr.lower() or not ft_txt.strip():
                                recovered_parts = [bot_txt] if bot_txt.strip() else ([ft_txt] if ft_txt.strip() else [])
                            else:
                                recovered_parts = [ft_txt, bot_txt] if bot_txt.strip() else [ft_txt]
                        else:
                            recovered_parts = [ft_txt]

                    cleaned_parts: List[str] = []
                    for part_txt in recovered_parts:
                        if not str(part_txt or "").strip() or self._is_hallucinated_band_output(part_txt):
                            continue
                        clean_ft = re.sub(r"<(?:/?t[rdh]|/?tbody|/?thead|/?table)[^>]*$", "", part_txt.strip(), flags=re.IGNORECASE).strip()
                        if clean_ft.lower().count("<table") > clean_ft.lower().count("</table>"):
                            clean_ft += "</table>"
                        cleaned_parts.append(clean_ft)

                    if cleaned_parts:
                        if (is_trunc or has_rep_loop or has_any_trunc_page) and ctx.page_texts and self._has_unclosed_html_table(ctx.page_texts[-1] or ""):
                            for cp_txt in cleaned_parts:
                                ctx.page_texts[-1] = self._splice_truncated_page_band(ctx.page_texts[-1], cp_txt)
                            ctx.raw_ocr_text = "\n\n<!-- PAGE BREAK -->\n\n".join(ctx.page_texts)
                        else:
                            base_txt = ctx.raw_ocr_text or ""
                            if base_txt.lower().count("<table") > base_txt.lower().count("</table>"):
                                base_txt += "</table>\n\n"
                            joined_recovery = "\n\n".join(cleaned_parts)
                            # Drop any duplicate item table re-read by the footer crop whenever base_txt already
                            # contains a complete closed item table so only footer totals/tax summary/credit note append.
                            _base_has_closed_item_tbl = bool(
                                "<table" in base_txt.lower()
                                and not self._has_unclosed_html_table(base_txt)
                                and re.search(r"\b(?:item\s*(?:name|description)|description\s*of\s*goods|net\s*price|mrp|sr\.?\s*no|hsn|pcode)\b", base_txt, re.IGNORECASE)
                            )
                            if (not (is_trunc or has_rep_loop) or _base_has_closed_item_tbl) and "<table" in base_txt.lower():
                                def _strip_dup_item_tbl(m_tbl: re.Match[str]) -> str:
                                    tbl_html = m_tbl.group(0)
                                    low_t = tbl_html.lower()
                                    is_item = bool(re.search(r"\b(?:item\s*(?:name|description)|description\s*of\s*goods|net\s*price|mrp|sr\.?\s*no|pcode|qty)\b", low_t))
                                    is_tax_sum = bool(re.search(r"\b(?:tax\s*summary|hsn\s*(?:code)?/sac|credit\s*note|net\s*payable)\b", low_t))
                                    if is_item and not is_tax_sum:
                                        return ""
                                    if is_item and is_tax_sum:
                                        # Combined page table recovered by footer crop: keep summary/credit-note rows,
                                        # drop duplicate numbered item rows (Sl 1..99 + 6-8 digit PCode/HSN) so rows never double!
                                        def _drop_item_tr(m_tr: re.Match[str]) -> str:
                                            tr_s = m_tr.group(0)
                                            cells = [re.sub(r"<[^>]+>", "", c).strip() for _, c in re.findall(r"<(t[hd])\b[^>]*>(.*?)</\1>", tr_s, flags=re.IGNORECASE | re.DOTALL)]
                                            if len(cells) >= 5 and re.fullmatch(r"\d{1,3}\.?", cells[0]) and any(re.fullmatch(r"\d{6,8}", c) for c in cells[1:5]):
                                                return ""
                                            return tr_s
                                        return re.sub(r"<tr\b[^>]*>.*?</tr>", _drop_item_tr, tbl_html, flags=re.IGNORECASE | re.DOTALL)
                                    return tbl_html
                                joined_recovery = re.sub(r"<table\b[^>]*>.*?</table>", _strip_dup_item_tbl, joined_recovery, flags=re.IGNORECASE | re.DOTALL).strip()
                            if joined_recovery:
                                ctx.raw_ocr_text = base_txt + "\n\n" + joined_recovery
                                if ctx.page_texts:
                                    ctx.page_texts[-1] = self._close_dangling_html_tables(ctx.page_texts[-1] or "") + "\n\n" + joined_recovery
                pkt["ocr_truncated"] = False
                is_trunc = False
                initialize_base_parse(ctx)
                self._run_category_wave(ctx, categories)
                ctx.canonical = normalize_canonical_dict(
                    ctx.canonical,
                    ctx.raw_ocr_text,
                    qr_einv,
                    qr_upi_meta=qr_upi,
                    known_client_gstin=job.client_gstin,
                    direction_hint=job.direction,
                    known_client_name=job.client_name,
                    memory_db=str(job.memory_db or ""),
                )
                audit, audit_children = run_parallel_category_audits(
                    ctx.canonical,
                    categories,
                    pool=self._audit_pool,
                    bus=self.bus,
                    invoice_id=job.invoice_id,
                    pass_no=ctx.pass_no,
                    qr_einvoice=qr_einv,
                    truncated=False,
                )
                issues_low = " ".join(audit.get("blocking_issues") or []).lower()
                raw_low = (ctx.raw_ocr_text or "").lower()
                page_shas = list(pkt.get("page_shas") or [])
                if (
                    len(page_shas) == 1
                    and len(ctx.page_texts) == 1
                    and str(ctx.page_texts[0] or "").strip()
                    and not self._has_unclosed_html_table(ctx.page_texts[0])
                    and len(ctx.canonical.get("rows") or []) >= 1
                    and float(ctx.canonical.get("invoiceTotal") or 0.0) > 0.0
                    and bool(audit.get("fully_balanced"))
                ):
                    try:
                        _ori_rec0 = str(((pkt.get("prep_records") or [{}])[0] or {}).get("ori_label") or "")
                        self._write_ocr_cache(
                            page_shas[0],
                            ctx.page_texts[0],
                            "band_recovered",
                            False,
                            verified_balanced=True,
                            ori_label=_ori_rec0,
                        )
                    except Exception:
                        pass

            # Verify whole-rupee Net Payable box via bottom 28% strip if Amount-in-Words is exact whole rupees
            # while extracted invoiceTotal kept paise and no explicit Round Off line was detected.
            amt_w = float(audit.get("amount_in_words") or 0.0)
            inv_t = float(ctx.canonical.get("invoiceTotal") or 0.0)
            ro_v = float(ctx.canonical.get("roundOff") or 0.0)
            if (
                amt_w > 0.0
                and abs(amt_w - round(amt_w)) < 0.001
                and 0.04 <= abs(inv_t - amt_w) <= 0.99
                and "round off" not in raw_low
                and "round-off" not in raw_low
                and "rounding" not in raw_low
                and pkt.get("p2_paths")
            ):
                np_txt = self.repair_footer_strip(
                    job.invoice_id,
                    Path(pkt["p2_paths"][-1]),
                    Path(job.work_dir),
                    top_ratio=0.78,
                    max_tokens=1400,
                    prompt="Extract only the Tax Summary bottom Total row (especially Net Payable Amt), Round Off, Grand Total, and Amount in words accurately.",
                    child_name="visual_ocr_net_payable_child",
                )
                if np_txt.strip():
                    np_canon = parse_document_text_to_canonical(
                        np_txt,
                        qr_einvoice=qr_einv,
                        known_client_gstin=job.client_gstin,
                        direction_hint=job.direction,
                        qr_upi_meta=qr_upi,
                        known_client_name=job.client_name,
                        memory_db=str(job.memory_db or ""),
                    )
                    strip_tot = float(np_canon.get("invoiceTotal") or 0.0)
                    target_whole = int(round(amt_w))
                    # Also match printed whole-rupee Net Payable cell (e.g. 23,851.00 or 23851.00) if partial strip header lacked column label
                    if abs(strip_tot - amt_w) > 0.01:
                        for m_num in re.finditer(r"(?<![\d.])([0-9][0-9,]*)\.00\b", np_txt):
                            if int(m_num.group(1).replace(",", "")) == target_whole:
                                strip_tot = float(target_whole)
                                break
                    if strip_tot > 0 and abs(strip_tot - amt_w) <= 0.01:
                        tx_v = float(ctx.canonical.get("taxableTotal") or 0.0)
                        cg_v = float(ctx.canonical.get("cgstTotal") or 0.0)
                        sg_v = float(ctx.canonical.get("sgstTotal") or 0.0)
                        ig_v = float(ctx.canonical.get("igstTotal") or 0.0)
                        cs_v = float(ctx.canonical.get("cessTotal") or 0.0)
                        cn_v = float(ctx.canonical.get("creditNoteTotal") or 0.0)
                        ptd_v = abs(float(ctx.canonical.get("postTaxDiscountTotal") or 0.0))
                        cand_ro_v = round(strip_tot - (tx_v + cg_v + sg_v + ig_v + cs_v - cn_v - ptd_v), 2)
                        # Only absorb realistic paise/rupee rounding (never swallow doubled rows or huge totals gap as roundOff)
                        if abs(cand_ro_v) <= 2.00:
                            ctx.canonical["invoiceTotal"] = round(strip_tot, 2)
                            ctx.canonical["roundOff"] = cand_ro_v
                            ctx.raw_ocr_text = (ctx.raw_ocr_text or "") + "\n\n<!-- NET PAYABLE VERIFY -->\n" + np_txt.strip()
                            ctx.canonical = normalize_canonical_dict(
                                ctx.canonical,
                                ctx.raw_ocr_text,
                                qr_einv,
                                qr_upi_meta=qr_upi,
                                known_client_gstin=job.client_gstin,
                                direction_hint=job.direction,
                                known_client_name=job.client_name,
                                memory_db=str(job.memory_db or ""),
                            )
                            audit, audit_children = run_parallel_category_audits(
                                ctx.canonical,
                                categories,
                                pool=self._audit_pool,
                                bus=self.bus,
                                invoice_id=job.invoice_id,
                                pass_no=ctx.pass_no,
                                qr_einvoice=qr_einv,
                                truncated=is_trunc,
                            )

            # Pass 2 targeted self-correction via direct PeerBus CorrectionDirectives + selective re-audit
            cross_meta = audit.get("cross_verification") or {}
            if not audit.get("fully_balanced") or not cross_meta.get("stage1Passed", True):
                directives: Dict[str, Dict[str, Any]] = {}
                issues_blob = " ".join(audit.get("blocking_issues") or []).lower()
                suspects = set(cross_meta.get("suspectFields") or [])
                if "gstin" in issues_blob or not audit.get("seller_gstin_valid") or "seller.name" in suspects or "seller.gstin" in suspects:
                    directives["supplier_identity"] = {"reason": "gstin_or_seller_cross_check"}
                if not audit.get("buyer_gstin_valid") or "buyer.name" in suspects or "buyer.gstin" in suspects:
                    directives["buyer_direction"] = {"reason": "buyer_cross_check"}
                if "invoiceNumber" in suspects and "invoice_header" in categories:
                    directives["invoice_header"] = {"reason": "invoice_number_cross_check"}
                if audit.get("bad_rows") or not audit.get("slab_match") or not audit.get("tax_match"):
                    for dc in ("line_items", "hsn_classification", "tax_summary_slab"):
                        if dc in categories:
                            directives[dc] = {"reason": "row_or_slab_mismatch"}
                if not audit.get("grand_balanced") or not audit.get("words_match") or "invoiceTotal" in suspects:
                    if "totals_words" in categories:
                        directives["totals_words"] = {"reason": "grand_total_or_words_mismatch"}

                if directives:
                    ctx.pass_no = 2
                    self.tracker.transition(job.invoice_id, "SELF_CORRECT", {"passCount": 2})
                    for target_agent, d_payload in directives.items():
                        self.bus.publish("auditor_agent", target_agent, "correction_directive", ctx.invoice_id, d_payload, pass_no=2)
                    self._run_category_wave(ctx, list(directives.keys()), directives=directives)
                    ctx.canonical = normalize_canonical_dict(
                        ctx.canonical,
                        ctx.raw_ocr_text,
                        qr_einv,
                        qr_upi_meta=qr_upi,
                        known_client_gstin=job.client_gstin,
                        direction_hint=job.direction,
                        known_client_name=job.client_name,
                        memory_db=str(job.memory_db or ""),
                    )
                    # Re-audit only the affected categories in parallel and merge into the 1:1 audit children list
                    re_cats = [c for c in categories if c in directives] or list(directives.keys())
                    new_audit, updated_children = run_parallel_category_audits(
                        ctx.canonical,
                        re_cats,
                        pool=self._audit_pool,
                        bus=self.bus,
                        invoice_id=job.invoice_id,
                        pass_no=2,
                        qr_einvoice=qr_einv,
                        truncated=is_trunc,
                        known_client_gstin=job.client_gstin,
                        direction_hint=job.direction,
                        known_client_name=job.client_name,
                        qr_upi_meta=qr_upi,
                    )
                    by_cat = {c["category"]: c for c in updated_children}
                    merged_children = [by_cat.get(c["category"], c) for c in audit_children]
                    for c_rec in updated_children:
                        if all(m["category"] != c_rec["category"] for m in merged_children):
                            merged_children.append(c_rec)
                    audit = new_audit
                    audit["auditAgentCount"] = len(merged_children)
                    audit["categoryAgentCount"] = len(categories)
                    audit["perAgentAudit"] = merged_children
                    audit_children = merged_children

            self.tracker.record_audit_children(job.invoice_id, audit_children)
            ctx.audit = audit
            pkt["audit_children"] = audit_children
            self.bus.publish(
                "auditor_agent",
                "final_handoff",
                "audit_verdict",
                ctx.invoice_id,
                {
                    "fullyBalanced": bool(audit.get("fully_balanced")),
                    "blockingCount": len(audit.get("blocking_issues") or []),
                    "auditAgentCount": len(audit_children),
                },
                pass_no=ctx.pass_no,
            )
            self._q_handoff.put(pkt)
        except Exception as ex:
            self._mark_job_failed(pkt, f"Stage4 Auditor error: {ex}")

    def _run_audit_stage(self) -> None:
        while True:
            pkt = self._q_audit.get()
            if pkt is None:
                break
            self._audit_job_pool.submit(self._audit_one_job, pkt)

    # ---------------- Stage 5: Dedicated Continuous FinalHandoffAgent ----------------
    def _handoff_one_job(self, pkt: Dict[str, Any]) -> None:
        job: BatchJob = pkt["job"]
        ctx: InvoiceWorkContext = pkt["ctx"]
        try:
            self._resolve_prep_futures(pkt)
            self.tracker.transition(job.invoice_id, "FINAL_HANDOFF")
            canon = dict(ctx.canonical)
            canon.pop("_audit", None)
            qr_upi_h = (pkt.get("qr_info") or {}).get("upi_meta")
            enforce_post_extraction_ground_rules(
                canon,
                raw_text=ctx.raw_ocr_text or "",
                known_client_gstin=job.client_gstin,
                direction_hint=job.direction,
                known_client_name=job.client_name,
                memory_db=str(job.memory_db or ""),
            )
            resolve_upi_remaining_tax_gap(canon, qr_upi_meta=qr_upi_h)
            audit = audit_invoice_math(
                canon,
                raw_text=ctx.raw_ocr_text or "",
                qr_einvoice=(pkt.get("qr_info") or {}).get("einvoice"),
                known_client_gstin=job.client_gstin,
                direction_hint=job.direction,
                known_client_name=job.client_name,
                qr_upi_meta=qr_upi_h,
            )
            canon.pop("_audit", None)
            raw_tables = list(canon.pop("rawTablesHtml", []) or [])

            memory_meta: Dict[str, Any] = {
                "profileFound": False,
                "gstin": "",
                "canonicalName": "",
                "confirmedCount": 0,
                "preferredDirection": "",
                "preferredRecognitionMode": "",
                "appliedRules": [],
            }
            saved_agents: List[str] = []
            if job.memory_db:
                if not job.force_deep:
                    # v2.10.37: Always run READ-ONLY confirmed supplier memory lookup (never auto-writes
                    # unconfirmed rules!) even before an invoice is balanced so repeated suppliers'
                    # verified GSTIN/name/HSN/rate rules can actually heal yellow Review bills!
                    memory_meta = apply_supplier_memory(canon, str(job.memory_db), client_gstin=job.client_gstin)
                    if memory_meta.get("appliedRules") and not audit.get("fully_balanced"):
                        audit = audit_invoice_math(
                            canon,
                            raw_text=ctx.raw_ocr_text or "",
                            qr_einvoice=(pkt.get("qr_info") or {}).get("einvoice"),
                            known_client_gstin=job.client_gstin,
                            direction_hint=job.direction,
                            known_client_name=job.client_name,
                            qr_upi_meta=qr_upi_h,
                        )
                        canon.pop("_audit", None)
                else:
                    memory_meta["skippedReason"] = "force_deep_rerun_bypassed_unconfirmed_memory"

            elapsed = round(time.perf_counter() - float(pkt["started"]), 2)
            engine_tag = "LightOnOCR-2-1B-P2-Cached" if pkt.get("cache_hit") else "LightOnOCR-2-1B-P2"
            snap = self.tracker.snapshot(job.invoice_id)
            audit_children = pkt.get("audit_children") or []
            trace = {
                "invoiceId": job.invoice_id,
                "dispatchedCategories": pkt.get("categories", []),
                "categoryAgentCount": len(pkt.get("categories", [])),
                "auditAgentCount": len(audit_children),
                "auditChildAgents": audit_children,
                "stageChildAgents": snap.get("stageChildAgents", {}),
                "llamaParallelSlots": self._last_ocr_parallel_slots,
                "passCount": ctx.pass_no,
                "cacheHit": bool(pkt.get("cache_hit")),
                "tableAnalyzerRan": bool(pkt.get("table_analyzer_ran")),
                "tableAnalyzerError": str(pkt.get("table_analyzer_error") or ""),
                "tableVerifierReports": pkt.get("table_verifier_reports") or [],
                "finishReasons": pkt.get("finish_reasons", []),
                "savedAgentMemories": saved_agents,
                "agentNotes": ctx.agent_notes,
                "agentWarnings": [],
                "peerMessages": self.bus.trace_for_invoice(job.invoice_id),
                "stageHistory": snap.get("stageHistory", []),
            }

            sep_info = detect_separate_invoices_across_pages(
                pkt.get("page_texts") or [],
                known_client_gstin=job.client_gstin,
                direction_hint=job.direction,
                known_client_name=job.client_name,
            )
            separate_detected = bool(sep_info.get("detected"))
            if separate_detected:
                sep_summary = str(sep_info.get("summary") or "multiple standalone invoices")
                sep_msg = (
                    f"SEPARATE_INVOICES_MERGED: {sep_summary} are separate standalone invoices "
                    "merged in one scan — unlink/split required."
                )
                b_issues = list(audit.get("blocking_issues") or [])
                if sep_msg not in b_issues:
                    b_issues.insert(0, sep_msg)
                audit["blocking_issues"] = b_issues
                audit["fully_balanced"] = False
                audit["separate_invoices_detected"] = True

            _page_prep_orients: List[int] = []
            for _pr in (pkt.get("prep_records") or []):
                try:
                    _deg_v = int(str((_pr or {}).get("ori_label") or "0").strip())
                except Exception:
                    _deg_v = 0
                _page_prep_orients.append(_deg_v if _deg_v in (0, 90, 180, 270) else 0)

            logo_match_ho = pkt.get("logo_match") or {"matched": False}
            # If Logo Matcher confidently identified the supplier and OCR still has missing/invalid seller GSTIN, restore it!
            if (
                logo_match_ho.get("matched")
                and str(logo_match_ho.get("supplierGstin") or "").strip()
                and not is_valid_gstin(str((canon.get("seller") or {}).get("gstin") or ""))
                and str(logo_match_ho.get("supplierGstin") or "").upper() != str(job.client_gstin or "").upper()
            ):
                sel_lg = dict(canon.get("seller") or {})
                sel_lg["gstin"] = str(logo_match_ho["supplierGstin"]).upper()
                if logo_match_ho.get("canonicalName") and not str(sel_lg.get("name") or "").strip():
                    sel_lg["name"] = str(logo_match_ho["canonicalName"])
                canon["seller"] = sel_lg
                trace["agentWarnings"].append(f"Supplier GSTIN restored via Logo Matcher ({sel_lg['gstin']}, conf={logo_match_ho.get('confidence')}).")
            if isinstance(trace, dict):
                trace["logoMatch"] = logo_match_ho

            payload = {
                "schema": "AAH-INVOICEVISION-WORKER-V1",
                "engineUsed": engine_tag,
                "elapsedSec": elapsed,
                "preprocessing": pkt["prep_records"],
                "pagePreprocessOrientations": _page_prep_orients,
                "preprocessedImages": [str(p) for p in pkt["p2_paths"]],
                "renderedPageImages": [str(p) for p in pkt["raw_pages"]],
                "qrInfo": pkt["qr_info"],
                "logoMatch": logo_match_ho,
                "sourceFiles": job.source_sha256,
                "canonical": canon,
                "audit": audit,
                "supplierMemory": memory_meta,
                "rawOcrText": ctx.raw_ocr_text,
                "rawTablesHtml": raw_tables,
                "agentPipelineTrace": trace,
                "separateInvoicesDetected": separate_detected,
                "separateInvoiceSummary": str(sep_info.get("summary") or "") if separate_detected else "",
                "separateInvoicePages": sep_info.get("pages") if separate_detected else [],
            }

            work_dir = Path(job.work_dir)
            log_dir = work_dir / "logs"
            cur_audit = payload.get("audit") or {}
            doc_idx = pkt.get("document_index") or {}
            qr_einv_ho = (pkt.get("qr_info") or {}).get("einvoice")
            qr_upi_ho = (pkt.get("qr_info") or {}).get("upi_meta")

            # v2.10.46: Run table_verifier deterministically on LightOnOCR HTML tables too
            if "<table" in str(ctx.raw_ocr_text or "").lower() and not cur_audit.get("fully_balanced"):
                try:
                    wb_pages = doc_idx.get("wordBoxesByPage") or []
                    ori_pages = doc_idx.get("orientationByPage") or []
                    repaired_lo_html, tv_rep = verify_and_repair_table_html(
                        str(ctx.raw_ocr_text or ""),
                        full_page_ocr_text=str(ctx.raw_ocr_text or ""),
                        word_boxes=(wb_pages[0] if wb_pages else None),
                        orientation_deg=(ori_pages[0] if ori_pages else 0),
                        summary_taxable=float((payload.get("canonical") or {}).get("taxableTotal") or 0.0),
                        invoice_total=float((payload.get("canonical") or {}).get("invoiceTotal") or 0.0),
                    )
                    if tv_rep.get("shiftRepaired") or tv_rep.get("freeRows") or tv_rep.get("droppedRows"):
                        cand_tv = parse_document_text_to_canonical(
                            repaired_lo_html,
                            qr_einvoice=qr_einv_ho,
                            qr_upi_meta=qr_upi_ho,
                            known_client_gstin=job.client_gstin,
                            direction_hint=job.direction,
                            known_client_name=job.client_name,
                            memory_db=str(job.memory_db or ""),
                        )
                        cand_tv_aud = cand_tv.get("_audit") or {}
                        if cand_tv_aud.get("fully_balanced") and not cur_audit.get("fully_balanced"):
                            ctx.raw_ocr_text = repaired_lo_html
                            payload["rawOcrText"] = repaired_lo_html
                            payload["canonical"] = {k: v for k, v in cand_tv.items() if k != "_audit"}
                            payload["audit"] = cand_tv_aud
                            cur_audit = cand_tv_aud
                            trace["agentWarnings"].append("LightOnOCR HTML repaired deterministically via table_verifier.")
                except Exception:
                    pass

            # v2.10.52 (1-Way Full-Weight Order): Run GLM-OCR Q8_0 (table_helper) FIRST before
            # ever falling back to Bank-OCR PaddleOCR-VL-1.6 (prevents 108s Bank-OCR swaps when GLM fixes it!).
            _rcfg_ho = self._pick_gpu_for_role("table_helper")
            _ho_th_allowed = (not _rcfg_ho) or bool((_rcfg_ho.get("health") or {}).get("tableHelperReady", False))
            if (
                not separate_detected
                and job.mode in ("auto", "hybrid")
                and not pkt.get("table_analyzer_ran")
                and _ho_th_allowed
                and str(ctx.raw_ocr_text or "").strip()
                and not is_partial_continuation_payload(payload)
                and should_attempt_table_helper(cur_audit, str(ctx.raw_ocr_text or ""), payload.get("canonical"))
            ):
                try:
                    th_res = self._run_table_helper_or_remote(
                        log_dir,
                        lambda srv_th: apply_table_helper_to_worker_payload(
                            payload,
                            llama_server=self.llama_server,
                            work_dir=work_dir,
                            client_gstin=job.client_gstin,
                            direction=job.direction,
                            memory_db=str(job.memory_db or ""),
                            threads=self.threads,
                            cache_dir=self.cache_dir,
                            server_session=srv_th,
                            table_crop_boxes=doc_idx.get("tableCropBoxes"),
                            word_boxes_by_page=doc_idx.get("wordBoxesByPage"),
                            orientation_by_page=doc_idx.get("orientationByPage"),
                        ),
                    )
                    if isinstance(th_res, dict) and th_res.get("improved"):
                        ctx.raw_ocr_text = str(payload.get("rawOcrText") or ctx.raw_ocr_text)
                        cur_audit = payload.get("audit") or cur_audit
                except Exception as th_ex:
                    trace["agentWarnings"].append(f"TableHelper skipped: {type(th_ex).__name__}: {th_ex}")

            # Last-resort table cross-check: PaddleOCR-VL-1.6-GGUF (bank_ocr role) fires ONLY if BOTH
            # LightOnOCR-2-1B AND GLM-OCR-Q8_0 STILL left an actual TABLE discrepancy (or 0 rows / QR ItemCnt mismatch)!
            # v2.10.54: Strictly gated on table disagreement so header-only issues (e.g. missing invoiceNumber
            # or footer round-off) NEVER trigger a 25-75s Bank-OCR VRAM swap before Qwen heals them in 3s!
            _pvl_reg = classify_disagreement_regions(cur_audit, payload.get("canonical"), str(ctx.raw_ocr_text or ""))
            _need_paddle_vl = (
                not separate_detected
                and job.mode in ("auto", "hybrid")
                and not is_partial_continuation_payload(payload)
                and (
                    int(cur_audit.get("row_count") or 0) == 0
                    or bool(cur_audit.get("qr_item_count_mismatch"))
                    or (not cur_audit.get("fully_balanced") and bool(_pvl_reg.get("table")))
                )
            )
            if _need_paddle_vl:
                rcfg_pvl = self._pick_gpu_for_role("bank_ocr")
                _pvl_health = (rcfg_pvl.get("health") or {}) if rcfg_pvl else {}
                if rcfg_pvl and _pvl_health.get("bankOcrModelReady"):
                    try:
                        p2_list = [Path(str(p)) for p in (pkt.get("p2_paths") or pkt.get("raw_pages") or []) if Path(str(p)).is_file()]
                        if p2_list:
                            pvl_pages_html: List[str] = []
                            with RemoteLlamaSession(str(rcfg_pvl["url"]), role="bank_ocr", api_key=str(rcfg_pvl.get("apiKey") or "")) as srv_pvl:
                                for pp in p2_list:
                                    b64_img = img_to_data_url(str(pp))
                                    pvl_res = srv_pvl.chat_image_stream(b64_img, "Table Recognition:", max_tokens=None, timeout_s=180)
                                    raw_otsl = str(pvl_res.get("text") or "")
                                    conv_html = otsl_to_html_table(raw_otsl)
                                    if conv_html.strip():
                                        pvl_pages_html.append(conv_html)
                            if pvl_pages_html:
                                pvl_combined = "\n\n".join(pvl_pages_html)
                                hdr_prefix = str(ctx.raw_ocr_text or "").split("<table", 1)[0][:2000]
                                merged_pvl_text = (hdr_prefix + "\n\n" + pvl_combined).strip() if hdr_prefix.strip() else pvl_combined
                                cand_pvl = parse_document_text_to_canonical(
                                    merged_pvl_text,
                                    qr_einvoice=qr_einv_ho,
                                    qr_upi_meta=qr_upi_ho,
                                    known_client_gstin=job.client_gstin,
                                    direction_hint=job.direction,
                                    known_client_name=job.client_name,
                                    memory_db=str(job.memory_db or ""),
                                )
                                cand_pvl_aud = cand_pvl.get("_audit") or {}
                                old_rows_n = int(cur_audit.get("row_count") or 0)
                                new_rows_n = len(cand_pvl.get("rows") or [])
                                old_bal = bool(cur_audit.get("fully_balanced"))
                                new_bal = bool(cand_pvl_aud.get("fully_balanced"))
                                old_cn = float((payload.get("canonical") or {}).get("creditNoteTotal") or 0.0)
                                new_cn = float(cand_pvl.get("creditNoteTotal") or 0.0)
                                adopt_pvl = (
                                    (new_bal and not old_bal)
                                    or (new_bal and new_rows_n > old_rows_n)
                                    or (new_bal and new_cn > 0.0 and old_cn == 0.0)
                                    or (not old_bal and new_rows_n > old_rows_n and len(cand_pvl_aud.get("blocking_issues") or []) <= len(cur_audit.get("blocking_issues") or []))
                                )
                                if adopt_pvl:
                                    ctx.raw_ocr_text = merged_pvl_text
                                    payload["rawOcrText"] = merged_pvl_text
                                    payload["canonical"] = {k: v for k, v in cand_pvl.items() if k != "_audit"}
                                    payload["audit"] = cand_pvl_aud
                                    cur_audit = cand_pvl_aud
                                    payload["engineUsed"] = str(payload.get("engineUsed") or "LightOnOCR-2-1B") + " + PaddleOCR-VL-1.6"
                                    trace["paddleVlAssisted"] = True
                                else:
                                    trace["paddleVlAttempted"] = True
                    except Exception as pvl_ex:
                        trace["agentWarnings"].append(f"PaddleOCR-VL-1.6 cross-correction note: {type(pvl_ex).__name__}: {pvl_ex}")

            eff_text_model = job.text_model or self.default_text_model
            eff_qwen_mmproj = job.qwen_mmproj or self.qwen_mmproj
            _remote_qwen_cfg = self._pick_gpu_for_role("qwen")
            _has_qwen_anywhere = bool(
                (_remote_qwen_cfg and (_remote_qwen_cfg.get("health") or {}).get("qwenModelReady"))
                or (eff_text_model is not None and eff_text_model.is_file())
            )
            if (
                not separate_detected
                and _has_qwen_anywhere
                and str(ctx.raw_ocr_text or "").strip()
                and not is_partial_continuation_payload(payload)
            ):
                # v2.10.53: Run Mandatory Round-3 Visual Header Cross-Check FIRST (1 fast ~3s Qwen call that
                # reads Seller/Buyer/GSTIN/InvNo/Date/IRN/Ack directly from header pixels!), then ONLY run
                # targeted footer/header region re-OCR if the bill STILL disagrees after Round-3!
                # Eliminates duplicate back-to-back Qwen calls on the same header image!
                cur_audit = payload.get("audit") or {}
                two_stg = cur_audit.get("two_stage_verification") or {}
                if not two_stg.get("stage2AiCrossChecked") and job.mode != "fast":
                    if isinstance(trace, dict):
                        trace["stage25Attempted"] = True
                    _hdr_img_p = ""
                    _ori0 = _page_prep_orients[0] if _page_prep_orients else 0
                    if _ori0 == 0 and pkt.get("raw_pages") and Path(str(pkt["raw_pages"][0])).is_file():
                        _hdr_img_p = str(pkt["raw_pages"][0])
                    elif pkt.get("p2_paths") and Path(str(pkt["p2_paths"][0])).is_file():
                        _hdr_img_p = str(pkt["p2_paths"][0])
                    try:
                        self._run_text_or_remote(
                            eff_text_model or self.lighton_model,
                            log_dir,
                            lambda srv_txt: apply_two_stage_cross_verify_to_worker_payload(
                                payload,
                                llama_server=self.llama_server,
                                text_model=eff_text_model or self.lighton_model,
                                work_dir=work_dir,
                                client_gstin=job.client_gstin,
                                client_name=job.client_name,
                                financial_year=job.financial_year,
                                client_additional_gstins=job.client_additional_gstins,
                                direction=job.direction,
                                memory_db=str(job.memory_db or ""),
                                threads=self.threads,
                                server_session=srv_txt,
                                mmproj_path=eff_qwen_mmproj,
                                header_image_path=_hdr_img_p,
                            ),
                            mmproj_path=eff_qwen_mmproj,
                        )
                        cur_audit = payload.get("audit") or cur_audit
                    except Exception as s2_ex:
                        trace["agentWarnings"].append(f"Round3 AI CrossCheck note: {type(s2_ex).__name__}: {s2_ex}")

                cur_audit = payload.get("audit") or {}
                reg = classify_disagreement_regions(cur_audit, payload.get("canonical"), str(ctx.raw_ocr_text or ""))
                if job.mode in ("auto", "hybrid") and not cur_audit.get("fully_balanced") and (reg.get("header") or reg.get("footer")) and not reg.get("table"):
                    try:
                        reg_res = self._run_text_or_remote(
                            eff_text_model or self.lighton_model,
                            log_dir,
                            lambda srv_reg: apply_targeted_region_reocr_to_worker_payload(
                                payload,
                                llama_server=self.llama_server,
                                qwen_model=eff_text_model or self.lighton_model,
                                qwen_mmproj=eff_qwen_mmproj,
                                work_dir=work_dir,
                                client_gstin=job.client_gstin,
                                direction=job.direction,
                                memory_db=str(job.memory_db or ""),
                                threads=self.threads,
                                cache_dir=self.cache_dir,
                                server_session=srv_reg,
                            ),
                            mmproj_path=eff_qwen_mmproj,
                        )
                        if isinstance(trace, dict):
                            trace["qwenPassUsed"] = True
                            trace["qwenTargetedRan"] = True
                        if isinstance(reg_res, dict) and reg_res.get("improved"):
                            ctx.raw_ocr_text = str(payload.get("rawOcrText") or ctx.raw_ocr_text)
                    except Exception as reg_ex:
                        trace["agentWarnings"].append(f"Targeted RegionReOCR skipped: {type(reg_ex).__name__}: {reg_ex}")

                cur_audit = payload.get("audit") or {}
                need_esc = (
                    not cur_audit.get("fully_balanced")
                    or int(cur_audit.get("row_count") or 0) == 0
                    or not cur_audit.get("seller_gstin_valid")
                    or not cur_audit.get("buyer_gstin_valid")
                    or bool(cur_audit.get("missing_invoice_date"))
                )
                _has_visual_qwen = bool(
                    (_remote_qwen_cfg and (_remote_qwen_cfg.get("health") or {}).get("qwenModelReady"))
                    or (eff_qwen_mmproj is not None and eff_qwen_mmproj.is_file())
                )
                _table_math_broken = bool(
                    not cur_audit.get("taxable_match")
                    or not cur_audit.get("tax_match")
                    or not cur_audit.get("slab_match")
                    or bool(cur_audit.get("bad_rows"))
                )
                _qwen_already_used = bool(isinstance(trace, dict) and trace.get("qwenPassUsed"))
                if (
                    job.mode in ("auto", "hybrid")
                    and need_esc
                    and not _qwen_already_used
                    and not (_has_visual_qwen and _table_math_broken)
                    and should_attempt_stage25_text_ai(cur_audit, ctx.raw_ocr_text, payload.get("canonical"), trace=trace)
                ):
                    if isinstance(trace, dict):
                        trace["stage25Attempted"] = True
                        trace["qwenPassUsed"] = True
                    try:
                        self._run_text_or_remote(
                            eff_text_model or self.lighton_model,
                            log_dir,
                            lambda srv_txt: apply_text_ai_repair_to_worker_payload(
                                payload,
                                llama_server=self.llama_server,
                                text_model=eff_text_model or self.lighton_model,
                                work_dir=work_dir,
                                client_gstin=job.client_gstin,
                                direction=job.direction,
                                memory_db=str(job.memory_db or ""),
                                threads=self.threads,
                                server_session=srv_txt,
                                mmproj_path=eff_qwen_mmproj,
                            ),
                            mmproj_path=eff_qwen_mmproj,
                        )
                    except Exception as s25_ex:
                        trace["agentWarnings"].append(f"Stage2.5 TextAI skipped: {type(s25_ex).__name__}: {s25_ex}")
                    cur_audit = payload.get("audit") or {}

            # v2.10.46: Execute unified 3-Round Verification Route (R1 Output/Format/Table -> R2 Auditor -> R3 AI Cross-Check)
            try:
                cur_canon_v = payload.get("canonical") or {}
                cur_audit_v = payload.get("audit") or {}
                two_stg_v = cur_audit_v.get("two_stage_verification") or {}

                def _r3_summary_cb(_r1: Dict[str, Any], _r2: Dict[str, Any]) -> Dict[str, Any]:
                    from ai_analyst import run_deterministic_audit

                    sel_v = cur_canon_v.get("seller") if isinstance(cur_canon_v.get("seller"), dict) else {}
                    buy_v = cur_canon_v.get("buyer") if isinstance(cur_canon_v.get("buyer"), dict) else {}
                    det_r = run_deterministic_audit(
                        {
                            "invoiceNumber": cur_canon_v.get("invoiceNumber") or "",
                            "invoiceDate": cur_canon_v.get("invoiceDate") or "",
                            "direction": job.direction or "Auto",
                            "recognitionMode": (payload.get("supplierMemory") or {}).get("preferredRecognitionMode") or "Accounting Invoice",
                            "clientGstin": job.client_gstin,
                            "sellerName": sel_v.get("name") or "",
                            "sellerGstin": sel_v.get("gstin") or "",
                            "buyerName": buy_v.get("name") or "",
                            "buyerGstin": buy_v.get("gstin") or "",
                            "taxableTotal": cur_canon_v.get("taxableTotal") or 0.0,
                            "cgstTotal": cur_canon_v.get("cgstTotal") or 0.0,
                            "sgstTotal": cur_canon_v.get("sgstTotal") or 0.0,
                            "igstTotal": cur_canon_v.get("igstTotal") or 0.0,
                            "cessTotal": cur_canon_v.get("cessTotal") or 0.0,
                            "creditNoteTotal": cur_canon_v.get("creditNoteTotal") or 0.0,
                            "postTaxDiscountTotal": cur_canon_v.get("postTaxDiscountTotal") or 0.0,
                            "otherCharges": cur_canon_v.get("otherCharges") or 0.0,
                            "roundOff": cur_canon_v.get("roundOff") or 0.0,
                            "invoiceTotal": cur_canon_v.get("invoiceTotal") or 0.0,
                            "reverseCharge": bool(cur_canon_v.get("reverseCharge", False)),
                            "financialYear": job.financial_year,
                            "rows": cur_canon_v.get("rows") or [],
                            "gstSlabs": cur_canon_v.get("gstSlabs") or [],
                            "rawOcrText": str(ctx.raw_ocr_text or ""),
                            "blockingFlags": list(_r2.get("blockingIssues") or []),
                        },
                        memory_db=str(job.memory_db or ""),
                    )
                    return {
                        "engine": str(two_stg_v.get("stage2Model") or "Qwen3-VL-4B + AI Analyst") if two_stg_v.get("stage2AiCrossChecked") else "Deterministic GST & Memory Analyst",
                        "aiModelCrossChecked": bool(two_stg_v.get("stage2AiCrossChecked")),
                        "verdict": str(det_r.get("verdict") or "Verified"),
                        "findings": list(det_r.get("findings") or [])[:12],
                        "recommendations": list(det_r.get("recommendations") or [])[:6],
                        "acceptedFixes": list(two_stg_v.get("correctionsApplied") or []),
                        "llmSummary": str(two_stg_v.get("aiNotes") or ""),
                    }

                v_route = run_three_round_verification(
                    cur_canon_v,
                    cur_audit_v,
                    str(ctx.raw_ocr_text or ""),
                    memory_db=str(job.memory_db or ""),
                    qr_einvoice=qr_einv_ho,
                    qr_upi_meta=qr_upi_ho,
                    client_gstin=job.client_gstin,
                    financial_year=job.financial_year,
                    truncated=bool(pkt.get("ocr_truncated") or cur_audit_v.get("truncated")),
                    ai_crosscheck_fn=_r3_summary_cb,
                )
                payload["verificationRoute"] = v_route
                if isinstance(trace, dict):
                    trace["verificationRoute"] = {
                        "overallVerdict": v_route.get("overallVerdict"),
                        "qrPrioritySource": v_route.get("qrPrioritySource"),
                        "memoryFirstApplied": v_route.get("memoryFirstApplied"),
                        "r1Passed": bool((v_route.get("round1") or {}).get("passed")),
                        "r2Passed": bool((v_route.get("round2") or {}).get("passed")),
                        "r3Executed": bool((v_route.get("round3") or {}).get("executed")),
                        "r3Verdict": (v_route.get("round3") or {}).get("verdict"),
                    }
            except Exception as vr_ex:
                trace["agentWarnings"].append(f"VerificationRoute note: {type(vr_ex).__name__}: {vr_ex}")

            # Wire previously dead persist_learned_agent_memories when invoice is 100% balanced
            try:
                if (payload.get("audit") or {}).get("fully_balanced") and job.memory_db:
                    ctx.canonical = payload.get("canonical") or ctx.canonical
                    ctx.audit = payload.get("audit") or ctx.audit
                    saved_ag = persist_learned_agent_memories(ctx)
                    if saved_ag and isinstance(trace, dict):
                        trace["savedAgentMemories"] = saved_ag
            except Exception:
                pass

            try:
                img_list = [str(p) for p in (pkt.get("p2_paths") or pkt.get("raw_pages") or [])]
                rl_kw = {"bypass_cache": True} if job.force_deep else {}
                payload["agentRegions"] = locate_agent_regions(
                    img_list,
                    payload.get("canonical") or {},
                    audit=payload.get("audit") or {},
                    agent_notes=ctx.agent_notes,
                    qr_info=pkt["qr_info"] or {},
                    cache_dir=self.cache_dir,
                    audit_child_agents=audit_children,
                    engine_used=str(payload.get("engineUsed") or ""),
                    pipeline_trace=trace,
                    supplier_memory=payload.get("supplierMemory"),
                    document_index=pkt.get("document_index"),
                    **rl_kw,
                )
                for _reg in (payload.get("agentRegions") or []):
                    if isinstance(_reg, dict):
                        _rp_idx = int(_reg.get("pageIndex") or 0)
                        _reg["preprocessOrientationDeg"] = (
                            _page_prep_orients[_rp_idx]
                            if 0 <= _rp_idx < len(_page_prep_orients)
                            else 0
                        )
            except Exception as rl_ex:
                payload.setdefault("agentRegions", [])
                if isinstance(trace, dict):
                    trace.setdefault("agentWarnings", []).append(f"RegionLocator skipped: {type(rl_ex).__name__}: {rl_ex}")

            payload["elapsedSec"] = round(time.perf_counter() - float(pkt["started"]), 2)
            out_path = Path(job.output_path).resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = out_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, out_path)

            job.result_payload = payload
            self._release_bill_sem(pkt)
            self.tracker.transition(job.invoice_id, "DONE")
            self.bus.clear_invoice(job.invoice_id)
            job.done_event.set()
            with self._active_lock:
                self._pending_count = max(0, self._pending_count - 1)
                self._all_done_cond.notify_all()
        except Exception as ex:
            self._mark_job_failed(pkt, f"Stage5 FinalHandoff error: {ex}")

    def _run_handoff_stage(self) -> None:
        while True:
            pkt = self._q_handoff.get()
            if pkt is None:
                break
            self._handoff_pool.submit(self._handoff_one_job, pkt)


def detect_separate_invoices_across_pages(
    page_texts: Sequence[str],
    known_client_gstin: str = "",
    direction_hint: str = "Auto",
    known_client_name: str = "",
) -> Dict[str, Any]:
    """Detect when a multi-page submission actually contains 2+ separate standalone invoices.

    Prevents merging consecutive bills from the same supplier (e.g. Inv 66420 on 20-11-2026 and
    Inv 65420 on 17-11-2026) and allows AAH to automatically unlink them back into individual scans.
    Never triggers on genuine multi-page continuations that share invoice identity or carry page markers
    without distinct IRNs / seller GSTINs.
    """
    pages = [str(p or "").strip() for p in (page_texts or [])]
    if len(pages) < 2:
        return {"detected": False, "reasons": [], "summary": "", "pages": []}

    _re_irn = re.compile(r"(?:\bIRN\b[^0-9A-Za-z]{0,12})?([0-9a-fA-F]{64})\b")
    _re_page_m = re.compile(r"\bPage(?:\s*No\.?)?\s*[:\-]?\s*(\d{1,2})\s*(?:of|/)\s*(\d{1,2})\b", re.IGNORECASE)
    _re_cont = re.compile(r"\b(?:carry\s*forward|carried\s*forward|brought\s*forward|c/f|b/f|continued\s+(?:on|from)|to\s+be\s+continued|contd\.?)\b", re.IGNORECASE)
    _re_sl2 = re.compile(r"<tbody[^>]*>\s*<tr[^>]*>\s*<td[^>]*>\s*(\d{1,3})\s*\.?\s*</td>", re.IGNORECASE)

    def _norm_inv(s: str) -> str:
        return "".join(ch.upper() for ch in str(s or "") if ch.isalnum())

    def _norm_gstin(s: str) -> str:
        g = "".join(ch.upper() for ch in str(s or "") if ch.isalnum())
        return g if len(g) == 15 else ""

    page_infos: List[Dict[str, Any]] = []
    any_multi_page_marker = False
    for idx, pt in enumerate(pages, 1):
        if not pt:
            page_infos.append({"page": idx, "empty": True})
            continue
        try:
            pc = parse_document_text_to_canonical(
                pt,
                known_client_gstin=known_client_gstin,
                direction_hint=direction_hint,
                known_client_name=known_client_name,
            )
        except Exception:
            pc = {}
        inv_raw = str(pc.get("invoiceNumber") or "").strip()
        inv_norm = _norm_inv(inv_raw)
        inv_date = str(pc.get("invoiceDate") or "").strip()
        irn = str(pc.get("irn") or "").strip().lower()
        if len(irn) != 64:
            m_irn = _re_irn.search(pt)
            if m_irn:
                irn = m_irn.group(1).lower()
            else:
                irn = ""
        seller_gstin = _norm_gstin((pc.get("seller") or {}).get("gstin") or "")
        taxable = float(pc.get("taxableTotal") or 0.0)
        tax = (
            float(pc.get("cgstTotal") or 0.0)
            + float(pc.get("sgstTotal") or 0.0)
            + float(pc.get("igstTotal") or 0.0)
            + float(pc.get("cessTotal") or 0.0)
        )
        cn = abs(float(pc.get("creditNoteTotal") or 0.0))
        ptd = abs(float(pc.get("postTaxDiscountTotal") or 0.0))
        ro = float(pc.get("roundOff") or 0.0)
        total = float(pc.get("invoiceTotal") or 0.0)

        has_pm = False
        explicit_pages: set[int] = set()
        for m_pm in _re_page_m.finditer(pt):
            try:
                p_num, p_tot = int(m_pm.group(1)), int(m_pm.group(2))
                if 1 <= p_num <= max(1, p_tot):
                    explicit_pages.add(p_num)
                if p_tot > 1:
                    has_pm = True
            except Exception:
                pass
        if not has_pm and _re_cont.search(pt):
            has_pm = True
        first_sl = 0
        m_sl = _re_sl2.search(pt)
        if m_sl:
            try:
                first_sl = int(m_sl.group(1))
            except Exception:
                first_sl = 0
        if not has_pm and idx > 1 and 2 <= first_sl <= 500:
            has_pm = True
        if has_pm:
            any_multi_page_marker = True

        desc_keys: List[str] = []
        for r_item in (pc.get("rows") or []):
            if not isinstance(r_item, dict):
                continue
            d_clean = re.sub(r"[^A-Z0-9]", "", str(r_item.get("description") or "").upper())
            if len(d_clean) >= 6:
                desc_keys.append(d_clean[:24])

        standalone_balanced = (
            not has_pm
            and total > 0.0
            and taxable > 0.0
            and abs((taxable + tax - cn - ptd + ro) - total) <= 2.5
        )
        page_infos.append(
            {
                "page": idx,
                "invoiceNumber": inv_raw,
                "normInvoiceNumber": inv_norm,
                "invoiceDate": inv_date,
                "irn": irn,
                "sellerGstin": seller_gstin,
                "taxableTotal": round(taxable, 2),
                "invoiceTotal": round(total, 2),
                "hasMultiPageMarker": has_pm,
                "explicitPages": sorted(explicit_pages),
                "firstSl": first_sl,
                "rowCount": len(pc.get("rows") or []),
                "_descKeySet": set(desc_keys),
                "standaloneBalanced": standalone_balanced,
            }
        )

    reasons: List[str] = []
    for i in range(len(page_infos)):
        a = page_infos[i]
        if a.get("empty"):
            continue
        for j in range(i + 1, len(page_infos)):
            b = page_infos[j]
            if b.get("empty"):
                continue
            if len(a.get("irn") or "") == 64 and len(b.get("irn") or "") == 64 and a["irn"] != b["irn"]:
                reasons.append("distinct_irn")
            if a.get("sellerGstin") and b.get("sellerGstin") and a["sellerGstin"] != b["sellerGstin"]:
                reasons.append("distinct_seller_gstin")
            # Duplicate same-page photo detection (e.g. two photos of Page 1 of E89660 merged together, doubling all rows)
            sa_d = a.get("_descKeySet") or set()
            sb_d = b.get("_descKeySet") or set()
            min_d = min(len(sa_d), len(sb_d))
            desc_overlap = (len(sa_d & sb_d) / float(min_d)) if min_d > 0 else 0.0
            exp_a = set(a.get("explicitPages") or [])
            exp_b = set(b.get("explicitPages") or [])
            same_exp_page = bool(exp_a and exp_b and (exp_a & exp_b))
            distinct_exp_page = bool(exp_a and exp_b and not (exp_a & exp_b))
            if not distinct_exp_page:
                if min_d >= 3 and desc_overlap >= 0.65:
                    reasons.append("duplicate_same_page_rows")
                elif same_exp_page and ((min_d >= 2 and desc_overlap >= 0.40) or (a.get("firstSl") == 1 and b.get("firstSl") == 1 and min_d >= 2)):
                    reasons.append("duplicate_explicit_page_number")
            if not any_multi_page_marker:
                na, nb = a.get("normInvoiceNumber") or "", b.get("normInvoiceNumber") or ""
                if len(na) >= 2 and len(nb) >= 2 and na != nb:
                    da, db = a.get("invoiceDate") or "", b.get("invoiceDate") or ""
                    if da and db and da != db:
                        reasons.append("distinct_invoice_number_and_date")
                    if (
                        a.get("standaloneBalanced")
                        and b.get("standaloneBalanced")
                        and abs(float(a.get("invoiceTotal") or 0.0) - float(b.get("invoiceTotal") or 0.0)) > 1.0
                    ):
                        reasons.append("distinct_standalone_balanced_totals")

    for p in page_infos:
        p.pop("_descKeySet", None)

    uniq_reasons = sorted(set(reasons))
    if not uniq_reasons:
        return {"detected": False, "reasons": [], "summary": "", "pages": page_infos}

    parts: List[str] = []
    for p in page_infos:
        if p.get("empty"):
            continue
        inv_lbl = p.get("invoiceNumber") or "?"
        dt_lbl = p.get("invoiceDate") or "?"
        tot_lbl = f"{float(p.get('invoiceTotal') or 0.0):.2f}"
        parts.append(f"Page {p['page']} (Inv {inv_lbl}, {dt_lbl}, {tot_lbl})")
    summary = " and ".join(parts)
    return {
        "detected": True,
        "reasons": uniq_reasons,
        "summary": summary,
        "pages": page_infos,
    }


def run_batch_jobs(
    jobs: List[BatchJob],
    llama_server: Path,
    lighton_model: Path,
    lighton_mmproj: Path,
    paddlex_cache: Path,
    cache_dir: Path,
    threads: int = 8,
    progress_cb: Optional[Callable[[str, str, Dict[str, Any]], None]] = None,
    text_model: Optional[Path] = None,
    qwen_mmproj: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run 1..N invoices through the continuous ManagerAgent pipeline and exit cleanly when 0 remain."""
    mgr = ManagerAgent(
        llama_server=llama_server,
        lighton_model=lighton_model,
        lighton_mmproj=lighton_mmproj,
        paddlex_cache=paddlex_cache,
        cache_dir=cache_dir,
        threads=threads,
        progress_cb=progress_cb,
        text_model=text_model,
        qwen_mmproj=qwen_mmproj,
    )
    t0 = time.perf_counter()
    try:
        for job in jobs:
            mgr.submit(job)
        mgr.wait_all()
    finally:
        mgr.shutdown()
    return {
        "totalElapsedSec": round(time.perf_counter() - t0, 2),
        "llamaBootCount": mgr.llama_boot_count,
        "states": mgr.tracker.all_snapshots(),
    }


def serve_warm_daemon(
    manager: ManagerAgent,
    daemon_info_file: Path,
    idle_timeout_s: float = 1200.0,
) -> int:
    """Keep ManagerAgent + warm LightOnOCR-2-1B alive across C# ExtractionQueue calls and auto-exit when idle."""
    if manager.daemon_log_dir is None:
        manager.daemon_log_dir = manager.cache_dir / "logs"
    activity_lock = threading.Lock()
    last_activity = [time.monotonic()]
    last_work_progress = [time.monotonic()]
    active_escalations = [0]
    stop_event = threading.Event()
    last_periodic_prune = [time.monotonic()]

    def _refresh_wo_agent_regions(wo_dict: Dict[str, Any], memory_db: str = "") -> None:
        try:
            imgs = [
                str(p)
                for p in (wo_dict.get("preprocessedImages") or wo_dict.get("renderedPageImages") or [])
                if str(p).strip()
            ]
            if not imgs:
                return
            tr = wo_dict.get("agentPipelineTrace") if isinstance(wo_dict.get("agentPipelineTrace"), dict) else {}
            learned_lbls: List[Dict[str, Any]] = []
            if memory_db:
                try:
                    from ai_self_learning import load_learned_region_labels

                    sg_l = str(((wo_dict.get("canonical") or {}).get("seller") or {}).get("gstin") or "")
                    learned_lbls = load_learned_region_labels(memory_db, supplier_gstin=sg_l)
                except Exception:
                    learned_lbls = []
            wo_dict["agentRegions"] = locate_agent_regions(
                imgs,
                wo_dict.get("canonical") or {},
                audit=wo_dict.get("audit") or {},
                agent_notes=tr.get("agentNotes") if isinstance(tr, dict) else None,
                qr_info=wo_dict.get("qrInfo") or {},
                cache_dir=manager.cache_dir,
                audit_child_agents=tr.get("auditChildAgents") if isinstance(tr, dict) else None,
                engine_used=str(wo_dict.get("engineUsed") or ""),
                pipeline_trace=tr,
                supplier_memory=wo_dict.get("supplierMemory"),
                learned_region_labels=learned_lbls,
            )
            page_orients = wo_dict.get("pagePreprocessOrientations") or []
            for reg_item in (wo_dict.get("agentRegions") or []):
                if isinstance(reg_item, dict):
                    rp_idx = int(reg_item.get("pageIndex") or 0)
                    reg_item["preprocessOrientationDeg"] = (
                        int(page_orients[rp_idx])
                        if 0 <= rp_idx < len(page_orients)
                        else int(reg_item.get("preprocessOrientationDeg") or 0)
                    )
        except Exception:
            wo_dict.setdefault("agentRegions", [])

    def touch() -> None:
        with activity_lock:
            last_activity[0] = time.monotonic()

    def touch_work() -> None:
        now_t = time.monotonic()
        with activity_lock:
            last_activity[0] = now_t
            last_work_progress[0] = now_t
        manager.tracker.touch_progress()

    _prev_progress_cb = getattr(manager.tracker, "_progress_cb", None)

    def _chained_progress_cb(iid: str, st: str, snap: Dict[str, Any]) -> None:
        touch_work()
        if callable(_prev_progress_cb):
            _prev_progress_cb(iid, st, snap)

    manager.tracker._progress_cb = _chained_progress_cb

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/health":
                touch()
                body = json.dumps({
                    "status": "ready",
                    "prestagedReadyCount": manager.prestaged_ready_count(),
                    "pendingJobs": manager.pending_count(),
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/pool-status":
                touch()
                pool = get_remote_gpu_pool(manager.cache_dir)
                total_slots = sum(max(1, int(((n.get("health") or {}).get("ocrParallelSlots") or 1))) for n in pool)
                any_heavy = any(
                    str(((n.get("health") or {}).get("activeRole") or "")).strip().lower() in ("qwen", "bank_ocr")
                    or str(((n.get("health") or {}).get("targetRole") or "")).strip().lower() in ("qwen", "bank_ocr")
                    for n in pool
                )
                body = json.dumps({
                    "ok": True,
                    "onlineGpuCount": len(pool),
                    "totalOcrSlots": total_slots,
                    "anyGpuHeavy": any_heavy,
                    "prestagedReadyCount": manager.prestaged_ready_count(),
                    "pendingJobs": manager.pending_count(),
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
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith("/progress"):
                touch()
                inv_id = ""
                if "invoiceId=" in self.path:
                    inv_id = self.path.split("invoiceId=", 1)[1].split("&", 1)[0]
                snap = manager.tracker.snapshot(inv_id) if inv_id else {}
                with activity_lock:
                    local_idle = max(0.0, time.monotonic() - last_work_progress[0])
                work_idle_sec = round(min(local_idle, manager.tracker.work_idle_sec()), 2)
                body = json.dumps(
                    {
                        "stage": snap.get("stage", ""),
                        "stageElapsedSec": snap.get("stageElapsedSec", 0.0),
                        "activeAgents": snap.get("activeAgents", []),
                        "completedAgents": snap.get("completedAgents", []),
                        "dispatchedCategories": snap.get("dispatchedCategories", []),
                        "stageChildAgents": snap.get("stageChildAgents", {}),
                        "daemonWorkIdleSec": work_idle_sec,
                        "pendingJobs": manager.pending_count(),
                        "prestagedReadyCount": manager.prestaged_ready_count(),
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            touch()
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            if self.path == "/shutdown":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"stopping":true}')
                stop_event.set()
                return
            if self.path == "/prestage":
                touch_work()
                try:
                    req = json.loads(raw.decode("utf-8"))
                    in_paths = [Path(p) for p in (req.get("inputs") or []) if str(p or "").strip()]
                    w_dir = Path(req["workDir"])
                    inv_id = str(req.get("invoiceId") or f"PRE-{int(time.time()*1000)}")
                    bypass_c = bool(req.get("bypassOcrCache") or req.get("forceFreshOcr") or req.get("forceDeepRerun") or req.get("forceDeep"))
                    force_d = bool(req.get("forceDeepRerun") or req.get("forceDeep"))
                    cached_j = Path(req["cachedOcrJson"]) if req.get("cachedOcrJson") else None
                    fut_pre = manager._prestage_pool.submit(
                        manager.prestage_invoice,
                        inv_id,
                        in_paths,
                        w_dir,
                        bypass_ocr_cache=bypass_c,
                        force_deep=force_d,
                        cached_ocr_json=cached_j,
                    )
                    pres = fut_pre.result(timeout=300)
                    touch_work()
                    body = json.dumps(pres).encode("utf-8")
                    self.send_response(200 if pres.get("ok") else 503)
                except Exception as ex:
                    body = json.dumps({"ok": False, "prepared": False, "error": str(ex)}).encode("utf-8")
                    self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/escalate-qwen":
                with activity_lock:
                    active_escalations[0] += 1
                    last_activity[0] = time.monotonic()
                t_esc0 = time.perf_counter()
                try:
                    req = json.loads(raw.decode("utf-8"))
                    out_p = Path(req["workerOutput"])
                    wo = json.loads(out_p.read_text(encoding="utf-8"))
                    q_model = Path(req["qwenModel"])
                    q_mm = Path(req["qwenMmproj"])
                    w_dir = Path(req["workDir"])
                    mem_db_esc = str(req.get("memoryDb") or "")
                    manager._run_text_or_remote(
                        q_model,
                        w_dir / "logs",
                        lambda srv_vis: apply_qwen_escalation_to_worker_payload(
                            wo,
                            llama_server=manager.llama_server,
                            qwen_model=q_model,
                            qwen_mmproj=q_mm,
                            work_dir=w_dir,
                            client_gstin=str(req.get("clientGstin") or ""),
                            client_name=str(req.get("clientName") or ""),
                            financial_year=str(req.get("financialYear") or ""),
                            client_additional_gstins=str(req.get("clientAdditionalGstins") or ""),
                            direction=str(req.get("direction") or "Auto"),
                            memory_db=mem_db_esc,
                            threads=manager.threads,
                            server_session=srv_vis,
                        ),
                        mmproj_path=q_mm,
                    )
                    _refresh_wo_agent_regions(wo, memory_db=mem_db_esc)
                    wo["elapsedSec"] = round(
                        float(wo.get("elapsedSec") or 0.0)
                        + (time.perf_counter() - t_esc0)
                        + float(req.get("waitOffsetSec") or 0.0),
                        2,
                    )
                    tmp_out = out_p.with_suffix(".json.tmp")
                    tmp_out.parent.mkdir(parents=True, exist_ok=True)
                    tmp_out.write_text(json.dumps(wo, indent=2, ensure_ascii=False), encoding="utf-8")
                    os.replace(tmp_out, out_p)
                    body = json.dumps({"ok": True, "engineUsed": wo["engineUsed"], "balanced": bool((wo["audit"] or {}).get("fully_balanced"))}).encode("utf-8")
                    self.send_response(200)
                except Exception as ex:
                    body = json.dumps({"ok": False, "error": str(ex)}).encode("utf-8")
                    self.send_response(500)
                finally:
                    with activity_lock:
                        active_escalations[0] = max(0, active_escalations[0] - 1)
                        last_activity[0] = time.monotonic()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/cross-verify":
                with activity_lock:
                    active_escalations[0] += 1
                    last_activity[0] = time.monotonic()
                t_xv0 = time.perf_counter()
                try:
                    req = json.loads(raw.decode("utf-8"))
                    out_p = Path(req["workerOutput"])
                    wo = json.loads(out_p.read_text(encoding="utf-8"))
                    t_model = Path(req["textModel"])
                    mm_p = Path(req["mmprojPath"]) if req.get("mmprojPath") else manager.qwen_mmproj
                    w_dir = Path(req["workDir"])
                    mem_db_xv = str(req.get("memoryDb") or "")
                    manager._run_text_or_remote(
                        t_model,
                        w_dir / "logs",
                        lambda srv_txt: apply_two_stage_cross_verify_to_worker_payload(
                            wo,
                            llama_server=manager.llama_server,
                            text_model=t_model,
                            work_dir=w_dir,
                            client_gstin=str(req.get("clientGstin") or ""),
                            client_name=str(req.get("clientName") or ""),
                            financial_year=str(req.get("financialYear") or ""),
                            client_additional_gstins=str(req.get("clientAdditionalGstins") or ""),
                            direction=str(req.get("direction") or "Auto"),
                            memory_db=mem_db_xv,
                            threads=manager.threads,
                            server_session=srv_txt,
                            mmproj_path=mm_p,
                        ),
                        mmproj_path=mm_p,
                    )
                    _refresh_wo_agent_regions(wo, memory_db=mem_db_xv)
                    wo["elapsedSec"] = round(float(wo.get("elapsedSec") or 0.0) + (time.perf_counter() - t_xv0), 2)
                    tmp_out = out_p.with_suffix(".json.tmp")
                    tmp_out.parent.mkdir(parents=True, exist_ok=True)
                    tmp_out.write_text(json.dumps(wo, indent=2, ensure_ascii=False), encoding="utf-8")
                    os.replace(tmp_out, out_p)
                    xv_meta = (wo.get("audit") or {}).get("two_stage_verification") or {}
                    body = json.dumps(
                        {
                            "ok": True,
                            "engineUsed": wo.get("engineUsed", ""),
                            "balanced": bool((wo.get("audit") or {}).get("fully_balanced")),
                            "agreed": bool(xv_meta.get("agreed", True)),
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                except Exception as ex:
                    body = json.dumps({"ok": False, "error": str(ex)}).encode("utf-8")
                    self.send_response(500)
                finally:
                    with activity_lock:
                        active_escalations[0] = max(0, active_escalations[0] - 1)
                        last_activity[0] = time.monotonic()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/stage25-text-ai":
                with activity_lock:
                    active_escalations[0] += 1
                    last_activity[0] = time.monotonic()
                t_tx0 = time.perf_counter()
                try:
                    req = json.loads(raw.decode("utf-8"))
                    out_p = Path(req["workerOutput"])
                    wo = json.loads(out_p.read_text(encoding="utf-8"))
                    t_model = Path(req["textModel"])
                    mm_p = Path(req["mmprojPath"]) if req.get("mmprojPath") else manager.qwen_mmproj
                    w_dir = Path(req["workDir"])
                    res = manager._run_text_or_remote(
                        t_model,
                        w_dir / "logs",
                        lambda srv_txt: apply_text_ai_repair_to_worker_payload(
                            wo,
                            llama_server=manager.llama_server,
                            text_model=t_model,
                            work_dir=w_dir,
                            client_gstin=str(req.get("clientGstin") or ""),
                            direction=str(req.get("direction") or "Auto"),
                            memory_db=str(req.get("memoryDb") or ""),
                            threads=manager.threads,
                            server_session=srv_txt,
                            mmproj_path=mm_p,
                        ),
                        mmproj_path=mm_p,
                    )
                    if res.get("fullyBalanced") or res.get("improved") or not res.get("skipped"):
                        wo["elapsedSec"] = round(float(wo.get("elapsedSec") or 0.0) + (time.perf_counter() - t_tx0), 2)
                        tmp_out = out_p.with_suffix(".json.tmp")
                        tmp_out.parent.mkdir(parents=True, exist_ok=True)
                        tmp_out.write_text(json.dumps(wo, indent=2, ensure_ascii=False), encoding="utf-8")
                        os.replace(tmp_out, out_p)
                    body = json.dumps(
                        {
                            "ok": True,
                            "fullyBalanced": bool(res.get("fullyBalanced")),
                            "improved": bool(res.get("improved")),
                            "skipped": bool(res.get("skipped")),
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                except Exception as ex:
                    body = json.dumps({"ok": False, "error": str(ex)}).encode("utf-8")
                    self.send_response(500)
                finally:
                    with activity_lock:
                        active_escalations[0] = max(0, active_escalations[0] - 1)
                        last_activity[0] = time.monotonic()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path != "/extract":
                self.send_response(404)
                self.end_headers()
                return
            try:
                req = json.loads(raw.decode("utf-8"))
                job = BatchJob(
                    invoice_id=str(req.get("invoiceId") or f"JOB-{int(time.time()*1000)}"),
                    input_paths=[Path(p) for p in req["inputs"]],
                    output_path=Path(req["output"]),
                    work_dir=Path(req["workDir"]),
                    mode=str(req.get("mode") or "auto"),
                    client_gstin=str(req.get("clientGstin") or ""),
                    client_name=str(req.get("clientName") or ""),
                    client_additional_gstins=str(req.get("clientAdditionalGstins") or ""),
                    financial_year=str(req.get("financialYear") or ""),
                    direction=str(req.get("direction") or "Auto"),
                    memory_db=Path(req["memoryDb"]) if req.get("memoryDb") else None,
                    cached_ocr_json=Path(req["cachedOcrJson"]) if req.get("cachedOcrJson") else None,
                    bypass_ocr_cache=bool(req.get("bypassOcrCache") or req.get("forceFreshOcr") or req.get("forceDeepRerun") or req.get("forceDeep")),
                    force_deep=bool(req.get("forceDeepRerun") or req.get("forceDeep")),
                    text_model=Path(req["textModel"]) if req.get("textModel") else manager.default_text_model,
                    qwen_mmproj=Path(req["mmprojPath"]) if req.get("mmprojPath") else manager.qwen_mmproj,
                )
                manager.submit(job)
                job.done_event.wait(timeout=1800)
                touch()
                if job.error or not job.result_payload:
                    body = json.dumps({"ok": False, "error": job.error or "timeout"}).encode("utf-8")
                    self.send_response(500)
                else:
                    body = json.dumps(
                        {"ok": True, "elapsedSec": job.result_payload.get("elapsedSec", 0.0), "engineUsed": job.result_payload.get("engineUsed", "")}
                    ).encode("utf-8")
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as ex:
                body = json.dumps({"ok": False, "error": str(ex)}).encode("utf-8")
                self.send_response(500)
                self.end_headers()
                self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    daemon_info_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_info = daemon_info_file.with_suffix(".tmp")
    tmp_info.write_text(json.dumps({"port": port, "pid": os.getpid()}), encoding="utf-8")
    os.replace(tmp_info, daemon_info_file)

    srv.timeout = 1.0

    def _bg_prewarm_cpu_models() -> None:
        if os.environ.get("AAH_IVC_SKIP_BG_PREWARM") == "1":
            return
        if stop_event.wait(0.25) or manager._stopped:
            return
        try:
            configure_isolated_paddlex(manager.paddlex_cache)
            from region_locator import _get_rapid_ocr

            _get_rapid_ocr()
            if (
                not stop_event.is_set()
                and not manager._stopped
                and os.environ.get("AAH_IVC_SKIP_PADDLEX") != "1"
            ):
                from preprocess import prewarm_paddlex_models

                if not stop_event.is_set() and not manager._stopped:
                    prewarm_paddlex_models(manager.paddlex_cache)
        except Exception:
            pass

    threading.Thread(target=_bg_prewarm_cpu_models, daemon=True, name="ivc-bg-cpu-prewarm").start()

    try:
        while not stop_event.is_set():
            srv.handle_request()
            with activity_lock:
                idle_for = time.monotonic() - last_activity[0]
                esc_active = active_escalations[0]
            if idle_for >= 45.0 and manager._pending_count == 0 and esc_active == 0:
                manager._close_ocr_session()
                manager._close_text_session()
                with manager._prestage_lock:
                    manager._prune_prestaged_bundles_locked()
                if (time.monotonic() - last_periodic_prune[0]) >= 3600.0:
                    last_periodic_prune[0] = time.monotonic()
                    try:
                        prune_invoicevision_caches(manager.cache_dir)
                    except Exception:
                        pass
            if idle_for >= idle_timeout_s and manager._pending_count == 0 and esc_active == 0:
                break
    finally:
        try:
            daemon_info_file.unlink(missing_ok=True)
        except Exception:
            pass
        srv.server_close()
        manager.shutdown()
    return 0
