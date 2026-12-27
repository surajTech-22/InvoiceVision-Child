#!/usr/bin/env python3
"""InvoiceVisionChild v2 production OCR & GST verification worker.

Runs isolated locally via:
1) Multi-pass NIC e-Invoice QR decoder (ignoring UPI QR codes)
2) P2 preprocessing (PP-LCNet_x1_0_doc_ori orientation + safe crop + UVDoc dewarp + LAB)
3) Primary LightOnOCR-2-1B (Q8_0 GGUF via llama-server.exe)
4) Deterministic GST HTML/Markdown/OTSL parser + Mod-36 GSTIN & arithmetic audit
5) Math-gated escalation to Qwen3-VL-4B + consensus merge when primary fails math/GSTIN checks
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

LIGHTON_PROMPT = "Extract all text and tables from this invoice accurately."


def cleanup_stale_temp_work_dirs(
    max_age_sec: float = 7200.0,
    temp_root: Optional[Path] = None,
) -> int:
    """Remove abandoned temporary %TEMP%\\iv_work_* directories older than 2 hours."""
    root = Path(temp_root) if temp_root is not None else Path(tempfile.gettempdir())
    if not root.is_dir():
        return 0
    cutoff = time.time() - max(0.0, float(max_age_sec))
    removed = 0
    try:
        for entry in root.iterdir():
            if not entry.is_dir():
                continue
            name = entry.name
            if not (name.startswith("iv_work_") or name.startswith("aah_ivc2_")):
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    shutil.rmtree(entry, ignore_errors=True)
                    if not entry.exists():
                        removed += 1
            except OSError:
                continue
    except OSError:
        return removed
    return removed


def emit_progress(enabled: bool, pct: int, message: str) -> None:
    if enabled:
        print(f"PROGRESS|{pct}|{message}", flush=True)


def resolve_default_paths() -> Dict[str, Path]:
    app_root = SCRIPT_DIR.parent
    runtime_candidates = [
        app_root / "Runtime",
        Path(r"C:\AccountingAutomationHub\InvoiceVisionChild\Runtime"),
        Path(r"C:\Users\welcome\.gemini\antigravity\scratch\InvoiceOcrLab"),
    ]
    llama_server: Optional[Path] = None
    models_dir: Optional[Path] = None
    paddlex_dir: Optional[Path] = None

    for root in runtime_candidates:
        if not root.exists():
            continue
        ls1 = root / "llama_bin" / "llama-server.exe"
        if llama_server is None and ls1.is_file():
            llama_server = ls1
        m1 = root / "models"
        if models_dir is None and (m1 / "lightonocr-2-1b").is_dir():
            models_dir = m1
        p1 = root / "cache"
        p2 = root / "paddlex"
        if paddlex_dir is None and p2.is_dir():
            paddlex_dir = root
        elif paddlex_dir is None and p1.is_dir():
            paddlex_dir = p1

    m_root = models_dir or (app_root / "Runtime" / "models")
    qwen_vl_4b = m_root / "qwen3-vl-4b" / "Qwen3VL-4B-Instruct-Q4_K_M.gguf"
    qwen_17b = m_root / "qwen3-1.7b" / "Qwen3-1.7B-Q4_K_M.gguf"
    return {
        "llama_server": llama_server or (app_root / "Runtime" / "llama_bin" / "llama-server.exe"),
        "lighton_model": m_root / "lightonocr-2-1b" / "LightOnOCR-2-1B-Q8_0.gguf",
        "lighton_mmproj": m_root / "lightonocr-2-1b" / "mmproj-LightOnOCR-2-1B-f16.gguf",
        "qwen_text_model": qwen_vl_4b if qwen_vl_4b.is_file() else qwen_17b,
        "qwen_model": qwen_vl_4b,
        "qwen_mmproj": m_root / "qwen3-vl-4b" / "mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf",
        "paddlex_cache": paddlex_dir or (app_root / "Runtime"),
    }


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def run_extraction(args: argparse.Namespace) -> Dict[str, Any]:
    from gst_math import audit_invoice_math
    from gst_parser import parse_document_text_to_canonical
    from hybrid_merger import (
        LlamaServerSession,
        RemoteLlamaSession,
        escalate_with_qwen,
        get_remote_gpu_config,
        img_to_data_url,
        should_attempt_stage25_text_ai,
    )
    from preprocess import configure_isolated_paddlex, preprocess_pages_p2, render_input_to_images
    from qr_decode import decode_qr_from_image
    from supplier_memory import apply_supplier_memory

    t_start = time.perf_counter()
    defaults = resolve_default_paths()

    llama_server = Path(args.llama_server or defaults["llama_server"])
    lighton_model = Path(args.lighton_model or defaults["lighton_model"])
    lighton_mmproj = Path(args.lighton_mmproj or defaults["lighton_mmproj"])
    qwen_text_model = Path(getattr(args, "qwen_text_model", "") or defaults["qwen_text_model"])
    qwen_model = Path(args.qwen_model or defaults["qwen_model"])
    qwen_mmproj = Path(args.qwen_mmproj or defaults["qwen_mmproj"])
    paddlex_root = Path(args.paddlex_cache or defaults["paddlex_cache"])

    if not llama_server.is_file():
        raise FileNotFoundError(f"llama-server.exe missing: {llama_server}")
    if not lighton_model.is_file() or not lighton_mmproj.is_file():
        raise FileNotFoundError(f"LightOnOCR-2-1B model missing: {lighton_model}")

    input_paths = [Path(p).resolve() for p in args.input]
    for p in input_paths:
        if not p.is_file():
            raise FileNotFoundError(f"Source file not found: {p}")

    work_dir = Path(args.work_dir).resolve() if args.work_dir else Path(tempfile.mkdtemp(prefix="iv_work_"))
    work_dir.mkdir(parents=True, exist_ok=True)
    log_dir = work_dir / "logs"

    if getattr(args, "cached_ocr_json", None):
        cached_path = Path(args.cached_ocr_json)
        if cached_path.is_file():
            try:
                cached_pages = json.loads(cached_path.read_text(encoding="utf-8-sig"))
                if isinstance(cached_pages, list) and len(cached_pages) == len(input_paths) and all(isinstance(x, str) and x.strip() for x in cached_pages):
                    emit_progress(args.progress, 60, f"Stitching {len(cached_pages)} cached OCR page(s)...")
                    qr_fast = decode_qr_from_image(str(input_paths[0]), [str(p) for p in input_paths[1:]])
                    combined_cached = "\n\n<!-- PAGE BREAK -->\n\n".join(x.strip() for x in cached_pages)
                    fast_canon = parse_document_text_to_canonical(
                        combined_cached,
                        qr_einvoice=qr_fast.get("einvoice"),
                        known_client_gstin=args.client_gstin,
                        direction_hint=args.direction,
                        qr_upi_meta=qr_fast.get("upi_meta"),
                        memory_db=getattr(args, "memory_db", "") or "",
                    )
                    fast_mem = apply_supplier_memory(fast_canon, getattr(args, "memory_db", "") or "", client_gstin=args.client_gstin)
                    fast_audit = fast_canon.get("_audit") or audit_invoice_math(fast_canon)
                    if fast_canon and (fast_canon.get("rows") or fast_canon.get("invoiceNumber") or fast_canon.get("invoiceTotal")):
                        emit_progress(args.progress, 96, "Cached multi-page stitch complete (no re-OCR).")
                        fast_canon.pop("_audit", None)
                        return {
                            "schema": "AAH-INVOICEVISION-WORKER-V1",
                            "engineUsed": "LightOnOCR-2-1B-P2 (Instant Multi-Page Stitch)",
                            "elapsedSec": round(time.perf_counter() - t_start, 2),
                            "preprocessing": [],
                            "preprocessedImages": [str(p) for p in input_paths],
                            "renderedPageImages": [str(p) for p in input_paths],
                            "qrInfo": qr_fast,
                            "sourceFiles": [{"path": str(p), "sha256": sha256_file(p), "fileBytes": p.stat().st_size} for p in input_paths],
                            "canonical": fast_canon,
                            "audit": fast_audit,
                            "supplierMemory": fast_mem,
                            "rawOcrText": combined_cached,
                            "rawTablesHtml": list(fast_canon.pop("rawTablesHtml", []) or []),
                        }
            except Exception:
                pass

    # Isolate PaddleX home BEFORE importing paddlex inside preprocess.py
    configure_isolated_paddlex(paddlex_root if (paddlex_root / "paddlex").is_dir() else paddlex_root.parent)
    if (paddlex_root / "official_models").is_dir():
        os.environ["PADDLE_PDX_CACHE_HOME"] = str(paddlex_root)
    elif (paddlex_root / "paddlex").is_dir():
        os.environ["PADDLE_PDX_CACHE_HOME"] = str(paddlex_root / "paddlex")

    emit_progress(args.progress, 5, "Checking QR code & rendering input pages...")
    raw_pages = render_input_to_images(input_paths, work_dir / "pages")
    if not raw_pages:
        raise RuntimeError("No image or PDF pages rendered.")

    qr_info = decode_qr_from_image(str(raw_pages[0]), [str(p) for p in raw_pages[1:]])
    qr_einv = qr_info.get("einvoice")
    qr_upi_meta = qr_info.get("upi_meta")

    emit_progress(args.progress, 15, f"Preprocessing {len(raw_pages)} page(s) (orientation + dewarp)...")
    prep_records = preprocess_pages_p2(
        raw_pages,
        work_dir,
        paddlex_cache_dir=Path(os.environ["PADDLE_PDX_CACHE_HOME"]),
        max_side=1536,
        progress_cb=lambda msg: emit_progress(args.progress, 22, msg),
    )
    p2_paths = [Path(str(r["p2_path"])) for r in prep_records]

    mode = (args.mode or "auto").strip().lower()
    raw_texts_lighton: List[str] = []
    canon_lighton: Optional[Dict[str, Any]] = None
    canon_qwen: Optional[Dict[str, Any]] = None
    engine_used = "LightOnOCR-2-1B-P2"

    memory_db = getattr(args, "memory_db", "") or ""
    memory_meta: Dict[str, Any] = {
        "profileFound": False,
        "gstin": "",
        "canonicalName": "",
        "confirmedCount": 0,
        "preferredDirection": "",
        "preferredRecognitionMode": "",
        "appliedRules": [],
    }
    if mode != "qwen":
        emit_progress(args.progress, 32, f"Running LightOnOCR-2-1B on {len(p2_paths)} preprocessed page(s)...")
        rcfg_ocr = get_remote_gpu_config()
        ocr_ctx = (
            RemoteLlamaSession(str(rcfg_ocr["url"]), role="ocr", api_key=str(rcfg_ocr.get("apiKey") or ""))
            if rcfg_ocr
            else LlamaServerSession(str(llama_server), str(lighton_model), str(lighton_mmproj), log_dir, threads=args.threads, repeat_penalty=1.0)
        )
        with ocr_ctx as srv:
            for idx, p2_img in enumerate(p2_paths, 1):
                emit_progress(args.progress, 35 + int(25 * idx / len(p2_paths)), f"LightOnOCR-2-1B reading page {idx}/{len(p2_paths)}...")
                txt = srv.chat_image(img_to_data_url(str(p2_img)), LIGHTON_PROMPT, max_tokens=4096, timeout_s=600)
                raw_texts_lighton.append(txt)

        combined_lighton = "\n\n<!-- PAGE BREAK -->\n\n".join(raw_texts_lighton)
        canon_lighton = parse_document_text_to_canonical(
            combined_lighton,
            qr_einvoice=qr_einv,
            known_client_gstin=args.client_gstin,
            direction_hint=args.direction,
            qr_upi_meta=qr_upi_meta,
            memory_db=memory_db,
        )
        memory_meta = apply_supplier_memory(canon_lighton, memory_db, client_gstin=args.client_gstin)
        final_canon = canon_lighton
        final_raw = combined_lighton
    else:
        combined_lighton = ""
        final_canon = {}
        final_raw = ""

    def _is_partial_continuation_scan(raw_txt: str, canon_obj: Optional[Dict[str, Any]], aud_obj: Dict[str, Any], pg_cnt: int) -> bool:
        if pg_cnt > 1 or not canon_obj:
            return False
        if aud_obj.get("bad_rows"):
            return False
        if re.search(r"\bpage\s*[2-9]\s*(?:of|/)\s*[2-9]\b", raw_txt, re.IGNORECASE) and (
            aud_obj.get("row_count", 0) == 0 or not aud_obj.get("fully_balanced")
        ):
            return True
        if aud_obj.get("row_count", 0) <= 0:
            return bool(
                re.search(r"\bpage\s*1\s*(?:of|/)\s*[2-9]\b", raw_txt, re.IGNORECASE)
                and float(canon_obj.get("invoiceTotal") or 0.0) <= 0.0
            )
        inv_tot_v = float(canon_obj.get("invoiceTotal") or 0.0)
        tx_tax_v = float(canon_obj.get("taxableTotal") or 0.0) + float(canon_obj.get("cgstTotal") or 0.0) + float(canon_obj.get("sgstTotal") or 0.0) + float(canon_obj.get("igstTotal") or 0.0)
        blk_s = " ".join(str(b).lower() for b in (aud_obj.get("blocking_issues") or []))
        if inv_tot_v <= 0.0 and re.search(r"\b(?:cont\.?\s*page\s*\d+|page\s*1\s*(?:of|/)\s*[2-9]|carry\s*forward|carried\s*forward|to\s+be\s+continued)\b", raw_txt, re.IGNORECASE):
            return True
        if "printed grand total was not found" in blk_s and re.search(r"\b(?:cont\.?\s*page\s*\d+|page\s*1\s*(?:of|/)\s*[2-9]|carry\s*forward|carried\s*forward|to\s+be\s+continued)\b", raw_txt, re.IGNORECASE):
            return True
        if inv_tot_v > tx_tax_v + 1.0:
            if re.search(r"\bpage\s*[2-9]\s*(?:of|/)\s*[2-9]\b", raw_txt, re.IGNORECASE):
                return True
            # Detect continuation Page 2+ whose item table starts at Sl.No >= 2 (e.g. row 9 of INV 11874)
            m_first_row = re.search(r"<tbody>\s*<tr>\s*<td[^>]*>\s*(\d{1,3})\s*\.?\s*</td>", raw_txt, re.IGNORECASE)
            if m_first_row and int(m_first_row.group(1)) >= 2 and inv_tot_v > max(100.0, tx_tax_v * 1.5):
                return True
        return False

    need_escalation = False
    is_partial_continuation = (
        canon_lighton is not None
        and bool(canon_lighton.get("invoiceNumber"))
        and bool((canon_lighton.get("_audit") or {}).get("seller_gstin_valid"))
        and _is_partial_continuation_scan(combined_lighton, canon_lighton, canon_lighton.get("_audit") or {}, len(p2_paths))
    )
    if is_partial_continuation:
        engine_used = "LightOnOCR-2-1B-P2 (Partial Page)"
    elif mode == "qwen":
        need_escalation = True
    elif mode in ("auto", "hybrid") and canon_lighton is not None:
        audit = canon_lighton.get("_audit") or {}
        if (
            not audit.get("fully_balanced")
            or audit.get("row_count", 0) == 0
            or not audit.get("seller_gstin_valid")
            or not audit.get("buyer_gstin_valid")
            or bool(audit.get("missing_invoice_date"))
        ):
            need_escalation = True

    if need_escalation and canon_lighton is not None and combined_lighton.strip():
        try:
            from hybrid_merger import apply_table_helper_to_worker_payload, should_attempt_table_helper

            base_aud = canon_lighton.get("_audit") or audit_invoice_math(
                canon_lighton,
                raw_text=combined_lighton,
                qr_einvoice=qr_einv,
                known_client_gstin=args.client_gstin,
                direction_hint=args.direction,
            )
            if mode in ("auto", "hybrid") and should_attempt_table_helper(base_aud, combined_lighton, canon_lighton):
                emit_progress(args.progress, 60, "Running GLM-OCR Table Helper on unbalanced table...")
                th_wo = {
                    "engineUsed": engine_used,
                    "preprocessedImages": [str(p) for p in p2_paths],
                    "qrInfo": qr_info,
                    "canonical": canon_lighton,
                    "audit": base_aud,
                    "supplierMemory": memory_meta,
                    "rawOcrText": combined_lighton,
                }
                th_res = apply_table_helper_to_worker_payload(
                    th_wo,
                    llama_server=llama_server,
                    work_dir=work_dir,
                    client_gstin=args.client_gstin,
                    direction=args.direction,
                    memory_db=memory_db,
                    threads=args.threads,
                )
                if th_res.get("improved"):
                    combined_lighton = str(th_wo["rawOcrText"])
                    final_raw = combined_lighton
                    canon_lighton = th_wo["canonical"]
                    canon_lighton["_audit"] = th_wo["audit"]
                    final_canon = canon_lighton
                    engine_used = str(th_wo["engineUsed"])
                    memory_meta = th_wo.get("supplierMemory") or memory_meta
                    th_aud = th_wo["audit"]
                    need_escalation = bool(
                        not th_aud.get("fully_balanced")
                        or int(th_aud.get("row_count") or 0) == 0
                        or not th_aud.get("seller_gstin_valid")
                        or not th_aud.get("buyer_gstin_valid")
                        or bool(th_aud.get("missing_invoice_date"))
                    )
        except Exception as th_ex:
            emit_progress(args.progress, 61, f"Table Helper note ({type(th_ex).__name__}); continuing...")

    if canon_lighton is not None and combined_lighton.strip() and mode in ("auto", "hybrid") and not is_partial_continuation:
        try:
            from hybrid_merger import apply_targeted_region_reocr_to_worker_payload, classify_disagreement_regions

            reg_aud = canon_lighton.get("_audit") or audit_invoice_math(
                canon_lighton,
                raw_text=combined_lighton,
                qr_einvoice=qr_einv,
                known_client_gstin=args.client_gstin,
                direction_hint=args.direction,
            )
            reg_flags = classify_disagreement_regions(reg_aud, canon_lighton, combined_lighton)
            q_vis_m = qwen_model if qwen_model.is_file() else qwen_text_model
            q_vis_mm = qwen_mmproj if qwen_mmproj.is_file() else None
            if (reg_flags.get("header") or reg_flags.get("footer")) and (q_vis_m.is_file() or get_remote_gpu_config()):
                emit_progress(args.progress, 61, "Re-reading cropped disagreeing header/footer region...")
                reg_wo = {
                    "engineUsed": engine_used,
                    "preprocessedImages": [str(p) for p in p2_paths],
                    "qrInfo": qr_info,
                    "canonical": canon_lighton,
                    "audit": reg_aud,
                    "supplierMemory": memory_meta,
                    "rawOcrText": combined_lighton,
                }
                reg_res = apply_targeted_region_reocr_to_worker_payload(
                    reg_wo,
                    llama_server=llama_server,
                    qwen_model=q_vis_m,
                    qwen_mmproj=q_vis_mm,
                    work_dir=work_dir,
                    client_gstin=args.client_gstin,
                    direction=args.direction,
                    memory_db=memory_db,
                    threads=args.threads,
                )
                if reg_res.get("improved"):
                    combined_lighton = str(reg_wo["rawOcrText"])
                    final_raw = combined_lighton
                    canon_lighton = reg_wo["canonical"]
                    canon_lighton["_audit"] = reg_wo["audit"]
                    final_canon = canon_lighton
                    engine_used = str(reg_wo["engineUsed"])
                    memory_meta = reg_wo.get("supplierMemory") or memory_meta
                    r_aud = reg_wo["audit"]
                    need_escalation = bool(
                        not r_aud.get("fully_balanced")
                        or int(r_aud.get("row_count") or 0) == 0
                        or not r_aud.get("seller_gstin_valid")
                        or not r_aud.get("buyer_gstin_valid")
                        or bool(r_aud.get("missing_invoice_date"))
                    )
        except Exception as reg_ex:
            emit_progress(args.progress, 61, f"Region Re-OCR note ({type(reg_ex).__name__}); continuing...")

    if need_escalation and canon_lighton is not None and combined_lighton.strip():
        text_ai_model = qwen_text_model if qwen_text_model.is_file() else qwen_model
        if text_ai_model.is_file() and should_attempt_stage25_text_ai(canon_lighton.get("_audit") or {}, combined_lighton, canon_lighton):
            emit_progress(args.progress, 62, "Stage 2.5 Text AI analyzing HTML structure & layout memory...")
            try:
                from hybrid_merger import analyze_html_with_text_ai

                txt_res = analyze_html_with_text_ai(
                    llama_server=llama_server,
                    text_model=text_ai_model,
                    raw_html=combined_lighton,
                    base_canon=canon_lighton,
                    audit=canon_lighton.get("_audit") or {},
                    work_dir=work_dir,
                    qr_info=qr_info,
                    client_gstin=args.client_gstin,
                    direction=args.direction,
                    memory_db=memory_db,
                    threads=args.threads,
                )
                if txt_res.get("fullyBalanced") or txt_res.get("improved"):
                    canon_lighton = txt_res["canonical"]
                    canon_lighton["_audit"] = txt_res["audit"]
                    final_canon = canon_lighton
                    engine_used = txt_res["engineUsed"]
                    memory_meta = txt_res["supplierMemory"]
                    if txt_res.get("fullyBalanced"):
                        need_escalation = False
            except Exception as txt_ex:
                emit_progress(args.progress, 64, f"Text AI note ({type(txt_ex).__name__}); continuing...")

    if need_escalation and qwen_model.is_file() and qwen_mmproj.is_file():
        emit_progress(args.progress, 65, "Escalating math/GSTIN verification to Qwen3-VL-4B...")
        try:
            esc = escalate_with_qwen(
                llama_server=llama_server,
                qwen_model=qwen_model,
                qwen_mmproj=qwen_mmproj,
                p2_paths=p2_paths,
                work_dir=work_dir,
                qr_info=qr_info,
                canon_lighton=canon_lighton,
                combined_lighton=combined_lighton,
                client_gstin=args.client_gstin,
                direction=args.direction,
                memory_db=memory_db,
                threads=args.threads,
                progress_cb=(lambda pct, msg: emit_progress(args.progress, pct, msg)),
            )
            final_canon = esc["canonical"]
            engine_used = esc["engineUsed"]
            final_raw = esc["rawOcrText"]
            memory_meta = esc["supplierMemory"]
        except Exception as esc_ex:
            if canon_lighton is None:
                raise
            emit_progress(args.progress, 94, f"Qwen3-VL-4B fallback skipped ({type(esc_ex).__name__}); keeping LightOnOCR-2-1B output.")
            final_raw = combined_lighton + f"\n\n[Escalation note: {esc_ex}]"

    emit_progress(args.progress, 95, "Finalizing GST math audit & canonical JSON...")
    elapsed = round(time.perf_counter() - t_start, 2)
    audit = final_canon.pop("_audit", None) or audit_invoice_math(final_canon, raw_text=final_raw, qr_einvoice=qr_einv)

    payload = {
        "schema": "AAH-INVOICEVISION-WORKER-V1",
        "engineUsed": engine_used,
        "elapsedSec": elapsed,
        "preprocessing": prep_records,
        "preprocessedImages": [str(p) for p in p2_paths],
        "renderedPageImages": [str(p) for p in raw_pages],
        "qrInfo": qr_info,
        "sourceFiles": [{"path": str(p), "sha256": sha256_file(p), "fileBytes": p.stat().st_size} for p in input_paths],
        "canonical": final_canon,
        "audit": audit,
        "supplierMemory": memory_meta,
        "rawOcrText": final_raw,
        "rawTablesHtml": list(final_canon.pop("rawTablesHtml", []) or []),
        "agentPipelineTrace": {},
    }

    if not is_partial_continuation and (mode == "qwen" or bool(audit.get("needs_ai_crosscheck"))):
        two_stg = (audit.get("two_stage_verification") or {}) if isinstance(audit, dict) else {}
        if not two_stg.get("stage2AiCrossChecked"):
            x_model = qwen_text_model if qwen_text_model.is_file() else qwen_model
            if x_model.is_file() and str(final_raw or "").strip():
                try:
                    from hybrid_merger import apply_two_stage_cross_verify_to_worker_payload

                    emit_progress(args.progress, 97, "Stage 2 AI Cross-Check verifying Seller/Buyer/Invoice header...")
                    apply_two_stage_cross_verify_to_worker_payload(
                        payload,
                        llama_server=llama_server,
                        text_model=x_model,
                        work_dir=work_dir,
                        client_gstin=args.client_gstin,
                        direction=args.direction,
                        memory_db=memory_db,
                        threads=args.threads,
                    )
                except Exception:
                    pass
    elif not is_partial_continuation and audit.get("fully_balanced") and not audit.get("needs_ai_crosscheck"):
        two_stg = (audit.get("two_stage_verification") or {}) if isinstance(audit, dict) else {}
        if not two_stg.get("stage2AiCrossChecked"):
            x_model = qwen_text_model if qwen_text_model.is_file() else qwen_model
            audit["two_stage_verification"] = {
                "enabled": True,
                "stage1AuditCrossVerified": True,
                "stage1Passed": True,
                "stage2AiCrossChecked": False,
                "stage2Model": x_model.name if x_model else "",
                "stage2Method": "stage1_unanimous_fast_pass",
                "agreed": True,
                "correctionsApplied": [],
                "aiNotes": "Stage 1 Audit and LightOnOCR 100% balanced and agreed; skipped redundant GPU swap.",
                "suspectFieldsRemaining": [],
                "elapsedSec": 0.0,
            }
    try:
        from concurrent.futures import ThreadPoolExecutor
        from category_agents import InvoiceWorkContext, discover_bill_categories
        from gst_math import run_parallel_category_audits

        inv_id = Path(args.output).stem if getattr(args, "output", None) else work_dir.name
        tmp_ctx = InvoiceWorkContext(
            invoice_id=inv_id,
            raw_ocr_text=str(payload.get("rawOcrText") or ""),
            page_texts=[p.strip() for p in re.split(r"<!--\s*PAGE\s+BREAK\s*-->", str(payload.get("rawOcrText") or ""), flags=re.IGNORECASE) if p.strip()] or [str(payload.get("rawOcrText") or "")],
            qr_info=payload.get("qrInfo") or {},
            client_gstin=args.client_gstin,
            direction=args.direction,
            memory_db=Path(memory_db) if memory_db else None,
            canonical=dict(payload.get("canonical") or {}),
        )
        dispatched_cats = discover_bill_categories(tmp_ctx)
        canon_for_audit = dict(payload.get("canonical") or {})
        canon_for_audit["_meta"] = {"raw_text": str(payload.get("rawOcrText") or "")}
        with ThreadPoolExecutor(max_workers=4) as _ap:
            _, child_res = run_parallel_category_audits(
                canon_for_audit,
                dispatched_cats,
                _ap,
                qr_einvoice=(payload.get("qrInfo") or {}).get("einvoice"),
            )
        payload["agentPipelineTrace"] = {
            "invoiceId": inv_id,
            "dispatchedCategories": dispatched_cats,
            "categoryAgentCount": len(dispatched_cats),
            "auditAgentCount": len(child_res),
            "auditChildAgents": child_res,
            "tableHelperAssisted": "GLM-TableHelper" in str(payload.get("engineUsed") or ""),
            "tableHelperModel": "GLM-OCR-Q8_0" if "GLM-TableHelper" in str(payload.get("engineUsed") or "") else "",
            "qwenEscalated": "Qwen3-VL" in str(payload.get("engineUsed") or ""),
            "twoStageVerification": (payload.get("audit") or {}).get("two_stage_verification") or {},
        }
    except Exception:
        pass
    try:
        from region_locator import locate_agent_regions

        cache_p = Path(args.cache_dir) if getattr(args, "cache_dir", None) else (Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "aah_ivc_cache")
        tr = payload.get("agentPipelineTrace") if isinstance(payload.get("agentPipelineTrace"), dict) else {}
        _learned_lbls: List[Dict[str, Any]] = []
        if args.memory_db:
            try:
                from ai_self_learning import load_learned_region_labels

                _sg_l = str(((payload.get("canonical") or {}).get("seller") or {}).get("gstin") or "")
                _learned_lbls = load_learned_region_labels(args.memory_db, supplier_gstin=_sg_l)
            except Exception:
                _learned_lbls = []
        payload["agentRegions"] = locate_agent_regions(
            [str(p) for p in (p2_paths or raw_pages)],
            payload.get("canonical") or {},
            audit=payload.get("audit") or {},
            agent_notes=tr.get("agentNotes") if isinstance(tr, dict) else None,
            qr_info=payload.get("qrInfo") or {},
            cache_dir=cache_p,
            audit_child_agents=tr.get("auditChildAgents") if isinstance(tr, dict) else None,
            engine_used=str(payload.get("engineUsed") or ""),
            pipeline_trace=tr,
            supplier_memory=payload.get("supplierMemory"),
            learned_region_labels=_learned_lbls,
        )
    except Exception:
        payload.setdefault("agentRegions", [])
    payload["elapsedSec"] = round(time.perf_counter() - t_start, 2)
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="InvoiceVisionChild v2 OCR worker")
    parser.add_argument("--input", action="append", help="Source image or PDF (repeatable)")
    parser.add_argument("--output", help="Output worker JSON path")
    parser.add_argument("--batch-json", help="Optional JSON file listing batch invoice jobs to pipeline continuously")
    parser.add_argument("--reocr-region", help="JSON request path for cropping and re-OCR'ing adjusted agent region(s)")
    parser.add_argument("--commit-learned-labels", help="JSON path containing pendingLearnedLabels to commit ONLY on explicit confirmation")
    parser.add_argument("--work-dir", help="Scratch directory for intermediate rendered/preprocessed pages")
    parser.add_argument("--cache-dir", help="Optional shared directory for SHA-256 OCR cache and warm daemon socket")
    parser.add_argument("--mode", default="auto", choices=["auto", "fast", "hybrid", "qwen"])
    parser.add_argument("--client-gstin", default="")
    parser.add_argument("--client-name", default="")
    parser.add_argument("--client-additional-gstins", default="")
    parser.add_argument("--financial-year", default="")
    parser.add_argument("--direction", default="Auto")
    parser.add_argument("--llama-server")
    parser.add_argument("--lighton-model")
    parser.add_argument("--lighton-mmproj")
    parser.add_argument("--qwen-text-model")
    parser.add_argument("--qwen-model")
    parser.add_argument("--qwen-mmproj")
    parser.add_argument("--paddlex-cache")
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--memory-db", default="", help="Optional path to SQLite supplier_memory.db")
    parser.add_argument("--cached-ocr-json", help="Optional JSON array of per-page cached LightOnOCR strings for instant multi-page stitching")
    parser.add_argument("--no-ocr-cache", action="store_true", help="Bypass SHA-256 LightOnOCR page cache and run fresh visual OCR")
    parser.add_argument("--force-deep", action="store_true", help="Manual deep rerun: bypass OCR & region_boxes caches, ignore unconfirmed memory rules, sample fresh OCR, and force GLM + Qwen deep escalation")
    parser.add_argument("--no-daemon", action="store_true", help="Run in-process and exit immediately after batch/job completes")
    parser.add_argument("--daemon", action="store_true", help="Serve warm ManagerAgent HTTP endpoint until idle timeout")
    parser.add_argument("--idle-timeout", type=float, default=1200.0, help="Daemon idle auto-exit timeout in seconds")
    parser.add_argument("--progress", action="store_true")
    args = parser.parse_args()

    try:
        cleanup_stale_temp_work_dirs(max_age_sec=7200.0)
    except Exception:
        pass

    defaults = resolve_default_paths()
    cache_dir = Path(args.cache_dir) if args.cache_dir else (Path(tempfile.gettempdir()) / "aah_ivc_cache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    llama_srv = Path(args.llama_server or defaults["llama_server"])
    lo_model = Path(args.lighton_model or defaults["lighton_model"])
    lo_mmproj = Path(args.lighton_mmproj or defaults["lighton_mmproj"])
    pdx_cache = Path(args.paddlex_cache or defaults["paddlex_cache"])
    q_m_default = Path(getattr(args, "qwen_model", "") or defaults["qwen_model"])
    q_mm_default = Path(getattr(args, "qwen_mmproj", "") or defaults["qwen_mmproj"])
    q_txt_default = Path(getattr(args, "qwen_text_model", "") or (str(q_m_default) if q_m_default.is_file() else "") or defaults["qwen_text_model"])

    if args.daemon:
        from batch_manager import ManagerAgent, serve_warm_daemon

        mgr = ManagerAgent(
            llama_server=llama_srv,
            lighton_model=lo_model,
            lighton_mmproj=lo_mmproj,
            paddlex_cache=pdx_cache,
            cache_dir=cache_dir,
            threads=args.threads,
            daemon_log_dir=cache_dir / "logs",
            text_model=q_txt_default if q_txt_default.is_file() else None,
            qwen_mmproj=q_mm_default if q_mm_default.is_file() else None,
        )
        return serve_warm_daemon(mgr, cache_dir / "warm_daemon.json", idle_timeout_s=args.idle_timeout)

    if args.batch_json:
        from batch_manager import BatchJob, run_batch_jobs

        raw_jobs = json.loads(Path(args.batch_json).read_text(encoding="utf-8"))
        jobs: List[BatchJob] = []
        for idx, item in enumerate(raw_jobs, 1):
            jobs.append(
                BatchJob(
                    invoice_id=str(item.get("invoiceId") or f"INV-{idx}"),
                    input_paths=[Path(p) for p in item["inputs"]],
                    output_path=Path(item["output"]),
                    work_dir=Path(item.get("workDir") or (cache_dir / f"work_{idx}")),
                    mode=str(item.get("mode") or args.mode or "auto"),
                    client_gstin=str(item.get("clientGstin") or args.client_gstin or ""),
                    direction=str(item.get("direction") or args.direction or "Auto"),
                    memory_db=Path(item["memoryDb"]) if item.get("memoryDb") else (Path(args.memory_db) if args.memory_db else None),
                    cached_ocr_json=Path(item["cachedOcrJson"]) if item.get("cachedOcrJson") else None,
                    bypass_ocr_cache=bool(item.get("bypassOcrCache") or item.get("forceFreshOcr") or args.no_ocr_cache),
                )
            )
        summary = run_batch_jobs(
            jobs,
            llama_server=llama_srv,
            lighton_model=lo_model,
            lighton_mmproj=lo_mmproj,
            paddlex_cache=pdx_cache,
            cache_dir=cache_dir,
            threads=args.threads,
            progress_cb=(
                (lambda iid, st, snap: emit_progress(True, 50, f"[{iid}] {st} active={snap.get('activeAgents')}"))
                if args.progress
                else None
            ),
            text_model=q_txt_default if q_txt_default.is_file() else None,
            qwen_mmproj=q_mm_default if q_mm_default.is_file() else None,
        )
        if args.output:
            out_p = Path(args.output).resolve()
            out_p.parent.mkdir(parents=True, exist_ok=True)
            tmp_p = out_p.with_suffix(".json.tmp")
            tmp_p.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_p, out_p)
        emit_progress(args.progress, 100, f"Batch complete ({len(jobs)} bills) in {summary['totalElapsedSec']}s (llamaBoots={summary['llamaBootCount']})")
        return 0 if all(j.error is None for j in jobs) else 2

    if args.commit_learned_labels:
        from ai_self_learning import commit_learned_region_labels

        commit_path = Path(args.commit_learned_labels).resolve()
        req_c = json.loads(commit_path.read_text(encoding="utf-8-sig"))
        mem_db_c = str(req_c.get("memoryDbPath") or args.memory_db or "").strip()
        sup_g_c = str(req_c.get("supplierGstin") or "").strip()
        cli_g_c = str(req_c.get("clientGstin") or args.client_gstin or "").strip()
        labels_c = list(req_c.get("labels") or [])
        c_res = commit_learned_region_labels(
            mem_db_c,
            labels_c,
            supplier_gstin=sup_g_c,
            client_gstin=cli_g_c,
        )
        if args.output:
            c_out = Path(args.output).resolve()
            c_out.parent.mkdir(parents=True, exist_ok=True)
            c_out.write_text(json.dumps(c_res, indent=2, ensure_ascii=False), encoding="utf-8")
        return 0 if c_res.get("ok") else 2

    if args.reocr_region:
        from hybrid_merger import run_user_region_reocr

        req_path = Path(args.reocr_region).resolve()
        req_obj = json.loads(req_path.read_text(encoding="utf-8-sig"))
        wo_path_str = str(req_obj.get("workerOutputPath") or "").strip()
        wo_path = Path(wo_path_str) if wo_path_str else None
        if wo_path is not None and wo_path.is_file():
            wo = json.loads(wo_path.read_text(encoding="utf-8-sig"))
        else:
            imgs = [str(p) for p in (req_obj.get("imagePaths") or []) if str(p).strip()]
            wo = {
                "schema": "AAH-INVOICEVISION-WORKER-V1",
                "engineUsed": str(req_obj.get("engineUsed") or "LightOnOCR-2-1B-P2"),
                "preprocessedImages": imgs,
                "renderedPageImages": imgs,
                "qrInfo": req_obj.get("qrInfo") or {},
                "canonical": req_obj.get("canonical") or {},
                "audit": req_obj.get("audit") or {},
                "rawOcrText": str(req_obj.get("rawOcrText") or ""),
                "rawTablesHtml": req_obj.get("rawTablesHtml") or [],
                "agentRegions": req_obj.get("existingRegions") or [],
                "agentPipelineTrace": req_obj.get("agentPipelineTrace") or {},
            }
        work_p = Path(args.work_dir or req_obj.get("workDir") or req_path.parent).resolve()
        work_p.mkdir(parents=True, exist_ok=True)
        out_str = str(args.output or req_obj.get("outputPath") or wo_path_str or "").strip()
        if not out_str:
            raise ValueError("--output or request outputPath is required for --reocr-region")
        eff_out = Path(out_str).resolve()
        eff_out.parent.mkdir(parents=True, exist_ok=True)
        emit_progress(args.progress, 25, "Cropping and re-OCR'ing selected invoice region(s)...")
        res_reg = run_user_region_reocr(
            wo,
            list(req_obj.get("regions") or []),
            llama_server=llama_srv,
            qwen_model=(q_m_default if q_m_default.is_file() else q_txt_default),
            qwen_mmproj=(q_mm_default if q_mm_default.is_file() else None),
            work_dir=work_p,
            client_gstin=str(req_obj.get("clientGstin") or args.client_gstin or ""),
            direction=str(req_obj.get("direction") or args.direction or "Auto"),
            memory_db=str(req_obj.get("memoryDb") or req_obj.get("memoryDbPath") or args.memory_db or ""),
            threads=args.threads,
            cache_dir=cache_dir,
            existing_regions=req_obj.get("existingRegions"),
        )
        if not res_reg.get("ok"):
            raise RuntimeError(f"User region re-OCR failed: {res_reg.get('reason', 'unknown')}")
        tmp_out = eff_out.with_suffix(".json.tmp")
        tmp_out.parent.mkdir(parents=True, exist_ok=True)
        tmp_out.write_text(json.dumps(wo, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_out, eff_out)
        emit_progress(args.progress, 100, f"Region Re-OCR updated: {', '.join(res_reg.get('regionsUpdated') or [])}")
        return 0

    if not args.input or not args.output:
        parser.error("--input and --output are required unless --batch-json or --daemon is specified")

    mode = (args.mode or "auto").strip().lower()
    out_path = Path(args.output).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if args.cache_dir is None:
        local_app = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
        cache_dir = Path(local_app) / "InvoiceVisionChild" / "Cache"
        cache_dir.mkdir(parents=True, exist_ok=True)

    from contextlib import contextmanager

    @contextmanager
    def _local_qwen_file_lock():
        from hybrid_merger import get_remote_gpu_config

        if os.name != "nt" or get_remote_gpu_config(cache_dir) is not None:
            yield
            return
        import msvcrt

        lock_f = cache_dir / "qwen_infer.lock"
        fd = os.open(str(lock_f), os.O_CREAT | os.O_RDWR)
        acquired = False
        deadline = time.monotonic() + 360.0
        try:
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Timed out waiting for local Qwen CPU lock (360s).")
                    time.sleep(0.35)
            yield
        finally:
            if acquired:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except Exception:
                    pass
            os.close(fd)

    def _refresh_payload_agent_regions(payload_dict: Dict[str, Any]) -> None:
        try:
            from region_locator import locate_agent_regions

            imgs = [
                str(p)
                for p in (payload_dict.get("preprocessedImages") or payload_dict.get("renderedPageImages") or [])
                if str(p).strip()
            ]
            tr = payload_dict.get("agentPipelineTrace") if isinstance(payload_dict.get("agentPipelineTrace"), dict) else {}
            _learned_lbls2: List[Dict[str, Any]] = []
            if getattr(args, "memory_db", ""):
                try:
                    from ai_self_learning import load_learned_region_labels

                    _sg_l2 = str(((payload_dict.get("canonical") or {}).get("seller") or {}).get("gstin") or "")
                    _learned_lbls2 = load_learned_region_labels(args.memory_db, supplier_gstin=_sg_l2)
                except Exception:
                    _learned_lbls2 = []
            payload_dict["agentRegions"] = locate_agent_regions(
                imgs,
                payload_dict.get("canonical") or {},
                audit=payload_dict.get("audit") or {},
                agent_notes=tr.get("agentNotes") if isinstance(tr, dict) else None,
                qr_info=payload_dict.get("qrInfo") or {},
                cache_dir=cache_dir,
                audit_child_agents=tr.get("auditChildAgents") if isinstance(tr, dict) else None,
                engine_used=str(payload_dict.get("engineUsed") or ""),
                pipeline_trace=tr,
                supplier_memory=payload_dict.get("supplierMemory"),
                learned_region_labels=_learned_lbls2,
            )
        except Exception:
            payload_dict.setdefault("agentRegions", [])

    def _try_stage25_text_ai(payload_dict: Dict[str, Any], daemon_port: int = 0) -> bool:
        if mode not in ("auto", "hybrid"):
            return False
        audit_pl = payload_dict.get("audit") or {}
        raw_pl = str(payload_dict.get("rawOcrText") or "").strip()
        trace_pl = payload_dict.get("agentPipelineTrace") if isinstance(payload_dict.get("agentPipelineTrace"), dict) else None
        # v2.10.38: Never re-run Stage 2.5 TextAI if daemon already attempted it, or when visual Qwen3-VL-4B
        # is available and table/tax/slab math is broken (eliminates wasted 70-120s extra Qwen pass).
        if trace_pl and (trace_pl.get("stage25Attempted") or trace_pl.get("stage25TextAi") or trace_pl.get("qwenPassUsed")):
            return False
        mmproj_chk = Path(getattr(args, "qwen_mmproj", "") or defaults["qwen_mmproj"])
        table_math_broken = bool(
            not audit_pl.get("taxable_match")
            or not audit_pl.get("tax_match")
            or not audit_pl.get("slab_match")
            or bool(audit_pl.get("bad_rows"))
        )
        if mmproj_chk.is_file() and table_math_broken:
            return False
        from hybrid_merger import (
            apply_text_ai_repair_to_worker_payload,
            get_remote_gpu_config,
            should_attempt_stage25_text_ai,
        )

        if not should_attempt_stage25_text_ai(audit_pl, raw_pl, payload_dict.get("canonical"), trace=trace_pl):
            return False
        q_txt = Path(getattr(args, "qwen_text_model", "") or getattr(args, "qwen_model", "") or defaults["qwen_text_model"])
        text_model = q_txt if q_txt.is_file() else Path(args.qwen_model or defaults["qwen_model"])
        if not text_model.is_file() and get_remote_gpu_config(cache_dir) is None:
            return False
        mmproj_p = Path(getattr(args, "qwen_mmproj", "") or defaults["qwen_mmproj"])
        work_p = Path(args.work_dir).resolve() if args.work_dir else out_path.parent
        emit_progress(args.progress, 68, "Stage 2.5 Text AI analyzing HTML structure & layout memory...")
        if daemon_port > 0:
            try:
                import urllib.request

                tx_req = json.dumps(
                    {
                        "workerOutput": str(out_path),
                        "textModel": str(text_model),
                        "mmprojPath": str(mmproj_p) if mmproj_p.is_file() else "",
                        "workDir": str(work_p),
                        "clientGstin": args.client_gstin,
                        "direction": args.direction,
                        "memoryDb": args.memory_db,
                    }
                ).encode("utf-8")
                req = urllib.request.Request(
                    f"http://127.0.0.1:{daemon_port}/stage25-text-ai",
                    data=tx_req,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=260) as resp:
                    if resp.status == 200 and out_path.is_file():
                        d_tx = json.loads(resp.read().decode("utf-8"))
                        updated = json.loads(out_path.read_text(encoding="utf-8"))
                        payload_dict.update(updated)
                        return bool(d_tx.get("fullyBalanced"))
            except Exception:
                pass
        try:
            t_tx0 = time.perf_counter()
            with _local_qwen_file_lock():
                res = apply_text_ai_repair_to_worker_payload(
                    payload_dict,
                    llama_server=llama_srv,
                    text_model=text_model,
                    work_dir=work_p,
                    client_gstin=args.client_gstin,
                    direction=args.direction,
                    memory_db=args.memory_db,
                    threads=args.threads,
                    mmproj_path=mmproj_p if mmproj_p.is_file() else None,
                )
            if res.get("fullyBalanced") or res.get("improved") or not res.get("skipped"):
                if res.get("fullyBalanced") or res.get("improved"):
                    _refresh_payload_agent_regions(payload_dict)
                payload_dict["elapsedSec"] = round(float(payload_dict.get("elapsedSec") or 0.0) + (time.perf_counter() - t_tx0), 2)
                tmp_path = out_path.with_suffix(".json.tmp")
                tmp_path.parent.mkdir(parents=True, exist_ok=True)
                tmp_path.write_text(json.dumps(payload_dict, indent=2, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp_path, out_path)
            return bool(res.get("fullyBalanced"))
        except Exception:
            return False

    def _escalate_payload_locally(payload_dict: Dict[str, Any]) -> Dict[str, Any]:
        if _try_stage25_text_ai(payload_dict):
            return payload_dict
        from hybrid_merger import apply_qwen_escalation_to_worker_payload

        qwen_m = Path(args.qwen_model or defaults["qwen_model"])
        qwen_mm = Path(args.qwen_mmproj or defaults["qwen_mmproj"])
        t_esc0 = time.perf_counter()
        with _local_qwen_file_lock():
            apply_qwen_escalation_to_worker_payload(
                payload_dict,
                llama_server=llama_srv,
                qwen_model=qwen_m,
                qwen_mmproj=qwen_mm,
                work_dir=Path(args.work_dir).resolve() if args.work_dir else out_path.parent,
                client_gstin=args.client_gstin,
                client_name=getattr(args, "client_name", "") or "",
                financial_year=getattr(args, "financial_year", "") or "",
                client_additional_gstins=getattr(args, "client_additional_gstins", "") or "",
                direction=args.direction,
                memory_db=args.memory_db,
                threads=args.threads,
                progress_cb=(lambda pct, msg: emit_progress(args.progress, pct, msg)),
            )
        _refresh_payload_agent_regions(payload_dict)
        payload_dict["elapsedSec"] = round(float(payload_dict.get("elapsedSec") or 0.0) + (time.perf_counter() - t_esc0), 2)
        tmp_path = out_path.with_suffix(".json.tmp")
        tmp_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_text(json.dumps(payload_dict, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_path, out_path)
        return payload_dict

    def _try_two_stage_ai_crosscheck(payload_dict: Dict[str, Any], daemon_port: int = 0) -> bool:
        if payload_dict.get("separateInvoicesDetected"):
            return False
        audit_pl = payload_dict.get("audit") or {}
        if mode != "qwen" and not audit_pl.get("needs_ai_crosscheck"):
            return False
        two_stg = audit_pl.get("two_stage_verification") or {}
        if two_stg.get("stage2AiCrossChecked"):
            return True
        raw_pl = str(payload_dict.get("rawOcrText") or "").strip()
        if not raw_pl:
            return False
        from hybrid_merger import get_remote_gpu_config, is_partial_continuation_payload

        if is_partial_continuation_payload(payload_dict):
            return False
        q_txt = Path(getattr(args, "qwen_text_model", "") or getattr(args, "qwen_model", "") or defaults["qwen_text_model"])
        text_model = q_txt if q_txt.is_file() else Path(args.qwen_model or defaults["qwen_model"])
        if not text_model.is_file() and get_remote_gpu_config(cache_dir) is None:
            return False
        mmproj_p = Path(getattr(args, "qwen_mmproj", "") or defaults["qwen_mmproj"])
        work_p = Path(args.work_dir).resolve() if args.work_dir else out_path.parent
        emit_progress(args.progress, 88, "Stage 2 AI Cross-Check verifying Seller/Buyer/Invoice header...")
        if daemon_port > 0:
            try:
                import urllib.request

                xv_req = json.dumps(
                    {
                        "workerOutput": str(out_path),
                        "textModel": str(text_model),
                        "mmprojPath": str(mmproj_p) if mmproj_p.is_file() else "",
                        "workDir": str(work_p),
                        "clientGstin": args.client_gstin,
                        "clientName": getattr(args, "client_name", "") or "",
                        "financialYear": getattr(args, "financial_year", "") or "",
                        "clientAdditionalGstins": getattr(args, "client_additional_gstins", "") or "",
                        "direction": args.direction,
                        "memoryDb": args.memory_db,
                    }
                ).encode("utf-8")
                req = urllib.request.Request(
                    f"http://127.0.0.1:{daemon_port}/cross-verify",
                    data=xv_req,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=220) as resp:
                    if resp.status == 200 and out_path.is_file():
                        updated = json.loads(out_path.read_text(encoding="utf-8"))
                        payload_dict.update(updated)
                        return True
            except Exception:
                pass
        try:
            from hybrid_merger import apply_two_stage_cross_verify_to_worker_payload

            t_xv0 = time.perf_counter()
            with _local_qwen_file_lock():
                apply_two_stage_cross_verify_to_worker_payload(
                    payload_dict,
                    llama_server=llama_srv,
                    text_model=text_model,
                    work_dir=work_p,
                    client_gstin=args.client_gstin,
                    client_name=getattr(args, "client_name", "") or "",
                    financial_year=getattr(args, "financial_year", "") or "",
                    client_additional_gstins=getattr(args, "client_additional_gstins", "") or "",
                    direction=args.direction,
                    memory_db=args.memory_db,
                    threads=args.threads,
                    mmproj_path=mmproj_p if mmproj_p.is_file() else None,
                )
            _refresh_payload_agent_regions(payload_dict)
            payload_dict["elapsedSec"] = round(float(payload_dict.get("elapsedSec") or 0.0) + (time.perf_counter() - t_xv0), 2)
            tmp_path = out_path.with_suffix(".json.tmp")
            tmp_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(json.dumps(payload_dict, indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_path, out_path)
            return True
        except Exception:
            return False

    def _needs_qwen_escalation(payload_dict: Dict[str, Any]) -> bool:
        if mode not in ("auto", "hybrid"):
            return False
        audit_pl = payload_dict.get("audit") or {}
        if audit_pl.get("fully_balanced") and not audit_pl.get("missing_invoice_date"):
            return False
        if payload_dict.get("separateInvoicesDetected"):
            return False
        from hybrid_merger import get_remote_gpu_config, is_partial_continuation_payload

        if is_partial_continuation_payload(payload_dict):
            return False
        trace_pl = payload_dict.get("agentPipelineTrace") if isinstance(payload_dict.get("agentPipelineTrace"), dict) else {}
        table_clean = bool(
            int(audit_pl.get("row_count") or 0) > 0
            and audit_pl.get("taxable_match")
            and audit_pl.get("tax_match")
            and audit_pl.get("slab_match")
            and audit_pl.get("grand_balanced")
            and not audit_pl.get("bad_rows")
        )
        if trace_pl.get("qwenPassUsed") and table_clean:
            return False
        if get_remote_gpu_config(cache_dir) is not None:
            return True
        qwen_txt_m = Path(getattr(args, "qwen_text_model", "") or getattr(args, "qwen_model", "") or defaults["qwen_text_model"])
        qwen_m = Path(args.qwen_model or defaults["qwen_model"])
        qwen_mm = Path(args.qwen_mmproj or defaults["qwen_mmproj"])
        return qwen_txt_m.is_file() or qwen_m.is_file() or (qwen_m.is_file() and qwen_mm.is_file())

    # Reuse warm local daemon (or spawn one safely under lock so parallel bursts share 1 LightOnOCR-2-1B + 1 Qwen3-VL-4B instance)
    daemon_info_file = cache_dir / "warm_daemon.json"
    use_pipeline = mode in ("auto", "fast", "hybrid") and not args.cached_ocr_json

    if use_pipeline and not args.no_daemon and os.environ.get("AAH_IVC_NO_DAEMON") != "1":
        import subprocess
        import threading
        import urllib.error
        import urllib.request

        job_id_unique = f"{out_path.parent.name}_{out_path.stem}"

        def _try_submit_daemon(port_num: int) -> bool:
            q_txt_req = Path(getattr(args, "qwen_text_model", "") or getattr(args, "qwen_model", "") or defaults["qwen_text_model"])
            q_mm_req = Path(getattr(args, "qwen_mmproj", "") or defaults["qwen_mmproj"])
            req_body = json.dumps(
                {
                    "invoiceId": job_id_unique,
                    "inputs": [str(Path(p).resolve()) for p in args.input],
                    "output": str(out_path),
                    "workDir": str(Path(args.work_dir).resolve() if args.work_dir else Path(tempfile.mkdtemp(prefix="aah_ivc2_"))),
                    "mode": mode,
                    "clientGstin": args.client_gstin,
                    "clientName": getattr(args, "client_name", "") or "",
                    "clientAdditionalGstins": getattr(args, "client_additional_gstins", "") or "",
                    "financialYear": getattr(args, "financial_year", "") or "",
                    "direction": args.direction,
                    "memoryDb": args.memory_db,
                    "cachedOcrJson": args.cached_ocr_json,
                    "bypassOcrCache": bool(args.no_ocr_cache or getattr(args, "force_deep", False)),
                    "forceDeepRerun": bool(getattr(args, "force_deep", False)),
                    "textModel": str(q_txt_req) if q_txt_req.is_file() else "",
                    "mmprojPath": str(q_mm_req) if q_mm_req.is_file() else "",
                }
            ).encode("utf-8")

            try:
                prep_stall_sec = max(5.0, float(os.environ.get("AAH_IVC_PREP_STALL_SEC") or 120.0))
            except Exception:
                prep_stall_sec = 120.0
            poll_interval = min(5.0, max(0.25, prep_stall_sec / 3.0))

            http_done = threading.Event()
            http_result: Dict[str, Any] = {"ok": False, "dres": None, "err": None}

            def _post_extract() -> None:
                try:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port_num}/extract",
                        data=req_body,
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=1800) as resp:
                        if resp.status == 200:
                            http_result["dres"] = json.loads(resp.read().decode("utf-8"))
                            http_result["ok"] = True
                except Exception as exc:
                    http_result["err"] = exc
                finally:
                    http_done.set()

            post_thread = threading.Thread(target=_post_extract, daemon=True)
            post_thread.start()

            last_stage = ""
            prep_qr_since: Optional[float] = None
            active_stages = {"VISUAL_OCR", "CATEGORY_DISPATCH", "PEER_SUBAGENTS", "AUDIT", "SELF_CORRECT", "FINAL_HANDOFF"}
            stage_pct = {
                "QUEUED": 10,
                "PREP_QR": 20,
                "VISUAL_OCR": 45,
                "CATEGORY_DISPATCH": 70,
                "PEER_SUBAGENTS": 78,
                "AUDIT": 85,
                "SELF_CORRECT": 90,
                "FINAL_HANDOFF": 96,
            }

            while not http_done.wait(poll_interval):
                sg = last_stage
                daemon_stage_sec = 0.0
                daemon_work_idle_sec: Optional[float] = None
                prog_ok = False
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port_num}/progress?invoiceId={job_id_unique}", timeout=2) as pr:
                        if pr.status == 200:
                            st = json.loads(pr.read().decode("utf-8"))
                            sg = str(st.get("stage") or "PROCESSING")
                            daemon_stage_sec = float(st.get("stageElapsedSec") or 0.0)
                            if "daemonWorkIdleSec" in st and st.get("daemonWorkIdleSec") is not None:
                                daemon_work_idle_sec = float(st.get("daemonWorkIdleSec") or 0.0)
                            prog_ok = True
                except Exception:
                    prog_ok = False

                now = time.monotonic()
                if sg == "PREP_QR":
                    if prep_qr_since is None:
                        prep_qr_since = now
                    local_prep_sec = now - prep_qr_since
                    hard_prep_cap = max(360.0, prep_stall_sec * 3.0)
                    daemon_busy_making_progress = (
                        prog_ok
                        and daemon_work_idle_sec is not None
                        and daemon_work_idle_sec < prep_stall_sec
                        and local_prep_sec < hard_prep_cap
                    )
                    if max(local_prep_sec, daemon_stage_sec) >= prep_stall_sec and not daemon_busy_making_progress:
                        emit_progress(args.progress, 24, "Warm daemon stalled in PREP_QR — auto-bypassing with OpenCV P2 fast recovery...")
                        try:
                            daemon_info_file.unlink(missing_ok=True)
                        except Exception:
                            pass
                        try:
                            sreq = urllib.request.Request(f"http://127.0.0.1:{port_num}/shutdown", data=b"{}", method="POST")
                            with urllib.request.urlopen(sreq, timeout=1.0):
                                pass
                        except Exception:
                            pass
                        os.environ["AAH_IVC_SKIP_PADDLEX"] = "1"
                        return False
                elif prog_ok and sg:
                    prep_qr_since = None

                if prog_ok:
                    should_emit = (
                        sg != last_stage
                        or sg in active_stages
                        or prep_qr_since is None
                        or (now - prep_qr_since) < max(5.0, prep_stall_sec - 5.0)
                    )
                    last_stage = sg
                    if should_emit:
                        emit_progress(args.progress, stage_pct.get(sg, 50), f"Warm daemon stage: {sg}")
                elif prep_qr_since is None or (now - prep_qr_since) < max(5.0, prep_stall_sec - 5.0):
                    emit_progress(args.progress, 50, "Warm daemon processing queued invoice...")

            if http_result["err"] is not None:
                raise http_result["err"]
            if http_result["ok"]:
                dres = http_result["dres"] or {}
                emit_progress(args.progress, 100, f"Done via warm daemon in {dres.get('elapsedSec', 0)}s ({dres.get('engineUsed', '')})")
                return True
            return False

        def _read_live_port() -> int:
            if not daemon_info_file.is_file():
                return 0
            try:
                info = json.loads(daemon_info_file.read_text(encoding="utf-8"))
                p = int(info.get("port") or 0)
                if p > 0:
                    with urllib.request.urlopen(f"http://127.0.0.1:{p}/health", timeout=2) as h:
                        if h.status == 200:
                            return p
            except Exception:
                return 0
            return 0

        port = _read_live_port()
        if port <= 0:
            lock_path = cache_dir / "daemon_spawn.lock"
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
                try:
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                    port = _read_live_port()
                    if port <= 0:
                        daemon_py = sys.executable
                        if os.name == "nt":
                            pw = Path(sys.executable).with_name("pythonw.exe")
                            if pw.is_file():
                                daemon_py = str(pw)
                        dcmd = [
                            daemon_py, "-B", str(Path(__file__).resolve()),
                            "--daemon", "--idle-timeout", str(args.idle_timeout),
                            "--cache-dir", str(cache_dir),
                            "--threads", str(args.threads),
                            "--llama-server", str(llama_srv),
                            "--lighton-model", str(lo_model),
                            "--lighton-mmproj", str(lo_mmproj),
                            "--paddlex-cache", str(pdx_cache),
                        ]
                        if q_txt_default.is_file():
                            dcmd.extend(["--qwen-text-model", str(q_txt_default)])
                        if q_m_default.is_file():
                            dcmd.extend(["--qwen-model", str(q_m_default)])
                        if q_mm_default.is_file():
                            dcmd.extend(["--qwen-mmproj", str(q_mm_default)])
                        # pythonw.exe (SUBSYSTEM:WINDOWS) + CREATE_NO_WINDOW + SW_HIDE guarantees
                        # Windows never allocates or flashes a cmd/WindowsTerminal console window.
                        cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                        si = None
                        if os.name == "nt":
                            si = subprocess.STARTUPINFO()
                            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                            si.wShowWindow = 0  # SW_HIDE
                        daemon_env = dict(os.environ)
                        daemon_env["PYTHONDONTWRITEBYTECODE"] = "1"
                        subprocess.Popen(
                            dcmd,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL,
                            env=daemon_env,
                            creationflags=cflags,
                            startupinfo=si,
                            close_fds=True,
                        )
                        for _ in range(30):
                            time.sleep(0.25)
                            port = _read_live_port()
                            if port > 0:
                                break
                finally:
                    if os.name == "nt":
                        import msvcrt
                        try:
                            os.lseek(fd, 0, os.SEEK_SET)
                            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                        except Exception:
                            pass
                    os.close(fd)
            except Exception:
                port = _read_live_port()

        if port > 0:
            submitted_ok = False
            try:
                if _try_submit_daemon(port):
                    submitted_ok = True
                    if out_path.is_file():
                        d_out = json.loads(out_path.read_text(encoding="utf-8"))
                        if _needs_qwen_escalation(d_out):
                            _daud = d_out.get("audit") or {}
                            _qwen_mm_chk = Path(args.qwen_mmproj or defaults["qwen_mmproj"])
                            _tbl_broken = bool(
                                not _daud.get("taxable_match")
                                or not _daud.get("tax_match")
                                or not _daud.get("slab_match")
                                or bool(_daud.get("bad_rows"))
                            )
                            if (not (_qwen_mm_chk.is_file() and _tbl_broken)) and _try_stage25_text_ai(d_out, daemon_port=port):
                                _try_two_stage_ai_crosscheck(d_out, daemon_port=port)
                                emit_progress(args.progress, 100, f"Done in {d_out.get('elapsedSec', 0)}s ({d_out.get('engineUsed', 'TextAI')})")
                                return 0
                            qwen_m = Path(args.qwen_model or defaults["qwen_model"])
                            qwen_mm = Path(args.qwen_mmproj or defaults["qwen_mmproj"])
                            emit_progress(args.progress, 75, "Hybrid Auditor fallback -> escalating unresolved bill to Qwen3-VL-4B (reusing LightOnOCR)...")
                            t_q0 = time.perf_counter()
                            esc_req = json.dumps(
                                {
                                    "workerOutput": str(out_path),
                                    "qwenModel": str(qwen_m),
                                    "qwenMmproj": str(qwen_mm),
                                    "workDir": str(Path(args.work_dir).resolve() if args.work_dir else out_path.parent),
                                    "clientGstin": args.client_gstin,
                                    "clientName": getattr(args, "client_name", "") or "",
                                    "clientAdditionalGstins": getattr(args, "client_additional_gstins", "") or "",
                                    "financialYear": getattr(args, "financial_year", "") or "",
                                    "direction": args.direction,
                                    "memoryDb": args.memory_db,
                                    "waitOffsetSec": 0.0,
                                }
                            ).encode("utf-8")
                            try:
                                qreq = urllib.request.Request(f"http://127.0.0.1:{port}/escalate-qwen", data=esc_req, headers={"Content-Type": "application/json"}, method="POST")
                                with urllib.request.urlopen(qreq, timeout=900) as qresp:
                                    if qresp.status == 200:
                                        qres = json.loads(qresp.read().decode("utf-8"))
                                        if out_path.is_file():
                                            d_out = json.loads(out_path.read_text(encoding="utf-8"))
                                            _try_two_stage_ai_crosscheck(d_out, daemon_port=port)
                                        emit_progress(args.progress, 100, f"Done in {round(time.perf_counter()-t_q0,1)}s ({d_out.get('engineUsed', qres.get('engineUsed', 'Hybrid'))})")
                                        return 0
                            except Exception:
                                try:
                                    _escalate_payload_locally(d_out)
                                    _try_two_stage_ai_crosscheck(d_out, daemon_port=port)
                                    emit_progress(args.progress, 100, f"Done in {d_out.get('elapsedSec', 0)}s ({d_out.get('engineUsed', 'Hybrid')})")
                                except Exception:
                                    pass
                                return 0
                        if _try_two_stage_ai_crosscheck(d_out, daemon_port=port):
                            emit_progress(args.progress, 100, f"Done in {d_out.get('elapsedSec', 0)}s ({d_out.get('engineUsed', '2Stage-Verified')})")
                            return 0
                    return 0
            except Exception as daemon_ex:
                if submitted_ok or out_path.is_file():
                    emit_progress(args.progress, 99, f"Warm daemon post-OCR note ({type(daemon_ex).__name__}); using saved output.")
                    return 0
                if isinstance(daemon_ex, urllib.error.HTTPError):
                    raise RuntimeError(f"Warm daemon extraction failed (HTTP {daemon_ex.code}): {daemon_ex}") from daemon_ex

    if mode in ("auto", "fast", "hybrid"):
        from batch_manager import BatchJob, run_batch_jobs

        job = BatchJob(
            invoice_id=f"{out_path.parent.name}_{out_path.stem}",
            input_paths=[Path(p).resolve() for p in args.input],
            output_path=out_path,
            work_dir=Path(args.work_dir).resolve() if args.work_dir else Path(tempfile.mkdtemp(prefix="aah_ivc2_")),
            mode=mode,
            client_gstin=args.client_gstin,
            client_name=getattr(args, "client_name", "") or "",
            client_additional_gstins=getattr(args, "client_additional_gstins", "") or "",
            financial_year=getattr(args, "financial_year", "") or "",
            direction=args.direction,
            memory_db=Path(args.memory_db) if args.memory_db else None,
            cached_ocr_json=Path(args.cached_ocr_json) if args.cached_ocr_json else None,
            bypass_ocr_cache=bool(args.no_ocr_cache or getattr(args, "force_deep", False)),
            force_deep=bool(getattr(args, "force_deep", False)),
            text_model=q_txt_default if q_txt_default.is_file() else None,
            qwen_mmproj=q_mm_default if q_mm_default.is_file() else None,
        )
        run_batch_jobs(
            [job],
            llama_server=llama_srv,
            lighton_model=lo_model,
            lighton_mmproj=lo_mmproj,
            paddlex_cache=pdx_cache,
            cache_dir=cache_dir,
            threads=args.threads,
            progress_cb=((lambda iid, st, snap: emit_progress(True, 60, f"[{iid}] {st}")) if args.progress else None),
            text_model=q_txt_default if q_txt_default.is_file() else None,
            qwen_mmproj=q_mm_default if q_mm_default.is_file() else None,
        )
        if job.error:
            raise RuntimeError(job.error)
        res_pl = job.result_payload or {}
        if _needs_qwen_escalation(res_pl):
            emit_progress(args.progress, 75, "Hybrid Auditor fallback -> escalating unresolved bill to Qwen3-VL-4B (reusing LightOnOCR)...")
            _escalate_payload_locally(res_pl)
        _try_two_stage_ai_crosscheck(res_pl, daemon_port=0)
        emit_progress(args.progress, 100, f"Done in {res_pl.get('elapsedSec', 0)}s ({res_pl.get('engineUsed', '')})")
        return 0

    tmp_path = out_path.with_suffix(".json.tmp")
    result = run_extraction(args)
    tmp_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp_path, out_path)
    emit_progress(args.progress, 100, f"Done in {result['elapsedSec']}s ({result['engineUsed']})")
    try:
        cleanup_stale_temp_work_dirs(max_age_sec=7200.0)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    finally:
        try:
            cleanup_stale_temp_work_dirs(max_age_sec=7200.0)
        except Exception:
            pass
