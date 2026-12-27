#!/usr/bin/env python3
"""Orientation-aware bounding-box locator & real provenance tracker for invoice agents."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2

_RAPID_OCR_SINGLETON: Any = None
_RAPID_OCR_TRIED = False
_RAPID_OCR_LOCK = threading.Lock()
_REGION_CACHE_PRUNE_LOCK = threading.Lock()
_REGION_CACHE_LAST_PRUNE: float = 0.0
_REGION_CACHE_MAX_AGE_DAYS: float = 30.0
_REGION_CACHE_MAX_BYTES: int = 500 * 1024 * 1024


def prune_region_box_cache(
    box_cache_dir: Path,
    *,
    max_age_days: float = _REGION_CACHE_MAX_AGE_DAYS,
    max_total_bytes: int = _REGION_CACHE_MAX_BYTES,
    force: bool = False,
) -> int:
    """Prune stale/oversized JSON files from Cache/region_boxes (30 days / 500 MB LRU cap)."""
    global _REGION_CACHE_LAST_PRUNE
    now = time.time()
    if not force:
        with _REGION_CACHE_PRUNE_LOCK:
            if (now - _REGION_CACHE_LAST_PRUNE) < 300.0:
                return 0
            _REGION_CACHE_LAST_PRUNE = now
    box_dir = Path(box_cache_dir)
    if not box_dir.is_dir():
        return 0
    cutoff = now - max(0.0, float(max_age_days)) * 86400.0
    removed = 0
    entries: List[Tuple[float, int, Path]] = []
    total_bytes = 0
    try:
        for p in box_dir.iterdir():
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
            lru_ts = max(float(st.st_atime), float(st.st_mtime))
            entries.append((lru_ts, int(st.st_size), p))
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

AGENT_DISPLAY_NAMES = {
    "supplier_identity": "Supplier Info",
    "buyer_direction": "Buyer & Direction",
    "invoice_header": "Invoice Header",
    "line_items": "Line Items & Table",
    "hsn_classification": "HSN & GST %",
    "tax_summary_slab": "Tax Summary & Slabs",
    "discount_charges": "Discounts & Scheme",
    "round_off": "Round Off",
    "totals_words": "Totals & Words",
    "qr_authority": "e-Invoice (IRN / Ack / QR)",
}

AGENT_ORDER = [
    "supplier_identity",
    "buyer_direction",
    "invoice_header",
    "line_items",
    "hsn_classification",
    "tax_summary_slab",
    "discount_charges",
    "round_off",
    "totals_words",
    "qr_authority",
]

_HEADER_ANCHOR_TOKENS = (
    "taxinvoice",
    "sellerdetails",
    "billto",
    "billedto",
    "placeofsupply",
    "invoiceno",
    "billno",
    "invoicedate",
    "billdate",
    "buyerbillto",
    "originalforrecipient",
)

_FOOTER_ANCHOR_TOKENS = (
    "amountinwords",
    "amountchargeable",
    "netpayable",
    "grandtotal",
    "authorisedsignatory",
    "authorizedsignatory",
    "jurisdiction",
    "declaration",
    "goodscannotbesold",
    "rupeesonly",
)

_TABLE_FOOTER_REJECT = (
    "goodscannotbesold",
    "jurisdiction",
    "termsconditions",
    "termsof",
    "authorised",
    "authorized",
    "signature",
    "declaration",
    "amountinwords",
    "amountchargeable",
    "netpayable",
    "grandtotal",
    "roundoff",
    "crnote",
    "creditnote",
    "drnote",
    "taxableamt",
    "taxablevalue",
    "taxamount",
    "gstinr",
    "totalscheme",
    "specialdisc",
    "dbdisc",
    "otherdisc",
    "addlsalesdisc",
    "salesspecldisc",
    "billsonotpaid",
    "goodsoncesold",
    "forsiddaganga",
    "forbairava",
    "e&oe",
    "eoe",
)

_ITEM_STOP_WORDS = {
    "total", "amount", "indian", "rupees", "invoice", "product", "charge", "charged",
    "goods", "items", "stock", "india", "limited", "private", "pack", "piece", "pieces",
    "units", "bottle", "pouch", "powder", "beans", "gold", "green", "free", "promo",
    "scheme", "discount", "round", "taxable", "value",
}


def _get_rapid_ocr() -> Any:
    global _RAPID_OCR_SINGLETON, _RAPID_OCR_TRIED
    if not _RAPID_OCR_TRIED:
        with _RAPID_OCR_LOCK:
            if not _RAPID_OCR_TRIED:
                _RAPID_OCR_TRIED = True
                try:
                    from rapidocr_onnxruntime import RapidOCR  # type: ignore

                    try:
                        _threads = min(4, max(2, (os.cpu_count() or 4) // 2))
                        _RAPID_OCR_SINGLETON = RapidOCR(use_cls=False, intra_op_num_threads=_threads, inter_op_num_threads=1)
                    except TypeError:
                        _RAPID_OCR_SINGLETON = RapidOCR()
                except Exception:
                    _RAPID_OCR_SINGLETON = None
    return _RAPID_OCR_SINGLETON


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            b = f.read(65536)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


_RAPID_ORIENT_KEYWORDS = (
    "invoice", "gst", "tax", "total", "amount", "hsn", "date", "cgst", "sgst", "igst",
    "bill", "mrp", "qty", "rate", "rupees", "net", "payable", "pan", "irn", "credit",
    "discount", "taxable", "particulars", "buyer", "seller", "supplier",
)
_RAPID_HDR_Y_TOKS = ("taxinvoice", "invoiceno", "billno", "gstin", "supplier", "registeredname", "buyer", "irn")
_RAPID_FTR_Y_TOKS = ("amountinwords", "rupees", "netpayable", "grandtotal", "authorised", "authorized", "signature", "terms")


def _run_rapid_boxes(im_bgr: Any, max_dim_limit: int = 1600) -> List[Dict[str, Any]]:
    ocr = _get_rapid_ocr()
    boxes_out: List[Dict[str, Any]] = []
    if ocr is None or im_bgr is None or im_bgr.size == 0:
        return boxes_out
    ih, iw = im_bgr.shape[:2]
    if ih <= 0 or iw <= 0:
        return boxes_out
    try:
        det_img = im_bgr
        max_dim = max(ih, iw)
        limit = max(480, int(max_dim_limit or 1600))
        if max_dim > limit:
            scale = float(limit) / float(max_dim)
            det_img = cv2.resize(im_bgr, (max(1, int(iw * scale)), max(1, int(ih * scale))), interpolation=cv2.INTER_AREA)
        with _RAPID_OCR_LOCK:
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
    except Exception:
        return []
    return boxes_out


def _score_rapid_boxes(boxes: List[Dict[str, Any]]) -> Tuple[Tuple[int, int, int, int, int, int], int, int, int, float]:
    """Score RapidOCR output to pick true upright orientation across 0/90/180/270."""
    if not boxes:
        return (0, 0, 0, 0, 0, 0), 0, 0, 0, 0.0
    joined = " ".join(str(b.get("text") or "").lower() for b in boxes)
    kw_hits = sum(1 for k in _RAPID_ORIENT_KEYWORDS if k in joined)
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
        is_h = any(t in tn for t in _RAPID_HDR_Y_TOKS)
        is_f = any(t in tn for t in _RAPID_FTR_Y_TOKS)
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


def _try_remote_rapidocr(
    img_bgr: Any,
    cache_dir: Optional[Path] = None,
    *,
    known_upright: bool = False,
    max_dim_limit: int = 1600,
) -> Optional[Tuple[int, int, List[Dict[str, Any]], str]]:
    """Offload RapidOCR zone-box detection to the connected LAN GPU worker when it advertises rapidOcrReady."""
    if img_bgr is None or getattr(img_bgr, "size", 0) == 0:
        return None
    try:
        from hybrid_merger import get_remote_gpu_config

        rcfg = get_remote_gpu_config(cache_dir)
    except Exception:
        rcfg = None
    if not rcfg:
        return None
    health = rcfg.get("health") or {}
    if not bool(health.get("rapidOcrReady")):
        return None
    url = str(rcfg.get("url") or "").rstrip("/")
    if not url:
        return None
    try:
        oh, ow = img_bgr.shape[:2]
        send_img = img_bgr
        limit = max(640, int(max_dim_limit or 1600))
        if max(oh, ow) > limit:
            scale = float(limit) / float(max(oh, ow))
            send_img = cv2.resize(
                img_bgr,
                (max(1, int(ow * scale)), max(1, int(oh * scale))),
                interpolation=cv2.INTER_AREA,
            )
        ok_enc, enc_buf = cv2.imencode(".jpg", send_img, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
        if not ok_enc:
            return None
        payload = json.dumps(
            {
                "imageBase64": base64.b64encode(enc_buf.tobytes()).decode("ascii"),
                "knownUpright": bool(known_upright),
                "maxDimLimit": limit,
            }
        ).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        api_key = str(rcfg.get("apiKey") or "").strip()
        if api_key:
            headers["X-API-Key"] = api_key
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(f"{url}/v1/rapidocr/boxes", data=payload, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=45.0) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8"))
        if not data.get("ok"):
            return None
        boxes = list(data.get("boxes") or [])
        orient = str(data.get("orient") or "0")
        if orient not in ("0", "90_cw", "90_ccw", "180"):
            orient = "0"
        if not boxes:
            return None
        return ow, oh, boxes, orient
    except Exception:
        return None


def _detect_word_boxes_with_orient(
    img_path: Path,
    cache_dir: Optional[Path] = None,
    bypass_cache: bool = False,
    known_upright: bool = False,
) -> Tuple[int, int, List[Dict[str, Any]], str]:
    """Run orientation-aware RapidOCR box detection (remote LAN GPU worker first, else local CPU) with v2 SHA-256 cache."""
    img = cv2.imread(str(img_path))
    if img is None or img.size == 0:
        return 0, 0, [], "0"
    h, w = img.shape[:2]

    cache_file: Optional[Path] = None
    if cache_dir is not None:
        try:
            box_cache = Path(cache_dir) / "region_boxes"
            box_cache.mkdir(parents=True, exist_ok=True)
            cache_file = box_cache / f"{_sha256_file(img_path)}.json"
            if not bypass_cache and cache_file.is_file():
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                if int(cached.get("v") or 0) == 2 and cached.get("boxes"):
                    return (
                        int(cached.get("w") or w),
                        int(cached.get("h") or h),
                        list(cached.get("boxes") or []),
                        str(cached.get("orient") or "0"),
                    )
        except Exception:
            cache_file = None

    remote_res = _try_remote_rapidocr(img, cache_dir=cache_dir, known_upright=known_upright)
    if remote_res is not None:
        rw, rh, boxes_out, best_orient = remote_res
        if cache_file is not None and boxes_out:
            try:
                cache_file.write_text(
                    json.dumps({"v": 2, "w": rw, "h": rh, "orient": best_orient, "boxes": boxes_out}),
                    encoding="utf-8",
                )
                prune_region_box_cache(cache_file.parent)
            except Exception:
                pass
        return rw, rh, boxes_out, best_orient

    b0 = _run_rapid_boxes(img)
    sc0, kw0, read0, up0, hr0 = _score_rapid_boxes(b0)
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
            # Fast 960px orientation probe cuts 4-way CPU RapidOCR time by ~60% on rotated raw images
            bc = _run_rapid_boxes(rot_im, max_dim_limit=960) if use_fast_probe else _run_rapid_boxes(rot_im)
            scc, kwc, readc, upc, hrc = _score_rapid_boxes(bc)
            if scc > best_score:
                best_score = scc
                best_orient = cand_orient
                best_boxes = bc
                best_rot_im = rot_im
            if kwc >= 3 and readc >= 20 and upc >= 1 and hrc >= 0.60:
                break
        if best_rot_im is not None and use_fast_probe:
            full_bc = _run_rapid_boxes(best_rot_im)
            if full_bc:
                best_boxes = full_bc

    if best_orient != "0" and best_boxes:
        mapped_boxes: List[Dict[str, Any]] = []
        for b in best_boxes:
            x1, y1, x2, y2 = _reading_box_to_image(float(b["x1"]), float(b["y1"]), float(b["x2"]), float(b["y2"]), best_orient)
            mapped_boxes.append({
                "x1": x1,
                "y1": y1,
                "x2": x2,
                "y2": y2,
                "text": b["text"],
            })
        boxes_out = mapped_boxes
    else:
        boxes_out = best_boxes

    if cache_file is not None and boxes_out:
        try:
            cache_file.write_text(
                json.dumps({"v": 2, "w": w, "h": h, "orient": best_orient, "boxes": boxes_out}),
                encoding="utf-8",
            )
            prune_region_box_cache(cache_file.parent)
        except Exception:
            pass
    return w, h, boxes_out, best_orient


def _detect_word_boxes(
    img_path: Path,
    cache_dir: Optional[Path] = None,
    bypass_cache: bool = False,
) -> Tuple[int, int, List[Dict[str, Any]]]:
    """Run orientation-aware RapidOCR box detection on CPU with on-disk SHA-256 JSON cache."""
    w, h, boxes_out, _ = _detect_word_boxes_with_orient(img_path, cache_dir=cache_dir, bypass_cache=bypass_cache)
    return w, h, boxes_out


_detect_word_boxes._is_default_detect_word_boxes = True  # type: ignore[attr-defined]


def _detect_qr_box(img_path: Path) -> Optional[Tuple[float, float, float, float]]:
    img = cv2.imread(str(img_path))
    if img is None or img.size == 0:
        return None
    h, w = img.shape[:2]

    def _is_einvoice_payload(txt: str) -> bool:
        s = str(txt or "")
        return ("eyJ" in s or "SellerGstin" in s or '"Irn"' in s) and not s.lower().startswith("upi://")

    def _from_zxing_pos(pos: Any, roi_x: float, roi_y: float, roi_w: float, roi_h: float, scale: float) -> Optional[Tuple[float, float, float, float]]:
        try:
            pts_raw = (pos.top_left, pos.top_right, pos.bottom_right, pos.bottom_left)
            xs = [(roi_x + float(p.x) / max(1e-6, scale)) / max(1, w) for p in pts_raw]
            ys = [(roi_y + float(p.y) / max(1e-6, scale)) / max(1, h) for p in pts_raw]
            x1, y1 = max(0.0, min(xs)), max(0.0, min(ys))
            x2, y2 = min(1.0, max(xs)), min(1.0, max(ys))
            if x2 > x1 + 0.008 and y2 > y1 + 0.008:
                return (round(x1, 4), round(y1, 4), round(x2, 4), round(y2, 4))
        except Exception:
            pass
        return None

    try:
        import zxingcpp  # type: ignore

        for res in zxingcpp.read_barcodes(img, try_rotate=True, try_downscale=True):
            if _is_einvoice_payload(getattr(res, "text", "")):
                box = _from_zxing_pos(res.position, 0.0, 0.0, float(w), float(h), 1.0)
                if box is not None:
                    return box

        # Upscaled top-50% & right-50% ROIs recover dense NIC JWT QRs (e.g. Nilgiri CF/26-27/1681)
        rois = [
            (0, 0, w, max(64, int(h * 0.50))),
            (max(0, int(w * 0.45)), 0, w, max(64, int(h * 0.55))),
            (0, max(0, int(h * 0.50)), w, h),
        ]
        for rx1, ry1, rx2, ry2 in rois:
            crop = img[ry1:ry2, rx1:rx2]
            if crop is None or crop.size == 0:
                continue
            up2 = cv2.resize(crop, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC)
            for res in zxingcpp.read_barcodes(up2, try_rotate=True, try_downscale=True):
                if _is_einvoice_payload(getattr(res, "text", "")):
                    box = _from_zxing_pos(res.position, float(rx1), float(ry1), float(rx2 - rx1), float(ry2 - ry1), 2.0)
                    if box is not None:
                        return box
    except Exception:
        pass

    try:
        det = cv2.QRCodeDetector()
        ok, decoded, pts, _ = det.detectAndDecodeMulti(img)
        if ok and pts is not None:
            for d_str, poly in zip(decoded, pts):
                if _is_einvoice_payload(d_str):
                    xs = [float(p[0]) / max(1, w) for p in poly]
                    ys = [float(p[1]) / max(1, h) for p in poly]
                    return (
                        round(max(0.0, min(xs)), 4),
                        round(max(0.0, min(ys)), 4),
                        round(min(1.0, max(xs)), 4),
                        round(min(1.0, max(ys)), 4),
                    )
    except Exception:
        pass
    return None


def _locate_qr_authority_text_box(
    pg: Dict[str, Any],
    canonical: Dict[str, Any],
) -> Optional[Tuple[float, float, float, float]]:
    """Fallback reading-coord box around printed IRN / Ack No / Ack Date when QR barcode pixels fail."""
    irn = re.sub(r"[^0-9a-z]", "", str(canonical.get("irn") or "").strip().lower())
    ack_no = str(canonical.get("ackNo") or "").strip()
    r_boxes = pg.get("readingBoxes") or []
    hits: List[Dict[str, Any]] = []
    for rb in r_boxes:
        if rb["v1"] > 0.85:
            continue
        tn = rb["norm"]
        low = rb["low"]
        is_hit = (
            "irn" in tn
            or "ackno" in tn
            or "ackdate" in tn
            or "ackdt" in tn
            or "einvdt" in tn
            or "irndate" in tn
            or "einvoice" in tn
            or "invoicereferenceno" in tn
            or "invoicerefno" in tn
            or (len(irn) >= 20 and (irn[:12] in tn or irn[-12:] in tn))
            or (len(ack_no) >= 10 and ack_no in tn)
        )
        if is_hit and not any(k in low for k in ("irn no: na", "irn: na", "irn no: -", "irn: -")):
            hits.append(rb)
    if not hits:
        return None
    # Pull in adjacent value boxes on the same line (full IRN hex / Ack number / date)
    expanded: List[Dict[str, Any]] = list(hits)
    seen_ids = {id(b) for b in expanded}
    for hb in list(hits):
        for rb in r_boxes:
            if id(rb) in seen_ids or rb["v1"] > 0.85:
                continue
            if abs(rb["vc"] - hb["vc"]) <= 0.024 and (hb["u1"] - 0.04) <= rb["u1"] <= (hb["u1"] + 0.65):
                if not any(rj in rb["norm"] for rj in ("billto", "shipto", "buyersstate", "sellersstate", "itemname", "hsnsac")):
                    expanded.append(rb)
                    seen_ids.add(id(rb))
    # Pull in wrapped multi-line hex continuation rows right below an IRN label/value box
    for hb in list(expanded):
        if "irn" not in hb["norm"] and len(re.findall(r"[0-9a-f]", hb["norm"])) < 10:
            continue
        for rb in r_boxes:
            if id(rb) in seen_ids or rb["v1"] > 0.85:
                continue
            gap_v = rb["v1"] - hb["v2"]
            if 0.0 <= gap_v <= 0.032 and abs(rb["u1"] - hb["u1"]) <= 0.30:
                rn = rb["norm"]
                hex_like = bool(re.fullmatch(r"[0-9a-z]{6,64}", rn)) and bool(re.search(r"[0-9]", rn))
                if hex_like and not any(rj in rn for rj in ("gstin", "fssai", "pan", "billno", "invoiceno", "billdate")):
                    expanded.append(rb)
                    seen_ids.add(id(rb))
    expanded = _cluster_filter(expanded, max_v_gap=0.06, max_u_gap=0.55)
    return _union_reading_boxes(expanded, pad_u=0.008, pad_v=0.005)


def _norm_alnum(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _detect_reading_orientation(boxes: List[Dict[str, Any]], canonical: Dict[str, Any]) -> str:
    """Detect scan text orientation ('0', '90_cw', '90_ccw', '180') from box aspect + anchors."""
    if not boxes:
        return "0"

    horiz_cnt = 0
    vert_cnt = 0
    header_cx: List[float] = []
    header_cy: List[float] = []
    footer_cx: List[float] = []
    footer_cy: List[float] = []

    seller = canonical.get("seller") if isinstance(canonical.get("seller"), dict) else {}
    seller_norm = _norm_alnum(str(seller.get("name") or ""))
    seller_gstin = _norm_alnum(str(seller.get("gstin") or ""))

    for b in boxes:
        dx = max(0.0, float(b["x2"]) - float(b["x1"]))
        dy = max(0.0, float(b["y2"]) - float(b["y1"]))
        cx = 0.5 * (float(b["x1"]) + float(b["x2"]))
        cy = 0.5 * (float(b["y1"]) + float(b["y2"]))
        if dx > dy * 1.25:
            horiz_cnt += 1
        elif dy > dx * 1.25:
            vert_cnt += 1

        tn = _norm_alnum(str(b.get("text") or ""))
        if not tn:
            continue
        is_hdr = any(tok in tn for tok in _HEADER_ANCHOR_TOKENS)
        if not is_hdr and seller_gstin and seller_gstin in tn:
            is_hdr = True
        if not is_hdr and len(seller_norm) >= 6 and seller_norm[:8] in tn and "for" not in tn:
            is_hdr = True
        is_ftr = any(tok in tn for tok in _FOOTER_ANCHOR_TOKENS)
        if is_hdr and not is_ftr:
            header_cx.append(cx)
            header_cy.append(cy)
        elif is_ftr and not is_hdr:
            footer_cx.append(cx)
            footer_cy.append(cy)

    if vert_cnt > horiz_cnt * 1.15:
        hx = (sum(header_cx) / len(header_cx)) if header_cx else None
        fx = (sum(footer_cx) / len(footer_cx)) if footer_cx else None
        if hx is not None and fx is not None:
            return "90_cw" if hx >= fx else "90_ccw"
        if hx is not None:
            return "90_cw" if hx >= 0.5 else "90_ccw"
        if fx is not None:
            return "90_cw" if fx < 0.5 else "90_ccw"
        return "90_cw"

    hy = (sum(header_cy) / len(header_cy)) if header_cy else None
    fy = (sum(footer_cy) / len(footer_cy)) if footer_cy else None
    if hy is not None and fy is not None and hy > fy + 0.12:
        return "180"
    if hy is not None and fy is None and hy > 0.65:
        return "180"
    if fy is not None and hy is None and fy < 0.35:
        return "180"
    return "0"


def _orient_deg(orient: str) -> int:
    return {"0": 0, "90_ccw": 90, "180": 180, "90_cw": 270}.get(orient, 0)


def _image_box_to_reading(x1: float, y1: float, x2: float, y2: float, orient: str) -> Tuple[float, float, float, float]:
    if orient == "90_cw":
        return (y1, 1.0 - x2, y2, 1.0 - x1)
    if orient == "90_ccw":
        return (1.0 - y2, x1, 1.0 - y1, x2)
    if orient == "180":
        return (1.0 - x2, 1.0 - y2, 1.0 - x1, 1.0 - y1)
    return (x1, y1, x2, y2)


def _reading_box_to_image(u1: float, v1: float, u2: float, v2: float, orient: str) -> Tuple[float, float, float, float]:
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


def _to_reading_boxes(boxes: List[Dict[str, Any]], orient: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for b in boxes:
        raw_txt = str(b.get("text") or "").strip()
        if not raw_txt:
            continue
        u1, v1, u2, v2 = _image_box_to_reading(float(b["x1"]), float(b["y1"]), float(b["x2"]), float(b["y2"]), orient)
        out.append({
            "u1": u1,
            "v1": v1,
            "u2": u2,
            "v2": v2,
            "uc": 0.5 * (u1 + u2),
            "vc": 0.5 * (v1 + v2),
            "text": raw_txt,
            "low": raw_txt.lower(),
            "norm": _norm_alnum(raw_txt),
        })
    return out


def _compile_hsn_patterns(hsn_codes: List[str]) -> List[re.Pattern[str]]:
    pats: List[re.Pattern[str]] = []
    seen = set()
    for code in hsn_codes:
        digits = re.sub(r"[^0-9]", "", str(code or "").strip())
        if len(digits) < 4 or digits in seen:
            continue
        seen.add(digits)
        dotted_re = r"\.?".join(list(digits))
        pats.append(re.compile(rf"(?<!\d){dotted_re}(?!\d)"))
    return pats


def _compile_amount_patterns(amounts: List[float]) -> List[re.Pattern[str]]:
    pats: List[re.Pattern[str]] = []
    seen = set()
    for val in amounts:
        if val is None or abs(float(val)) <= 0.0:
            continue
        av = abs(float(val))
        s = f"{av:.2f}"
        if s in seen:
            continue
        seen.add(s)
        whole, frac = s.split(".")
        # Match 13047.32, 13,047.32, 1-decimal 212.7, or integer 12219 without substring false positives
        whole_re = ",?".join(list(whole)) if len(whole) > 3 else re.escape(whole)
        if frac == "00":
            frac_re = r"(?:\.00?)?" if av >= 10.0 else r"\.00?"
        elif frac.endswith("0"):
            frac_re = rf"\.{frac[0]}0?"
        else:
            frac_re = rf"\.{frac}"
        pats.append(re.compile(rf"(?<!\d){whole_re}{frac_re}(?!\d)"))
    return pats


def _box_is_rejected(rb: Dict[str, Any], reject_norms: Tuple[str, ...]) -> bool:
    if not reject_norms:
        return False
    tn = rb["norm"]
    return any(rej in tn for rej in reject_norms)


def _match_boxes(
    r_boxes: List[Dict[str, Any]],
    *,
    v_range: Tuple[float, float] = (0.0, 1.0),
    u_range: Tuple[float, float] = (0.0, 1.0),
    exact_norms: Optional[List[str]] = None,
    phrase_norms: Optional[List[str]] = None,
    word_tokens: Optional[List[str]] = None,
    regex_patterns: Optional[List[re.Pattern[str]]] = None,
    reject_norms: Tuple[str, ...] = (),
) -> List[Dict[str, Any]]:
    ex_clean = [n for n in (exact_norms or []) if len(n) >= 3]
    ph_clean = [n for n in (phrase_norms or []) if len(n) >= 3]
    wt_clean = [w for w in (word_tokens or []) if len(w) >= 4]
    re_list = list(regex_patterns or [])

    matched: List[Dict[str, Any]] = []
    for rb in r_boxes:
        if not (v_range[0] <= rb["vc"] <= v_range[1] and u_range[0] <= rb["uc"] <= u_range[1]):
            continue
        if _box_is_rejected(rb, reject_norms):
            continue
        tn = rb["norm"]
        low = rb["low"]
        hit = False
        if ex_clean and any(ex in tn for ex in ex_clean):
            hit = True
        elif ph_clean and any(ph in tn for ph in ph_clean):
            hit = True
        elif wt_clean and any(re.search(rf"(?<![a-z0-9]){re.escape(wt)}(?![a-z0-9])", low) for wt in wt_clean):
            hit = True
        elif re_list and any(pat.search(rb["text"]) for pat in re_list):
            hit = True
        if hit:
            matched.append(rb)
    return matched


def _cluster_filter(
    boxes: List[Dict[str, Any]],
    *,
    max_v_gap: float = 0.14,
    max_u_gap: float = 0.25,
    prefer_v_high: bool = False,
) -> List[Dict[str, Any]]:
    """Keep the densest spatial cluster along vertical/horizontal gaps so duplicate tokens don't stretch boxes."""
    if len(boxes) <= 2:
        return boxes
    ordered = sorted(boxes, key=lambda b: b["vc"], reverse=prefer_v_high)
    clusters: List[List[Dict[str, Any]]] = [[ordered[0]]]
    for b in ordered[1:]:
        prev_cluster = clusters[-1]
        v_dists = [abs(b["vc"] - p["vc"]) for p in prev_cluster]
        if min(v_dists) <= max_v_gap:
            prev_cluster.append(b)
        else:
            clusters.append([b])
    best = max(clusters, key=lambda c: len(c))
    if len(best) <= 2:
        return best

    # Also prune single distant horizontal outliers within the vertical band
    u_ord = sorted(best, key=lambda b: b["uc"])
    u_clusters: List[List[Dict[str, Any]]] = [[u_ord[0]]]
    for b in u_ord[1:]:
        if b["u1"] - u_clusters[-1][-1]["u2"] <= max_u_gap:
            u_clusters[-1].append(b)
        else:
            u_clusters.append([b])
    return max(u_clusters, key=lambda c: len(c))


def _union_reading_boxes(
    boxes: List[Dict[str, Any]],
    pad_u: float = 0.012,
    pad_v: float = 0.010,
) -> Optional[Tuple[float, float, float, float]]:
    if not boxes:
        return None
    u1 = max(0.0, min(b["u1"] for b in boxes) - pad_u)
    v1 = max(0.0, min(b["v1"] for b in boxes) - pad_v)
    u2 = min(1.0, max(b["u2"] for b in boxes) + pad_u)
    v2 = min(1.0, max(b["v2"] for b in boxes) + pad_v)
    return (round(u1, 4), round(v1, 4), round(u2, 4), round(v2, 4))


def _expand_party_column(
    anchors: List[Dict[str, Any]],
    r_boxes: List[Dict[str, Any]],
    *,
    v_floor: float,
    v_ceil: float,
    exclude_boxes: List[Dict[str, Any]],
    max_expand_down: float = 0.12,
    pad_v: float = 0.006,
) -> Optional[Tuple[float, float, float, float]]:
    """Expand a matched party/header anchor set cleanly along its own column without leaking into neighbors."""
    base = _union_reading_boxes(anchors, pad_u=0.010, pad_v=pad_v)
    if base is None:
        return None
    au1, av1, au2, av2 = base
    ex_set = {id(b) for b in exclude_boxes}
    # Find nearest excluded box to left/right (same horizontal band) AND top/bottom (overlapping horizontal span)
    u_left_limit = 0.0
    u_right_limit = 1.0
    v_top_limit = max(v_floor, av1 - 0.025)
    v_bot_limit = min(v_ceil, av2 + max_expand_down)
    for eb in exclude_boxes:
        if eb["vc"] > v_ceil + 0.02 or eb["vc"] < v_floor - 0.02:
            continue
        h_overlap = min(eb["u2"], au2) - max(eb["u1"], au1)
        v_overlap = min(eb["v2"], av2) - max(eb["v1"], av1)
        if h_overlap > 0.015:
            if eb["v1"] >= av2 - 0.006:
                v_bot_limit = min(v_bot_limit, eb["v1"] - 0.004)
            elif eb["v2"] <= av1 + 0.006:
                v_top_limit = max(v_top_limit, eb["v2"] + 0.004)
            elif v_overlap <= 0.015:
                continue
        if v_overlap > 0.008 or (eb["vc"] >= av1 - 0.02 and eb["vc"] <= av2 + 0.02):
            if eb["u1"] >= au2 - 0.01:
                u_right_limit = min(u_right_limit, eb["u1"] - 0.005)
            elif eb["u2"] <= au1 + 0.01:
                u_left_limit = max(u_left_limit, eb["u2"] + 0.005)

    # Stay tight to anchor column width so neighbor multi-line text cannot be pulled into adjacent column
    col_u1 = max(u_left_limit, au1 - 0.025)
    col_u2 = min(u_right_limit, au2 + 0.035)
    if col_u2 <= col_u1:
        col_u1, col_u2 = au1, au2
    if v_bot_limit <= v_top_limit:
        v_top_limit, v_bot_limit = av1, av2

    col_boxes = list(anchors)
    for rb in r_boxes:
        if id(rb) in ex_set:
            continue
        if not (v_top_limit <= rb["vc"] <= v_bot_limit):
            continue
        if rb["u1"] >= col_u1 - 0.004 and rb["u2"] <= col_u2 + 0.008:
            if not _box_is_rejected(rb, ("taxinvoice", "originalforrecipient", "ewaybill", "gstinvoice")):
                col_boxes.append(rb)
    uv = _union_reading_boxes(col_boxes, pad_u=0.008, pad_v=pad_v)
    if uv is None:
        return None
    u1, v1, u2, v2 = uv
    v1 = max(v_floor, v1)
    v2 = min(v_ceil, v2)
    if v2 <= v1:
        v2 = min(v_ceil, v1 + 0.02)
    return (round(u1, 4), round(v1, 4), round(u2, 4), round(v2, 4))


def _pull_same_row_values(
    anchors: List[Dict[str, Any]],
    r_boxes: List[Dict[str, Any]],
    *,
    exclude_boxes: List[Dict[str, Any]],
    exclude_block_boxes: Optional[List[Dict[str, Any]]] = None,
    max_right_gap: float = 0.58,
    max_left_gap: float = 0.25,
    reject_norms: Tuple[str, ...] = (),
) -> List[Dict[str, Any]]:
    """Attach values/labels lying on the exact same horizontal line without crossing neighbor anchors."""
    if not anchors:
        return []
    out = list(anchors)
    seen = {id(b) for b in out}
    ex_set = {id(b) for b in exclude_boxes}
    blk_boxes = exclude_block_boxes if exclude_block_boxes is not None else ()
    for a in anchors:
        # Stop at same-row exclude boxes AND at nearby clustered neighbor blocks (prevents leaping blank gaps across neighbor tables)
        row_right_stop = 1.0
        row_left_stop = 0.0
        for eb in exclude_boxes:
            if abs(eb["vc"] - a["vc"]) <= 0.018:
                if eb["u1"] >= a["u2"] - 0.005:
                    row_right_stop = min(row_right_stop, eb["u1"] - 0.004)
                elif eb["u2"] <= a["u1"] + 0.005:
                    row_left_stop = max(row_left_stop, eb["u2"] + 0.004)
        for eb in blk_boxes:
            if abs(eb["vc"] - a["vc"]) <= 0.060:
                if eb["u1"] >= a["u2"] - 0.005:
                    row_right_stop = min(row_right_stop, eb["u1"] - 0.004)
                elif eb["u2"] <= a["u1"] + 0.005:
                    row_left_stop = max(row_left_stop, eb["u2"] + 0.004)
        for rb in r_boxes:
            rid = id(rb)
            if rid in seen or rid in ex_set:
                continue
            if abs(rb["vc"] - a["vc"]) > 0.016:
                continue
            if _box_is_rejected(rb, reject_norms):
                continue
            if rb["u1"] >= a["u2"] - 0.008 and rb["u1"] <= min(row_right_stop, a["u2"] + max_right_gap):
                if rb["u2"] <= row_right_stop + 0.006:
                    out.append(rb)
                    seen.add(rid)
            elif rb["u2"] <= a["u1"] + 0.008 and rb["u2"] >= max(row_left_stop, a["u1"] - max_left_gap):
                if rb["u1"] >= row_left_stop - 0.006:
                    out.append(rb)
                    seen.add(rid)
    return out


def _trim_overlapping_regions(
    boxes_by_name: Dict[str, Optional[Tuple[float, float, float, float]]],
    anchors_by_name: Dict[str, List[Dict[str, Any]]],
    pairs: List[Tuple[str, str]],
    *,
    gap: float = 0.004,
) -> None:
    """Resolve accidental box overlaps cleanly without slicing through either region's core anchors."""
    for left_name, right_name in pairs:
        b1 = boxes_by_name.get(left_name)
        b2 = boxes_by_name.get(right_name)
        if b1 is None or b2 is None:
            continue
        ix = min(b1[2], b2[2]) - max(b1[0], b2[0])
        iy = min(b1[3], b2[3]) - max(b1[1], b2[1])
        if ix <= 0.002 or iy <= 0.002:
            continue
        a1 = anchors_by_name.get(left_name) or []
        a2 = anchors_by_name.get(right_name) or []
        a1_l = min((b["u1"] for b in a1), default=b1[0])
        a1_r = max((b["u2"] for b in a1), default=b1[2])
        a1_t = min((b["v1"] for b in a1), default=b1[1])
        a1_b = max((b["v2"] for b in a1), default=b1[3])
        a2_l = min((b["u1"] for b in a2), default=b2[0])
        a2_r = max((b["u2"] for b in a2), default=b2[2])
        a2_t = min((b["v1"] for b in a2), default=b2[1])
        a2_b = max((b["v2"] for b in a2), default=b2[3])

        v_disjoint = (a1_b <= a2_t + 0.025) or (a2_b <= a1_t + 0.025)
        u_disjoint = (a1_r <= a2_l + 0.015) or (a2_r <= a1_l + 0.015)

        if v_disjoint and not u_disjoint:
            split_v = True
        elif u_disjoint and not v_disjoint:
            split_v = False
        elif v_disjoint and u_disjoint:
            gap_v = max(a2_t - a1_b, a1_t - a2_b)
            gap_u = max(a2_l - a1_r, a1_l - a2_r)
            split_v = gap_v >= gap_u
        else:
            split_v = iy <= ix

        if split_v:
            if a1_t + a1_b <= a2_t + a2_b:
                v_split = 0.5 * (max(a1_b, min(b1[3], a1_b + 0.006)) + min(a2_t, max(b2[1], a2_t - 0.006)))
                new_b1_b = round(max(b1[1] + 0.012, min(b1[3], v_split - 0.5 * gap)), 4)
                new_b2_t = round(min(b2[3] - 0.012, max(b2[1], v_split + 0.5 * gap)), 4)
                if new_b1_b > b1[1] and new_b2_t < b2[3]:
                    boxes_by_name[left_name] = (b1[0], b1[1], b1[2], new_b1_b)
                    boxes_by_name[right_name] = (b2[0], new_b2_t, b2[2], b2[3])
            else:
                v_split = 0.5 * (max(a2_b, min(b2[3], a2_b + 0.006)) + min(a1_t, max(b1[1], a1_t - 0.006)))
                new_b2_b = round(max(b2[1] + 0.012, min(b2[3], v_split - 0.5 * gap)), 4)
                new_b1_t = round(min(b1[3] - 0.012, max(b1[1], v_split + 0.5 * gap)), 4)
                if new_b2_b > b2[1] and new_b1_t < b1[3]:
                    boxes_by_name[right_name] = (b2[0], b2[1], b2[2], new_b2_b)
                    boxes_by_name[left_name] = (b1[0], new_b1_t, b1[2], b1[3])
        else:
            if a1_l + a1_r <= a2_l + a2_r:
                u_split = 0.5 * (min(b1[2], max(a1_r, b1[0] + 0.02)) + max(b2[0], min(a2_l, b2[2] - 0.02)))
                if a1_r <= a2_l + 0.01:
                    u_split = max(a1_r + 0.001, min(a2_l - 0.001, u_split))
                new_b1_r = round(max(b1[0] + 0.02, min(b1[2], u_split - 0.5 * gap)), 4)
                new_b2_l = round(min(b2[2] - 0.02, max(b2[0], u_split + 0.5 * gap)), 4)
                if new_b1_r > b1[0] and new_b2_l < b2[2]:
                    boxes_by_name[left_name] = (b1[0], b1[1], new_b1_r, b1[3])
                    boxes_by_name[right_name] = (new_b2_l, b2[1], b2[2], b2[3])
            else:
                u_split = 0.5 * (min(b2[2], max(a2_r, b2[0] + 0.02)) + max(b1[0], min(a1_l, b1[2] - 0.02)))
                if a2_r <= a1_l + 0.01:
                    u_split = max(a2_r + 0.001, min(a1_l - 0.001, u_split))
                new_b2_r = round(max(b2[0] + 0.02, min(b2[2], u_split - 0.5 * gap)), 4)
                new_b1_l = round(min(b1[2] - 0.02, max(b1[0], u_split + 0.5 * gap)), 4)
                if new_b2_r > b2[0] and new_b1_l < b1[2]:
                    boxes_by_name[right_name] = (b2[0], b2[1], new_b2_r, b2[3])
                    boxes_by_name[left_name] = (new_b1_l, b1[1], b1[2], b1[3])


_COMMON_PLACE_WORDS = {
    "tumkur", "tumakuru", "bengaluru", "bangalore", "karnataka", "india", "apmc", "apmcyard",
    "road", "mainroad", "cross", "nagar", "colony", "market", "bazaar", "street", "floor",
}


def _find_table_header_band(r_boxes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    strong_phrases = [
        "slno", "srno", "sno", "itemdescription", "itemname", "skudescription",
        "descriptionofgoods", "descriptionsofgoods", "productname", "productdescription",
        "particulars", "hsncode", "hsnsac", "grossamt", "rateinr", "mrpinr",
        "casepcs", "discamt", "taxableamt", "taxablevalue", "salval", "netamt",
    ]
    weak_tokens = ["sl", "hsn", "qty", "quantity", "uom", "mrp", "rate", "item", "gross", "taxable", "amount"]
    bad_row_norms = _TABLE_FOOTER_REJECT + (
        "taxinvoice", "billto", "billedto", "gstin", "invoiceno", "billno", "materialvalue",
        "statename", "statecode", "buyersstate", "sellersstate", "karnataka", "tumkur", "email",
        "taxsummary", "hsnsummary", "hsnwisesummary",
    )

    candidates = []
    for rb in r_boxes:
        if not (0.12 <= rb["vc"] <= 0.56):
            continue
        if _box_is_rejected(rb, bad_row_norms):
            continue
        tn = rb["norm"]
        low = rb["low"]
        is_strong = any(ph in tn for ph in strong_phrases)
        is_weak = is_strong or any(re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", low) for w in weak_tokens)
        if is_weak:
            candidates.append((rb, is_strong))

    if not candidates:
        return []

    candidates.sort(key=lambda item: item[0]["vc"])
    bands: List[List[Tuple[Dict[str, Any], bool]]] = []
    for item in candidates:
        placed = False
        for band in bands:
            band_v = sum(x[0]["vc"] for x in band) / len(band)
            if abs(item[0]["vc"] - band_v) <= 0.038:
                band.append(item)
                placed = True
                break
        if not placed:
            bands.append([item])

    # Choose the topmost qualifying header band in the upper-middle document region
    for band in bands:
        boxes_b = [x[0] for x in band]
        strong_cnt = sum(1 for x in band if x[1])
        u_span = max(b["u2"] for b in boxes_b) - min(b["u1"] for b in boxes_b)
        if u_span >= 0.20 and (strong_cnt >= 1 and len(boxes_b) >= 2 or len(boxes_b) >= 4):
            # Include any remaining column-header boxes inside this horizontal header strip (e.g. second header line)
            strong_vc = min((x[0]["vc"] for x in band if x[1]), default=min(b["vc"] for b in boxes_b))
            v_lo = min(b["v1"] for b in boxes_b) - 0.004
            v_hi = max(b["v2"] for b in boxes_b) + 0.025
            full_band = list(boxes_b)
            seen = {id(b) for b in full_band}
            for rb in r_boxes:
                if id(rb) in seen or _box_is_rejected(rb, bad_row_norms):
                    continue
                if v_lo <= rb["vc"] <= v_hi and 0.02 <= rb["uc"] <= 0.96:
                    # Do not grab Buyer address / State Code line above strong header tokens
                    if rb["vc"] >= strong_vc - 0.012:
                        full_band.append(rb)
                        seen.add(id(rb))
            return full_band
    return []


def _locate_table_band_and_box(
    r_boxes: List[Dict[str, Any]],
    canonical: Dict[str, Any],
) -> Tuple[Optional[Tuple[float, float, float, float]], float, float]:
    rows = canonical.get("rows") or []
    hsn_pats = _compile_hsn_patterns([str(r.get("hsnSac") or "") for r in rows[:12]])
    amt_vals: List[float] = []
    desc_tokens: List[str] = []
    for rw in rows[:16]:
        for fld in ("taxable", "lineTotal", "rate", "mrp"):
            v = float(rw.get(fld) or 0.0)
            if v > 0.0:
                amt_vals.append(v)
        for tok in re.findall(r"[a-z]{4,}", str(rw.get("description") or "").lower()):
            if tok not in _ITEM_STOP_WORDS and tok not in desc_tokens:
                desc_tokens.append(tok)

    # 1) Table header band
    hdr_matches = _find_table_header_band(r_boxes)
    v_tbl_top_anchor = min((b["v1"] for b in hdr_matches), default=0.0)
    v_hdr_bot = max((b["v2"] for b in hdr_matches), default=0.0)

    # 2) Detect summary/footer dividers strictly below table header + first item buffer
    summary_start_phrases = [
        "materialvalue", "schemediscount", "discountallowed", "lessdiscount", "discamt",
        "taxsummary", "hsnsummary", "netpayable", "netamountpayable", "netinvoice",
        "grandtotal", "amountchargeable", "amountinwords", "goodscannotbesold",
        "totalscheme", "otherdisc", "dbdisc", "specialdisc", "roundoff", "crnote", "creditnote",
    ]
    seller_norm = _norm_alnum(str((canonical.get("seller") or {}).get("name") or ""))
    if len(seller_norm) >= 6:
        summary_start_phrases.append("for" + seller_norm[:6])

    footer_dividers = _match_boxes(
        r_boxes,
        v_range=(max(0.24, (v_hdr_bot if hdr_matches else 0.18) + 0.03), 0.95),
        phrase_norms=summary_start_phrases,
    )
    sub_early = _match_boxes(
        r_boxes,
        v_range=(max(0.24, (v_hdr_bot if hdr_matches else 0.18) + 0.03), 0.88),
        phrase_norms=["subtotal", "grossgsttotals", "total"],
        reject_norms=_TABLE_FOOTER_REJECT + ("noofitems", "totalamt", "totaltax", "totalscheme"),
    )
    # Only use "total" (exact word) when it is on the left/subtotal line, not "Total Amt" or "HSN total"
    sub_early = [
        b for b in sub_early
        if "subtotal" in b["norm"] or "grossgsttotal" in b["norm"] or b["norm"] == "total"
    ]
    div_v_stop = min((b["v1"] for b in footer_dividers), default=0.88)
    v_body_max = min(0.88, div_v_stop - 0.003)

    # 3) Item body matches across ALL item rows (never collapse multi-row table to 1 row via _cluster_filter)
    body_search_min = max(0.14, v_hdr_bot - 0.005) if hdr_matches else 0.18
    body_matches = _match_boxes(
        r_boxes,
        v_range=(body_search_min, v_body_max),
        word_tokens=desc_tokens[:24],
        regex_patterns=hsn_pats + _compile_amount_patterns(amt_vals),
        reject_norms=_TABLE_FOOTER_REJECT + ("gstin", "discountallowed", "lessdiscount", "schemediscount"),
    )
    # Exclude stray footer words like standalone small rates/GST% that fell below a huge empty gap
    body_sorted = sorted(body_matches, key=lambda b: b["v1"])
    kept_body: List[Dict[str, Any]] = []
    if body_sorted:
        cur_bot = v_hdr_bot if hdr_matches else body_sorted[0]["v2"]
        for b in body_sorted:
            if not kept_body:
                if hdr_matches and b["v1"] - v_hdr_bot > 0.20:
                    continue
                kept_body.append(b)
                cur_bot = max(cur_bot, b["v2"])
            elif b["v1"] - cur_bot <= 0.16:
                kept_body.append(b)
                cur_bot = max(cur_bot, b["v2"])
            else:
                break

    # Include Sub Total row ONLY if it sits right beneath the last item row (<= 0.06 gap), not half a page down
    kept_sub: List[Dict[str, Any]] = []
    if sub_early:
        ref_bot = max((b["v2"] for b in kept_body), default=v_hdr_bot)
        for sb in sorted(sub_early, key=lambda x: x["v1"]):
            if sb["v1"] <= v_body_max and (sb["v1"] - ref_bot) <= 0.06:
                kept_sub.append(sb)
                break

    seeds = hdr_matches + kept_body + kept_sub
    if seeds:
        v_top = v_tbl_top_anchor if hdr_matches else min(b["v1"] for b in seeds)
        v_bot = min(v_body_max, max(b["v2"] for b in seeds))
        u_min = min(b["u1"] for b in seeds)
        u_max = max(b["u2"] for b in seeds)
        # Pull all cells in full table rows [v_top .. v_bot] so Sl.No and rightmost Amount columns are never clipped
        full_tbl = list(seeds)
        seen = {id(b) for b in full_tbl}
        for rb in r_boxes:
            if id(rb) in seen:
                continue
            if v_top - 0.002 <= rb["v1"] and v_top - 0.003 <= rb["vc"] <= v_bot + 0.004:
                if not _box_is_rejected(rb, _TABLE_FOOTER_REJECT + ("gstin", "statename", "statecode", "buyersstate", "sellersstate", "karnataka", "discountallowed", "lessdiscount", "schemediscount")):
                    if rb["uc"] >= u_min - 0.25 and rb["uc"] <= u_max + 0.25:
                        full_tbl.append(rb)
                        seen.add(id(rb))
        tbl_uv = _union_reading_boxes(full_tbl, pad_u=0.010, pad_v=0.006)
        if tbl_uv is not None:
            return tbl_uv, tbl_uv[1], tbl_uv[3]

    return None, 0.26, 0.65


def _build_agent_provenance(
    ag: str,
    *,
    engine_used: str,
    dispatched: List[str],
    agent_notes: Dict[str, Any],
    audit_by_cat: Dict[str, Dict[str, Any]],
    two_stage: Dict[str, Any],
    supplier_memory: Dict[str, Any],
    qr_info: Dict[str, Any],
    table_helper_assisted: bool,
    table_helper_model: str,
    qwen_escalated: bool,
) -> Tuple[str, str, str, str]:
    """Build real, non-fabricated (extractedBy, subAgent, childAgent, provenanceChain) labels."""
    eng_clean = (engine_used or "").strip()
    if "Qwen3-VL" in eng_clean and "LightOnOCR" not in eng_clean:
        base_eng = "Qwen3-VL-4B"
    elif "LightOnOCR-2-1B-P2-Cached" in eng_clean:
        base_eng = "LightOnOCR-2-1B-P2 (Cached)"
    elif "LightOnOCR" in eng_clean:
        base_eng = "LightOnOCR-2-1B-P2"
    elif eng_clean:
        base_eng = eng_clean
    else:
        base_eng = "OCR Engine"

    note = agent_notes.get(ag) if isinstance(agent_notes.get(ag), dict) else {}
    has_qr_einv = bool((qr_info or {}).get("einvoice"))
    extracted_by = base_eng

    if ag == "qr_authority":
        extracted_by = "NIC e-Invoice QR" if has_qr_einv else "Not Detected"
    elif ag == "supplier_identity":
        parts = []
        if has_qr_einv and (qr_info.get("einvoice") or {}).get("SellerGstin"):
            parts.append("NIC QR")
        parts.append(base_eng)
        if note.get("usedMemory") or supplier_memory.get("profileFound"):
            parts.append("Supplier Memory")
        extracted_by = " + ".join(parts)
    elif ag == "buyer_direction":
        extracted_by = f"NIC QR + {base_eng}" if (has_qr_einv and (qr_info.get("einvoice") or {}).get("BuyerGstin")) else base_eng
    elif ag == "invoice_header":
        extracted_by = f"NIC QR + {base_eng}" if (has_qr_einv and (qr_info.get("einvoice") or {}).get("DocNo")) else base_eng
    elif ag == "line_items":
        extras: List[str] = [base_eng]
        if table_helper_assisted or "GLM-TableHelper" in eng_clean:
            extras.append(table_helper_model or "GLM-OCR TableHelper")
        if qwen_escalated or "Qwen3-VL" in eng_clean:
            extras.append("Qwen3-VL-4B")
        extracted_by = " + ".join(dict.fromkeys(extras))
    elif ag == "hsn_classification":
        if int(note.get("repairedFromMemory") or 0) > 0:
            extracted_by = f"{base_eng} + HSN Memory"
    else:
        if qwen_escalated or "Qwen3-VL" in eng_clean:
            extracted_by = f"{base_eng} + Qwen3-VL-4B"

    if "UserRegionReOCR" in eng_clean and ag in note.get("_userReocrAgents", []):
        extracted_by = "User Region Re-OCR"

    if dispatched:
        sub_agent = f"{ag} (Category Sub-Agent)" if ag in dispatched else f"{ag} (Parser Fallback)"
    else:
        sub_agent = f"{ag} (Canonical Parser)"

    ch = audit_by_cat.get(ag)
    if ch is not None:
        ch_name = str(ch.get("agentName") or f"audit_{ag}")
        st = "PASS" if ch.get("passed", True) else "ISSUE"
        ms = ch.get("elapsedMs")
        ms_s = f" · {ms:.2f}ms" if isinstance(ms, (int, float)) else ""
        child_agent = f"{ch_name} [{st}{ms_s}]"
    else:
        child_agent = f"audit_{ag} [Not Run]"

    if two_stage.get("stage2AiCrossChecked") and ag in ("supplier_identity", "buyer_direction", "invoice_header", "tax_summary_slab", "totals_words"):
        child_agent += f" + Stage2({two_stage.get('stage2Model') or 'Qwen'})"
    elif two_stage.get("stage2Method") == "stage1_unanimous_fast_pass" and ag != "qr_authority":
        child_agent += " + Fast-Pass"

    chain = f"Engine: {extracted_by} -> Sub-Agent: {sub_agent} -> Child Audit: {child_agent}"
    return extracted_by, sub_agent, child_agent, chain


def _cluster_boxes_into_lines(r_boxes: List[Dict[str, Any]], max_v_diff: float = 0.013) -> List[Dict[str, Any]]:
    """Group reading-space word boxes into sorted horizontal lines."""
    if not r_boxes:
        return []
    ordered = sorted(r_boxes, key=lambda b: (b["vc"], b["u1"]))
    raw_lines: List[List[Dict[str, Any]]] = []
    for b in ordered:
        v_tol = max(max_v_diff, 0.55 * max(0.012, float(b["v2"]) - float(b["v1"])))
        placed = False
        for ln in reversed(raw_lines[-6:]):
            avg_vc = sum(x["vc"] for x in ln) / len(ln)
            if abs(b["vc"] - avg_vc) <= v_tol:
                ln.append(b)
                placed = True
                break
        if not placed:
            raw_lines.append([b])

    lines: List[Dict[str, Any]] = []
    for ln in raw_lines:
        ln.sort(key=lambda b: b["u1"])
        txt = " ".join(str(b.get("text") or "").strip() for b in ln if str(b.get("text") or "").strip())
        lines.append({
            "u1": min(b["u1"] for b in ln),
            "v1": min(b["v1"] for b in ln),
            "u2": max(b["u2"] for b in ln),
            "v2": max(b["v2"] for b in ln),
            "vc": sum(b["vc"] for b in ln) / len(ln),
            "boxes": ln,
            "text": txt,
            "low": txt.lower(),
            "norm": _norm_alnum(txt),
        })
    return lines


def _detect_secondary_tax_table_bounds(
    lines: List[Dict[str, Any]],
    v_after: float,
) -> Optional[Tuple[float, float, float, float]]:
    """Detect separate HSN Tax Summary table printed beneath the main item table (e.g. Sree Vinayaka, Nilgiri, SK)."""
    hdr_idx: Optional[int] = None
    for idx, ln in enumerate(lines):
        if ln["v1"] < v_after:
            continue
        low = ln["low"]
        norm = ln["norm"]
        has_tax_hdr = (
            ("hsn" in low or "sac" in low or "rate%" in low or "taxdesc" in norm)
            and any(k in norm for k in ("taxable", "cgst", "sgst", "igst", "totaltax", "taxamt", "gstamt", "tax%"))
            and not any(k in norm for k in ("qty", "mrp", "itemname", "itemdesc", "descriptionofgoods", "particulars", "slno", "srno", "sno"))
        )
        if has_tax_hdr:
            hdr_idx = idx
            break
        if any(k in norm for k in ("taxsummary", "hsnsummary", "hsnwisesummary", "gstsummary")):
            hdr_idx = idx
            break

    if hdr_idx is None:
        return None

    hdr_ln = lines[hdr_idx]
    # Narrow horizontal span to the tax-summary columns (exclude unrelated right-column discounts/Signature)
    tax_col_boxes = [
        b for b in hdr_ln["boxes"]
        if any(k in b["norm"] for k in ("hsn", "sac", "tax", "cgst", "sgst", "igst", "rate", "amt", "desc", "value", "summary", "gst"))
    ] or list(hdr_ln["boxes"])
    hdr_u_lo = max(0.0, min(b["u1"] for b in tax_col_boxes) - 0.015)
    hdr_u_hi = min(1.0, max(b["u2"] for b in tax_col_boxes) + 0.015)
    tbl_boxes: List[Dict[str, Any]] = list(tax_col_boxes)
    end_stop_re = re.compile(
        r"\b(?:amount\s*(?:in\s*words|chargeable)|in\s*words\b|tax\s*amount\s*\(in\s*words\)|reverse\s*charge|"
        r"bank\s*details|declaration|authorised|authorized|terms\s*&|total\s*save\s*bill)\b",
        re.IGNORECASE,
    )
    for ln in lines[hdr_idx + 1:]:
        if ln["v1"] - max(b["v2"] for b in tbl_boxes) > 0.048:
            break
        low = ln["low"]
        in_col_boxes = [b for b in ln["boxes"] if (hdr_u_lo - 0.008) <= b["uc"] <= (hdr_u_hi + 0.012)]
        in_col_raw = " ".join(b["low"] for b in in_col_boxes)
        in_col_txt = " ".join(b["norm"] for b in in_col_boxes)
        if end_stop_re.search(in_col_raw):
            break
        sub_boxes = [
            b for b in in_col_boxes
            if not re.search(r"\b(?:net\s*amount|grand\s*total|balance|received|bank\s*name|a/c\s*no|ifsc|signature|total\s*qty|scheme|disc|tcs|bng)\b", b["low"])
        ]
        if not sub_boxes:
            if any(k in in_col_txt for k in ("scheme", "tradedisc", "cashdisc", "tcs")):
                break
            if len(tbl_boxes) > len(tax_col_boxes):
                break
            continue
        has_digits = any(re.search(r"\d", b["text"]) for b in sub_boxes)
        is_subhdr = any(k in in_col_txt for k in ("amt", "rate", "taxable", "cgst", "sgst", "igst", "total", "hsn", "taxdesc"))
        if not has_digits and not is_subhdr:
            if len(tbl_boxes) > len(tax_col_boxes):
                break
            continue
        tbl_boxes.extend(sub_boxes)
        if re.search(r"(?:^|\s)total\s*[\d,]+", in_col_raw) and "total qty" not in in_col_raw:
            break

    if len(tbl_boxes) <= len(tax_col_boxes):
        return None
    return _union_reading_boxes(tbl_boxes, pad_u=0.010, pad_v=0.008)


def _find_footer_divider_v(r_boxes: List[Dict[str, Any]], lines: List[Dict[str, Any]], v_hdr_bot: float) -> float:
    """Locate earliest summary/footer divider below item rows (strictly excluding table headers & item lines)."""
    candidates: List[float] = []
    for ln in lines:
        if ln["v1"] <= v_hdr_bot + 0.020:
            continue
        low = ln["low"]
        norm = ln["norm"]
        if re.search(
            r"\b(?:no\.?\s*of\s*items|material\s*value|scheme\s*discount\s*details|total\s*scheme\s*discount|"
            r"tax\s*summary|tax\s*desc|hsn\s*(?:wise\s*)?summary|output\s*(?:cgst|sgst|igst)|"
            r"net\s*invoice\s*amount|net\s*amount\s*payable|grand\s*total|sub\s*total|subtotal)\b",
            low,
        ):
            candidates.append(ln["v1"])
        elif re.match(r"^\s*(?:cgst|sgst|igst)\b(?:\s*@|\s+\d)", low):
            candidates.append(ln["v1"])
        elif "netamt" in norm and ln["v1"] > 0.48:
            candidates.append(ln["v1"])
    sec_tbl = _detect_secondary_tax_table_bounds(lines, v_hdr_bot + 0.020)
    if sec_tbl is not None:
        candidates.append(sec_tbl[1])
    return min(candidates) if candidates else 0.90


def _locate_primary_table_for_index(
    r_boxes: List[Dict[str, Any]],
    lines: List[Dict[str, Any]],
    canonical: Optional[Dict[str, Any]] = None,
) -> Optional[Tuple[float, float, float, float]]:
    canon = canonical or {}
    tbl_uv, v_top, v_bot = _locate_table_band_and_box(r_boxes, canon)
    hdr_boxes = _find_table_header_band(r_boxes)
    hdr_bot = max((b["v2"] for b in hdr_boxes), default=(v_top + 0.03 if hdr_boxes else 0.34))
    hdr_top = min((b["v1"] for b in hdr_boxes), default=v_top)

    div_v = _find_footer_divider_v(r_boxes, lines, hdr_bot)
    # Include full horizontal header span on table header band (e.g. left S No | HSN Code + right Net Amt)
    if hdr_boxes:
        hdr_vc = sum(b["vc"] for b in hdr_boxes) / len(hdr_boxes)
        for rb in r_boxes:
            if (min(hdr_top, hdr_vc - 0.024) <= rb["vc"] <= max(hdr_bot, hdr_vc + 0.024)) and 0.01 <= rb["uc"] <= 0.98:
                if any(k in rb["norm"] for k in ("sno", "slno", "srno", "hsncode", "hsnsac", "hsn", "item", "desc", "mrp", "qty", "rate", "disc", "taxable", "gst", "amt", "netamt")):
                    if rb not in hdr_boxes and not _box_is_rejected(rb, ("ordertype", "statename", "buyersstate", "sellersstate")):
                        hdr_boxes.append(rb)
        hdr_top = min(b["v1"] for b in hdr_boxes)
        hdr_bot = max(b["v2"] for b in hdr_boxes)

    # Handle creased/failed row extraction (rows == 0) using header + horizontal line geometry
    if (tbl_uv is None or not (canon.get("rows") or [])) and hdr_boxes:
        item_band_boxes = list(hdr_boxes)
        for ln in lines:
            if ln["v1"] >= hdr_bot - 0.006 and ln["vc"] < div_v - 0.002:
                has_digit = any(re.search(r"\d", b["text"]) for b in ln["boxes"])
                if has_digit and not re.search(r"\b(?:state\s*name|buyers\s*state|bill\s*to|order\s*type|tax\s*desc)\b", ln["low"]):
                    item_band_boxes.extend(ln["boxes"])
        if len(item_band_boxes) > len(hdr_boxes):
            return _union_reading_boxes(item_band_boxes, pad_u=0.012, pad_v=0.008)
        return _union_reading_boxes(hdr_boxes, pad_u=0.012, pad_v=0.008)

    if tbl_uv is not None:
        clamped_v1 = max(hdr_top - 0.006 if hdr_boxes else tbl_uv[1], tbl_uv[1])
        clamped_v2 = min(tbl_uv[3], max(clamped_v1 + 0.035, div_v - 0.004))
        for ln in lines:
            if ln["v2"] <= hdr_bot + 0.010 and ln["v1"] >= clamped_v1 - 0.012:
                if any(k in ln["norm"] for k in ("statename", "statecode", "buyersstate", "sellersstate", "billto", "gstinno", "ordertype")):
                    if not any(k in ln["norm"] for k in ("slno", "srno", "item", "hsn", "description", "mrp", "rate", "qty")):
                        clamped_v1 = max(clamped_v1, ln["v2"] + 0.003)
        u_lo = min(tbl_uv[0], min((b["u1"] for b in hdr_boxes), default=tbl_uv[0]))
        u_hi = max(tbl_uv[2], max((b["u2"] for b in hdr_boxes), default=tbl_uv[2]))
        if hdr_boxes:
            row_boxes = [
                b for b in r_boxes
                if (clamped_v1 - 0.003) <= b["vc"] <= (clamped_v2 + 0.003)
                and (u_lo - 0.02) <= b["uc"] <= (u_hi + 0.02)
                and not _box_is_rejected(b, ("originalfor", "buyerstate", "sellerstate", "ordertype"))
            ]
            if row_boxes:
                return _union_reading_boxes(row_boxes, pad_u=0.010, pad_v=0.007)
        return (round(u_lo, 4), round(clamped_v1, 4), round(u_hi, 4), round(max(clamped_v1 + 0.03, clamped_v2), 4))
    return None


def build_document_line_index(
    image_paths: List[str] | List[Path],
    canonical: Optional[Dict[str, Any]] = None,
    *,
    cache_dir: Optional[Path] = None,
    bypass_cache: bool = False,
    known_upright_pages: Optional[List[bool]] = None,
) -> Dict[str, Any]:
    """Scan all pages once with RapidOCR (cached unless bypass_cache=True) and build orientation-aware multi-page line/table index."""
    canon = canonical or {}
    pages: List[Dict[str, Any]] = []
    table_crop_boxes: Dict[int, Tuple[float, float, float, float]] = {}
    word_boxes_by_page: Dict[int, List[Dict[str, Any]]] = {}
    orientation_by_page: Dict[int, int] = {}

    for p_idx, raw_p in enumerate(image_paths or []):
        p_path = Path(raw_p) if raw_p else None
        raw_boxes: List[Dict[str, Any]] = []
        img_w, img_h, det_orient = 0, 0, "0"
        is_known_up = bool(known_upright_pages[p_idx]) if (known_upright_pages and p_idx < len(known_upright_pages)) else False
        if p_path is not None and p_path.is_file():
            if getattr(_detect_word_boxes, "_is_default_detect_word_boxes", False):
                img_w, img_h, raw_boxes, det_orient = _detect_word_boxes_with_orient(
                    p_path,
                    cache_dir=cache_dir,
                    bypass_cache=bypass_cache,
                    known_upright=is_known_up,
                )
            else:
                img_w, img_h, raw_boxes = _detect_word_boxes(p_path, cache_dir=cache_dir)
        orient = det_orient if det_orient != "0" else _detect_reading_orientation(raw_boxes, canon)
        orient_deg = _orient_deg(orient)
        r_boxes = _to_reading_boxes(raw_boxes, orient)
        lines = _cluster_boxes_into_lines(r_boxes)
        prim_tbl = _locate_primary_table_for_index(r_boxes, lines, canon)
        hdr_boxes = _find_table_header_band(r_boxes)
        hdr_bot = max((b["v2"] for b in hdr_boxes), default=(prim_tbl[1] + 0.03 if prim_tbl else 0.34))
        sec_tbl = _detect_secondary_tax_table_bounds(lines, hdr_bot + 0.025)

        if prim_tbl is not None:
            table_crop_boxes[p_idx] = prim_tbl
        word_boxes_by_page[p_idx] = raw_boxes
        orientation_by_page[p_idx] = orient_deg
        pages.append({
            "pageIndex": p_idx,
            "imagePath": str(p_path) if p_path else "",
            "width": img_w,
            "height": img_h,
            "orient": orient,
            "lockedOrient": det_orient if det_orient != "0" else "",
            "detectedOrientationDeg": orient_deg,
            "rawBoxes": raw_boxes,
            "readingBoxes": r_boxes,
            "lines": lines,
            "primaryTableBox": prim_tbl,
            "secondaryTableBox": sec_tbl,
        })

    return {
        "pages": pages,
        "tableCropBoxes": table_crop_boxes,
        "wordBoxesByPage": word_boxes_by_page,
        "orientationByPage": orientation_by_page,
    }


def apply_upright_rotation_to_doc_index_page(
    doc_index: Dict[str, Any],
    page_idx: int,
    new_img_path: Path,
    new_w: int,
    new_h: int,
    *,
    cache_dir: Optional[Path] = None,
) -> None:
    """Re-express an indexed rotated page in its freshly rotated upright image frame (0 extra RapidOCR calls)."""
    pages = doc_index.get("pages") or []
    if page_idx < 0 or page_idx >= len(pages):
        return
    pg = pages[page_idx]
    r_boxes = pg.get("readingBoxes") or []
    upright_boxes: List[Dict[str, Any]] = [
        {
            "x1": round(max(0.0, min(1.0, float(rb["u1"]))), 4),
            "y1": round(max(0.0, min(1.0, float(rb["v1"]))), 4),
            "x2": round(max(0.0, min(1.0, float(rb["u2"]))), 4),
            "y2": round(max(0.0, min(1.0, float(rb["v2"]))), 4),
            "text": str(rb.get("text") or ""),
        }
        for rb in r_boxes
        if str(rb.get("text") or "").strip()
    ]
    pg["imagePath"] = str(new_img_path)
    pg["width"] = int(new_w)
    pg["height"] = int(new_h)
    pg["orient"] = "0"
    pg["lockedOrient"] = ""
    pg["detectedOrientationDeg"] = 0
    pg["rawBoxes"] = upright_boxes
    if isinstance(doc_index.get("wordBoxesByPage"), dict):
        doc_index["wordBoxesByPage"][page_idx] = upright_boxes
    if isinstance(doc_index.get("orientationByPage"), dict):
        doc_index["orientationByPage"][page_idx] = 0
    if cache_dir is not None and upright_boxes and new_img_path.is_file():
        try:
            box_cache = Path(cache_dir) / "region_boxes"
            box_cache.mkdir(parents=True, exist_ok=True)
            cf = box_cache / f"{_sha256_file(new_img_path)}.json"
            cf.write_text(
                json.dumps({"v": 2, "w": int(new_w), "h": int(new_h), "orient": "0", "boxes": upright_boxes}),
                encoding="utf-8",
            )
        except Exception:
            pass


def _reorient_document_index(doc_index: Dict[str, Any], canonical: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Refine cached DocumentLineIndex reading coords once final canonical party/table data is known (0 RapidOCR calls)."""
    refined: List[Dict[str, Any]] = []
    for pg in (doc_index.get("pages") or []):
        raw_boxes = pg.get("rawBoxes") or []
        locked_o = str(pg.get("lockedOrient") or "")
        orient = locked_o if locked_o else _detect_reading_orientation(raw_boxes, canonical)
        orient_deg = _orient_deg(orient)
        if orient == pg.get("orient") and pg.get("readingBoxes") is not None:
            r_boxes = pg["readingBoxes"]
            lines = pg.get("lines") or _cluster_boxes_into_lines(r_boxes)
            prim_tbl = _locate_primary_table_for_index(r_boxes, lines, canonical) or pg.get("primaryTableBox")
            sec_tbl = pg.get("secondaryTableBox")
        else:
            r_boxes = _to_reading_boxes(raw_boxes, orient)
            lines = _cluster_boxes_into_lines(r_boxes)
            prim_tbl = _locate_primary_table_for_index(r_boxes, lines, canonical)
            hdr_boxes = _find_table_header_band(r_boxes)
            hdr_bot = max((b["v2"] for b in hdr_boxes), default=(prim_tbl[1] + 0.03 if prim_tbl else 0.34))
            sec_tbl = _detect_secondary_tax_table_bounds(lines, hdr_bot + 0.025)
        refined.append({
            "pageIndex": int(pg.get("pageIndex") or 0),
            "imagePath": pg.get("imagePath") or "",
            "orient": orient,
            "detectedOrientationDeg": orient_deg,
            "rawBoxes": raw_boxes,
            "readingBoxes": r_boxes,
            "lines": lines,
            "primaryTableBox": prim_tbl,
            "secondaryTableBox": sec_tbl,
        })
    return refined


def _page_band_ceil(pg: Dict[str, Any]) -> float:
    prim = pg.get("primaryTableBox")
    if prim is not None:
        return max(0.14, prim[1] - 0.004)
    return 0.45


def _column_locked_party_box(
    anchors: List[Dict[str, Any]],
    r_boxes: List[Dict[str, Any]],
    *,
    v_ceil: float,
    other_anchors: List[Dict[str, Any]],
    is_seller: bool,
    extra_reject: Tuple[str, ...],
    keep_norms: Tuple[str, ...],
) -> Optional[Tuple[float, float, float, float]]:
    if not anchors:
        return None
    narrow = [b for b in anchors if (b["u2"] - b["u1"]) <= 0.42] or anchors
    u_min = min(b["u1"] for b in narrow)
    u_max = max(b["u2"] for b in narrow)
    u_mid = 0.5 * (u_min + u_max)
    v_anc_top = min(b["v1"] for b in narrow)
    v_anc_bot = max(b["v2"] for b in narrow)

    other_hdr = [b for b in other_anchors if b["v1"] <= v_ceil and (b["u2"] - b["u1"]) <= 0.45] or [b for b in other_anchors if b["v1"] <= v_ceil]
    col_left = max(0.0, u_min - 0.040)
    col_right = min(1.0, u_max + 0.050)
    v_top_limit = max(0.0, v_anc_top - 0.055)
    v_bot_limit = min(v_ceil, v_anc_bot + 0.095)

    for ob in other_hdr:
        horiz_overlap = max(col_left, ob["u1"]) < min(col_right, ob["u2"]) - 0.03
        # Side-by-side vs vertically stacked detection:
        v_separated_down = ob["v1"] >= v_anc_top + 0.032 and abs(ob["uc"] - u_mid) <= 0.25
        v_separated_up = ob["v2"] <= v_anc_bot - 0.032 and abs(ob["uc"] - u_mid) <= 0.25
        if horiz_overlap and (v_separated_down or v_separated_up):
            if is_seller and v_separated_down:
                v_bot_limit = min(v_bot_limit, ob["v1"] - 0.004)
            elif (not is_seller) and v_separated_up:
                v_top_limit = max(v_top_limit, ob["v2"] + 0.004)
        else:
            if ob["uc"] > u_mid:
                col_right = min(col_right, ob["u1"] - 0.008)
            elif ob["uc"] < u_mid:
                col_left = max(col_left, ob["u2"] + 0.008)

    # Strict vertical boundary checks for stacked Seller-above-Buyer ("BUYER", "Consignee", "Party:", "Billed To", "Bill To")
    for rb in r_boxes:
        if rb["v1"] > v_ceil or (rb["u2"] - rb["u1"]) > 0.55:
            continue
        low = rb["low"]
        is_buyer_hdr = bool(re.search(r"\b(?:buyer|consignee|billed\s*to|shipped\s*to|bill/ship\s*to|bill\s*to|ship\s*to|party\s*:|to\s*:)\b", low)) and "buyer's state" not in low and "original" not in low
        if is_seller and is_buyer_hdr:
            if max(col_left, rb["u1"]) < min(col_right, rb["u2"]) + 0.04 and rb["vc"] > v_anc_top + 0.015:
                v_bot_limit = min(v_bot_limit, rb["v1"] - 0.004)
            elif rb["uc"] > u_mid + 0.04:
                col_right = min(col_right, rb["u1"] - 0.008)
        elif (not is_seller) and is_buyer_hdr:
            # Ensure buyer block ALWAYS includes its GSTIN/State below Party/Buyer label if right below
            if rb["u1"] >= col_left - 0.03 and rb["u2"] <= col_right + 0.05:
                v_top_limit = min(v_top_limit, rb["v1"] - 0.003)

    # Never stretch across right-side invoice header metadata or "Original For Buyer" / IRN / Ack stamps
    for rb in r_boxes:
        if rb["v1"] > v_ceil:
            continue
        if any(tok in rb["norm"] for tok in ("invoiceno", "billno", "invoicedate", "originalforbuyer", "originalforrecipient", "irn", "ackno", "ackdate")):
            if rb["uc"] > u_mid + 0.05 and rb["v1"] <= v_bot_limit and rb["v2"] >= v_top_limit:
                col_right = min(col_right, rb["u1"] - 0.008)

    col_boxes = [b for b in narrow if col_left - 0.01 <= b["uc"] <= col_right + 0.01 and v_top_limit - 0.005 <= b["vc"] <= v_bot_limit + 0.005]
    if not col_boxes:
        col_boxes = list(narrow)
    seen = {id(b) for b in col_boxes}
    for rb in r_boxes:
        if id(rb) in seen:
            continue
        if (rb["u2"] - rb["u1"]) > 0.48 and (col_right - col_left) < 0.46:
            continue
        if not (v_top_limit <= rb["vc"] <= v_bot_limit and col_left <= rb["uc"] <= col_right):
            continue
        if _box_is_rejected(rb, extra_reject + ("originalfor", "taxinvoice", "irn:", "ackdate", "ackno", "e-invoice")):
            continue
        if rb["u1"] < col_right and rb["u2"] > col_left:
            if any(k in rb["norm"] for k in keep_norms) or rb["v1"] >= v_anc_top - 0.025:
                col_boxes.append(rb)
                seen.add(id(rb))

    col_boxes = _cluster_filter(col_boxes, max_v_gap=0.075, max_u_gap=0.14)
    return _union_reading_boxes(col_boxes, pad_u=0.007, pad_v=0.005)


def _locate_table_hsn_box(
    r_boxes: List[Dict[str, Any]],
    lines: List[Dict[str, Any]],
    prim_tbl: Tuple[float, float, float, float],
    canonical: Dict[str, Any],
) -> Optional[Tuple[float, float, float, float]]:
    """Locate HSN classification column or inline HSN: group rows strictly inside primary item table."""
    tu1, tv1, tu2, tv2 = prim_tbl
    rows = canonical.get("rows") or []
    hsn_pats = _compile_hsn_patterns([str(r.get("hsnSac") or "") for r in rows[:16]])

    in_tbl = [b for b in r_boxes if (tv1 - 0.005) <= b["vc"] <= (tv2 + 0.005) and (tu1 - 0.01) <= b["uc"] <= (tu2 + 0.01)]
    inline_hsn = [b for b in in_tbl if re.search(r"hsn\s*[:\-]", b["low"])]
    hdr_hsn = [
        b for b in in_tbl
        if b["vc"] <= tv1 + 0.055 and any(k in b["norm"] for k in ("hsn", "hsncode", "hsnsac"))
        and not any(k in b["norm"] for k in ("gst%", "cgst%", "sgst%", "igst%"))
    ]
    adjusted_hdr_hsn: List[Dict[str, Any]] = []
    for hb in hdr_hsn:
        if any(k in hb["norm"] for k in ("sno", "slno", "srno")) and "hsn" in hb["norm"]:
            w_span = hb["u2"] - hb["u1"]
            hb = {**hb, "u1": hb["u1"] + 0.36 * w_span}
            hb["uc"] = 0.5 * (hb["u1"] + hb["u2"])
        adjusted_hdr_hsn.append(hb)
    hdr_hsn = adjusted_hdr_hsn

    if inline_hsn and not hdr_hsn:
        u_lo = max(tu1, min(b["u1"] for b in inline_hsn) - 0.03)
        u_hi = min(tu2, max(b["u2"] for b in inline_hsn) + 0.08)
        grp_v1 = min(b["v1"] for b in inline_hsn)
        item_v2 = max(
            [b["v2"] for b in in_tbl if b["vc"] >= grp_v1 and (b["uc"] <= u_hi + 0.06)],
            default=tv2,
        )
        return (round(u_lo, 4), round(max(tv1, grp_v1 - 0.006), 4), round(max(u_lo + 0.10, u_hi), 4), round(min(tv2, item_v2 + 0.006), 4))

    col_matches: List[Dict[str, Any]] = list(hdr_hsn)
    for pat in hsn_pats:
        for b in in_tbl:
            if pat.search(b["text"]) and not any(k in b["norm"] for k in ("gst%", "cgst%", "sgst%", "igst%")):
                col_matches.append(b)
    if col_matches:
        if hdr_hsn:
            hu1 = min(b["u1"] for b in hdr_hsn) - 0.006
            hu2 = max(b["u2"] for b in hdr_hsn) + 0.018
            s_no_x2 = max((b["u2"] for b in in_tbl if b["vc"] <= tv1 + 0.055 and b["norm"] in ("sno", "slno", "srno")), default=-1.0)
            if s_no_x2 > 0:
                hu1 = max(hu1, s_no_x2 + 0.002)
            col_cells = [
                b for b in in_tbl
                if (hu1 - 0.004) <= b["uc"] <= (hu2 + 0.020)
                and b["vc"] >= min(x["v1"] for x in hdr_hsn) - 0.002
                and b["v2"] <= tv2 + 0.003
                and not _box_is_rejected(b, ("materialvalue", "noofitems", "total", "slno", "srno", "sno"))
            ]
            # Strictly ensure left edge doesn't cross left into S.No numbers 1..9
            col_cells = [b for b in col_cells if not (b["text"].strip().isdigit() and len(b["text"].strip()) <= 2 and b["u1"] < hu1 + 0.015)]
            col_matches = col_cells or col_matches
        col_matches = _cluster_filter(col_matches, max_v_gap=0.18, max_u_gap=0.10)
        return _union_reading_boxes(col_matches, pad_u=0.004, pad_v=0.005)
    return None


def _locate_footer_tax_box(
    pg: Dict[str, Any],
    canonical: Dict[str, Any],
) -> Optional[Tuple[Tuple[float, float, float, float], float]]:
    """Locate tax_summary_slab on a page, returning (uv_box, score)."""
    r_boxes = pg["readingBoxes"]
    lines = pg["lines"]
    prim_tbl = pg["primaryTableBox"]
    v_floor = (prim_tbl[3] - 0.004) if prim_tbl is not None else 0.42
    hdr_boxes = _find_table_header_band(r_boxes)
    hdr_bot = max((b["v2"] for b in hdr_boxes), default=(prim_tbl[1] + 0.03 if prim_tbl else 0.34))

    sec_tbl = pg.get("secondaryTableBox") or _detect_secondary_tax_table_bounds(lines, hdr_bot + 0.020)
    if sec_tbl is not None:
        return sec_tbl, 3.5

    amts = [
        float(v)
        for v in (
            canonical.get("taxableTotal"),
            canonical.get("cgstTotal"),
            canonical.get("sgstTotal"),
            canonical.get("igstTotal"),
            float(canonical.get("cgstTotal") or 0) + float(canonical.get("sgstTotal") or 0) + float(canonical.get("igstTotal") or 0),
        )
        if float(v or 0.0) > 0.0
    ]
    amt_pats = _compile_amount_patterns(amts)
    tax_rows: List[Dict[str, Any]] = []
    reject_tax_norms = (
        "scheme", "roundoff", "grandtotal", "netpayable", "netinvoice", "netamount", "materialvalue",
        "subtotal", "amountinwords", "amountchargeable", "tradedisc", "adjval", "balance", "crnot", "drnote",
        "creditadj", "tcsbase", "bngws", "invoiceamt",
    )
    for ln in lines:
        if ln["v1"] < v_floor - 0.015:
            continue
        norm = ln["norm"]
        if any(rj in norm for rj in ("materialvalue", "grandtotal", "amountinwords", "amountchargeable")) and not any(
            k in norm for k in ("taxableamt", "gst(%)", "gst(inr)", "cgst", "sgst", "igst", "rate%", "taxsummary", "taxamount", "subtotal")
        ):
            continue
        has_kw = any(k in norm for k in ("taxsummary", "hsnsummary", "outputcgst", "outputsgst", "cgst@", "sgst@", "igst@", "totaltax", "gst(inr)", "gstinr", "rate%", "cgstamt", "sgstamt", "taxableamt", "taxablevalue", "taxamount(inr)")) or norm in ("cgst", "sgst") or re.search(r"\b(?:cgst|sgst)\s+\d", ln["low"])
        has_amt = any(p.search(ln["text"]) for p in amt_pats)
        if has_kw or (has_amt and any(k in norm for k in ("cgst", "sgst", "igst", "tax%", "gst")) and "netpayable" not in norm):
            # Clip out unrelated side-panel values at or right of Discount / RoundOff / GrandTotal / NetAmount anchors
            side_cut = min(
                (
                    b["u1"] for b in ln["boxes"]
                    if any(rj in b["norm"] for rj in ("discount", "roundoff", "grandtotal", "netpayable", "netamount", "adjval", "creditadj", "drnote", "crnote"))
                    and not any(tk in b["norm"] for tk in ("totaltax", "gst", "taxamt", "taxable"))
                ),
                default=1.0,
            )
            row_keep = [
                b for b in ln["boxes"]
                if not any(rj in b["norm"] for rj in reject_tax_norms)
                and b["uc"] < side_cut - 0.004
            ]
            # Clip horizontally to the tax breakdown sub-table (exclude right Cr.Not/AdjVal/Balance or left BNG Scheme)
            if any(k in norm for k in ("rate%", "taxableamt", "gst(inr)", "hsn", "total")):
                u_st = min((b["u1"] for b in row_keep if any(k in b["norm"] for k in ("rate%", "hsn", "taxable", "cgst", "sgst"))), default=0.0)
                u_en = max((b["u2"] for b in row_keep if any(k in b["norm"] for k in ("gst(inr)", "gstamt", "totaltax", "sgstamt", "cgstamt", "igstamt", "taxamount"))), default=1.0)
                if u_en > u_st > 0.0:
                    row_keep = [b for b in row_keep if b["uc"] >= u_st - 0.02 and b["uc"] <= u_en + 0.04]
            if row_keep:
                tax_rows.extend(row_keep)
    if not tax_rows:
        return None
    has_wide_output_cgst = any(any(k in b["norm"] for k in ("outputcgst", "outputsgst", "outputigst")) for b in tax_rows)
    tax_rows = _cluster_filter(tax_rows, max_v_gap=0.070, max_u_gap=(0.72 if has_wide_output_cgst else 0.35))
    v_lo = min(b["v1"] for b in tax_rows) - 0.008
    v_hi = max(b["v2"] for b in tax_rows) + 0.006
    u_lo = max(0.0, min(b["u1"] for b in tax_rows) - 0.015)
    u_hi = min(1.0, (0.96 if has_wide_output_cgst else max(b["u2"] for b in tax_rows) + 0.020))
    pulled = list(tax_rows)
    seen = {id(b) for b in pulled}
    for ln in lines:
        if v_lo <= ln["vc"] <= v_hi:
            for b in ln["boxes"]:
                if id(b) in seen or b["uc"] < u_lo or b["uc"] > u_hi:
                    continue
                if not any(rj in b["norm"] for rj in reject_tax_norms) and re.search(r"(?:\b(?:rate|tax|cgst|sgst|igst|hsn|gst)\b|%|\d[\d,]*\.\d{2})", b["low"]):
                    pulled.append(b)
                    seen.add(id(b))
    uv = _union_reading_boxes(pulled, pad_u=0.009, pad_v=0.006)
    return (uv, 2.0 + 0.1 * len(pulled)) if uv is not None else None


def _locate_footer_discount_box(
    pg: Dict[str, Any],
    canonical: Dict[str, Any],
    include_roundoff: bool = True,
) -> Optional[Tuple[Tuple[float, float, float, float], float]]:
    lines = pg["lines"]
    prim_tbl = pg["primaryTableBox"]
    hdr_boxes = _find_table_header_band(pg["readingBoxes"])
    hdr_bot = max((b["v2"] for b in hdr_boxes), default=(prim_tbl[1] + 0.03 if prim_tbl else 0.34))
    sec_tbl = pg.get("secondaryTableBox") or _detect_secondary_tax_table_bounds(lines, hdr_bot + 0.020)
    v_floor = (prim_tbl[3] - 0.004) if prim_tbl is not None else 0.15
    base_reject = ("netamount", "netpayable", "grandtotal", "totaltax", "drnote", "crnote", "adjval", "creditadj", "openingbalance", "closingbalance", "cgst", "sgst", "igst", "amountinwords", "tcsbase", "hsncode", "taxable")
    reject_toks = base_reject if include_roundoff else (base_reject + ("roundoff", "rounding"))

    matches: List[Dict[str, Any]] = []
    ro = float(canonical.get("roundOff") or 0.0) if include_roundoff else 0.0
    disc = float(canonical.get("invoiceDiscount") or 0.0)
    amt_pats = _compile_amount_patterns([abs(x) for x in (ro, disc) if abs(x) > 0.001])
    is_cont_page = int(pg.get("pageIndex") or 0) > 0
    scheme_kws = ("schemediscount", "totalschemediscount", "totalscheme", "totalsch", "bngws", "lessdisc", "tradedisc", "cashdisc", "schemedisc", "totaldisc", "invdisc", "otherdisc", "dbdisc", "specialdisc")
    for idx, ln in enumerate(lines):
        norm = ln["norm"]
        has_round = "roundoff" in norm or "rounding" in norm
        if has_round and not include_roundoff and not any(k in norm for k in scheme_kws):
            continue
        # Page 2 continuation tables can hold a single 'Round Off' body row inside primaryTableBox (e.g. Hariisarvothama #03),
        # and slightly tilted headers can overlap v1 by ~2% against hdr_bot.
        if has_round:
            min_v_ok = 0.30 if is_cont_page else (v_floor - 0.035)
            if ln["vc"] < min_v_ok:
                continue
        elif ln["v1"] < v_floor - 0.02:
            continue
        if any(k in norm for k in scheme_kws) or (include_roundoff and has_round):
            if "creditadj" in norm and "round" not in norm and "scheme" not in norm:
                continue
            row_cells = [b for b in ln["boxes"] if not any(rj in b["norm"] for rj in reject_toks)]
            if not row_cells:
                continue
            row_kept: List[Dict[str, Any]] = []
            if include_roundoff and "round" in norm:
                lbl_b = [b for b in row_cells if any(k in b["low"] for k in ("round", "off", "rounding"))]
                anchor_u = max((b["u2"] for b in lbl_b), default=0.0)
                amt_b = [b for b in row_cells if b["u1"] >= anchor_u - 0.02 and (any(p.search(b["text"]) for p in amt_pats) or re.match(r"^\s*[-+]?0?\.\d{2}\s*$", b["text"]))]
                if not amt_b and lbl_b:
                    lbl_vc = sum(b["vc"] for b in lbl_b) / len(lbl_b)
                    for nb_i in (idx + 1, idx - 1):
                        if 0 <= nb_i < len(lines) and abs(lines[nb_i]["vc"] - lbl_vc) <= 0.045:
                            nb_cells = [b for b in lines[nb_i]["boxes"] if not any(rj in b["norm"] for rj in reject_toks)]
                            cand_amt = [
                                b for b in nb_cells
                                if (b["u1"] >= anchor_u - 0.02 or b["uc"] >= 0.72)
                                and (any(p.search(b["text"]) for p in amt_pats) or re.match(r"^\s*[-+]?0?\.\d{2}\s*$", b["text"]))
                            ]
                            if cand_amt:
                                amt_b = cand_amt
                                break
                row_kept = lbl_b + amt_b
            elif any(k in norm for k in ("schemedisc", "totaldisc", "invdisc", "cashdisc", "otherdisc", "dbdisc", "specialdisc")) and not any(k in norm for k in ("bngws", "schemediscount", "totalschemediscount")):
                anch_u = min((b["u1"] for b in row_cells if any(k in b["norm"] for k in ("scheme", "totaldisc", "invdisc", "cashdisc", "otherdisc", "dbdisc", "specialdisc"))), default=0.0)
                u_end = min((b["u1"] for b in ln["boxes"] if any(rj in b["norm"] for rj in ("netamount", "creditadj", "netpayable", "tcs"))), default=1.0)
                row_kept = [b for b in row_cells if anch_u - 0.02 <= b["uc"] <= u_end - 0.005]
            else:
                u_cut = min((b["u1"] for b in ln["boxes"] if any(rj in b["norm"] for rj in ("netamount", "creditadj", "netpayable", "taxablevalue", "hsncode"))), default=1.0)
                row_kept = [b for b in row_cells if b["u2"] <= u_cut + 0.01]

            if sec_tbl is not None and (sec_tbl[1] - 0.015) <= ln["vc"] <= (sec_tbl[3] + 0.015) and row_kept:
                anch_uc = next(
                    (b["uc"] for b in row_kept if any(k in b["norm"] for k in ("scheme", "bngws", "disc", "round"))),
                    row_kept[0]["uc"],
                )
                if anch_uc < sec_tbl[0]:
                    row_kept = [b for b in row_kept if b["uc"] < sec_tbl[0] - 0.005]
                elif anch_uc > sec_tbl[2]:
                    net_u1 = min((b["u1"] for b in ln["boxes"] if any(rj in b["norm"] for rj in ("netamount", "netpayable", "creditadj", "tcs"))), default=1.0)
                    row_kept = [b for b in row_kept if b["uc"] > sec_tbl[2] + 0.005 and b["uc"] < net_u1 - 0.005]
            matches.extend(row_kept)
    if not matches:
        return None
    has_round_match = any("round" in b["low"] for b in matches)
    matches = _cluster_filter(matches, max_v_gap=0.06, max_u_gap=0.78 if has_round_match else 0.25)
    uv = _union_reading_boxes(matches, pad_u=0.008, pad_v=0.006)
    return (uv, 1.5 + 0.15 * len(matches)) if uv is not None else None


def _locate_footer_roundoff_box(
    pg: Dict[str, Any],
    canonical: Dict[str, Any],
) -> Optional[Tuple[Tuple[float, float, float, float], float]]:
    lines = pg["lines"]
    prim_tbl = pg["primaryTableBox"]
    v_floor = (prim_tbl[3] - 0.035) if prim_tbl is not None else 0.15
    is_cont_page = int(pg.get("pageIndex") or 0) > 0
    min_v_ok = 0.30 if is_cont_page else max(0.28, v_floor)
    reject_toks = (
        "netamount", "netpayable", "grandtotal", "taxable", "hsncode",
        "totaltax", "cgst", "sgst", "igst", "amountinwords", "totalscheme", "schemedisc",
    )
    ro = abs(float(canonical.get("roundOff") or 0.0))
    amt_pats = _compile_amount_patterns([ro] if ro > 0.001 else [])

    best_group: Optional[Tuple[List[Dict[str, Any]], float]] = None
    for idx, ln in enumerate(lines):
        if ln["vc"] < min_v_ok:
            continue
        norm = ln["norm"]
        if not ("roundoff" in norm or "rounding" in norm or re.search(r"\bround(?:ing)?\s*[-]?\s*off\b", ln["low"])):
            continue
        row_cells = [b for b in ln["boxes"] if not any(rj in b["norm"] for rj in reject_toks)]
        lbl_b = [b for b in row_cells if any(k in b["low"] for k in ("round", "off", "rounding"))]
        if not lbl_b:
            continue
        anchor_u = max(b["u2"] for b in lbl_b)
        amt_b = [
            b for b in row_cells
            if b["u1"] >= anchor_u - 0.02
            and (any(p.search(b["text"]) for p in amt_pats) or re.match(r"^\s*[-+(]?\s*0?\.\d{2}\)?-?\s*$", b["text"]))
        ]
        if not amt_b:
            lbl_vc = sum(b["vc"] for b in lbl_b) / len(lbl_b)
            for nb_i in (idx + 1, idx - 1):
                if 0 <= nb_i < len(lines) and abs(lines[nb_i]["vc"] - lbl_vc) <= 0.045:
                    nb_cells = [b for b in lines[nb_i]["boxes"] if not any(rj in b["norm"] for rj in reject_toks)]
                    cand_amt = [
                        b for b in nb_cells
                        if (b["u1"] >= anchor_u - 0.02 or b["uc"] >= 0.72)
                        and (any(p.search(b["text"]) for p in amt_pats) or re.match(r"^\s*[-+(]?\s*0?\.\d{2}\)?-?\s*$", b["text"]))
                    ]
                    if cand_amt:
                        amt_b = cand_amt
                        break
        kept = lbl_b + amt_b
        score = 2.0 + 0.2 * len(kept) + (0.8 if amt_b else 0.0)
        if best_group is None or score > best_group[1]:
            best_group = (kept, score)
    if best_group is None:
        return None
    matches = _cluster_filter(best_group[0], max_v_gap=0.055, max_u_gap=0.80)
    uv = _union_reading_boxes(matches, pad_u=0.008, pad_v=0.006)
    return (uv, best_group[1]) if uv is not None else None


def _locate_footer_totals_box(
    pg: Dict[str, Any],
    canonical: Dict[str, Any],
    audit: Dict[str, Any],
    raw_text: str = "",
) -> Optional[Tuple[Tuple[float, float, float, float], float]]:
    lines = pg["lines"]
    prim_tbl = pg["primaryTableBox"]
    hdr_boxes = _find_table_header_band(pg["readingBoxes"])
    hdr_bot = max((b["v2"] for b in hdr_boxes), default=(prim_tbl[1] + 0.03 if prim_tbl else 0.34))
    sec_tbl = pg.get("secondaryTableBox") or _detect_secondary_tax_table_bounds(lines, hdr_bot + 0.020)
    v_floor = (prim_tbl[3] - 0.006) if prim_tbl is not None else 0.15
    inv_tot = float(canonical.get("invoiceTotal") or 0.0)
    amt_pats = _compile_amount_patterns([inv_tot] if inv_tot > 0 else [])

    right_tot_anchors = [
        b for ln in lines if ln["v1"] >= v_floor
        for b in ln["boxes"]
        if b["uc"] >= 0.55 and any(k in b["norm"] for k in ("netamount", "netinvoiceamount", "netamountpayable", "netpayable", "grandtotal"))
    ]
    split_u_min = (min(b["u1"] for b in right_tot_anchors) - 0.025) if right_tot_anchors else 0.0

    tot_boxes: List[Dict[str, Any]] = []
    words_boxes: List[Dict[str, Any]] = []
    words_score = 0.0
    tot_score = 0.0
    for idx, ln in enumerate(lines):
        if ln["v1"] < v_floor:
            continue
        # Stop BEFORE secondary HSN/SAC summary table on Tally invoices (Nilgiri #05 / Sri Bhagavan #06)
        if sec_tbl is not None and not right_tot_anchors and ln["v1"] >= sec_tbl[1] - 0.005:
            if tot_boxes:
                break
        low = ln["low"]
        norm = ln["norm"]
        has_words_phrase = (
            any(k in norm for k in ("amountinwords", "amountchargeableinwords", "rupeesinwords", "inwords"))
            or (re.search(r"\b(?:only|paise)\b", low) and re.search(r"\b(?:rupees|inr|thousand|hundred|lakh|crore)\b", low) and "taxamount" not in norm)
            or (re.search(r"\b(?:rupees|inr)\b", low) and re.search(r"\b(?:thousand|hundred|lakh|crore)\b", low) and "taxamount" not in norm)
        )
        if has_words_phrase:
            if "paymode" in norm:
                w_keep = [b for b in ln["boxes"] if any(w in b["low"] for w in ("rupees", "hundred", "thousand", "lakh", "crore", "only", "paise", "six", "seven", "eight", "nine", "one", "two", "three", "four", "five", "words"))]
                words_boxes.extend(w_keep or ln["boxes"])
            else:
                words_boxes.extend(ln["boxes"])
            words_score += 2.0
            # Include immediate wrapped continuation lines (e.g. TWELVE THOUSAND ONE / HUNDRED AND EIGHTY TWO / RUPEES)
            for nxt_i in (idx + 1, idx + 2):
                if nxt_i < len(lines) and (lines[nxt_i]["v1"] - lines[nxt_i - 1]["v2"]) <= 0.024:
                    nxt = lines[nxt_i]
                    if re.search(r"\b(?:only|hundred|thousand|rupees|paise|and|ten|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)\b", nxt["low"]):
                        words_boxes.extend([b for b in nxt["boxes"] if abs(b["uc"] - sum(x["uc"] for x in words_boxes[-2:]) / max(1, len(words_boxes[-2:]))) < 0.35 or b["u1"] >= 0.45])

        is_tot_lbl = any(k in norm for k in ("netamount", "netinvoiceamount", "netamountpayable", "grandtotal", "invoicetotal", "netpayable")) or (
            norm.startswith("total") and any(p.search(ln["text"]) for p in amt_pats)
        )
        if is_tot_lbl:
            min_u_cut = split_u_min if split_u_min >= 0.45 else min((b["u1"] for b in ln["boxes"] if any(k in b["norm"] for k in ("net", "grand", "total", "payable", "invoiceamt"))), default=0.0) - 0.05
            row_keep = [
                b for b in ln["boxes"]
                if b["uc"] >= min_u_cut
                and not any(rj in b["norm"] for rj in ("scheme", "taxsummary", "hsncode", "roundoff", "taxableamt"))
            ]
            if row_keep:
                tot_boxes.extend(row_keep)
                tot_score += 2.2 if any(p.search(ln["text"]) for p in amt_pats) else 1.0
        elif split_u_min >= 0.45 and amt_pats and any(p.search(ln["text"]) for p in amt_pats) and any(k in norm for k in ("net", "payable", "total")):
            tot_boxes.extend([b for b in ln["boxes"] if b["uc"] >= split_u_min])
            tot_score += 1.5
        elif not right_tot_anchors and amt_pats and any(p.search(ln["text"]) for p in amt_pats) and any(k in norm for k in ("inr", "rs", "₹", "total", "payable", "grand")):
            tot_boxes.extend([b for b in ln["boxes"] if b["uc"] >= 0.35 or "total" in b["low"] or any(p.search(b["text"]) for p in amt_pats)])
            tot_score += 1.5

    cand_boxes = list(tot_boxes)
    if words_boxes:
        if tot_boxes:
            t_v2 = max(b["v2"] for b in tot_boxes)
            w_v1 = min(b["v1"] for b in words_boxes)
            # Only union words with totals if vertical gap is small and words sit cleanly with/right below totals (not separated by unrelated sections)
            if (sec_tbl is None or max(b["v2"] for b in words_boxes) <= sec_tbl[1] + 0.004 or right_tot_anchors) and abs(w_v1 - t_v2) <= 0.065:
                cand_boxes.extend(words_boxes)
        else:
            cand_boxes = words_boxes

    if not cand_boxes:
        return None
    cand_boxes = _cluster_filter(cand_boxes, max_v_gap=0.11, max_u_gap=0.65, prefer_v_high=True)
    uv = _union_reading_boxes(cand_boxes, pad_u=0.009, pad_v=0.006)
    return (uv, words_score + tot_score + 0.05 * len(cand_boxes)) if uv is not None else None


def _locate_by_learned_labels(
    pg: Dict[str, Any],
    agent_name: str,
    learned_labels: List[Dict[str, Any]],
    canonical: Dict[str, Any],
) -> Optional[Tuple[Tuple[float, float, float, float], float]]:
    """Locate an agent zone using supplier-specific or globally learned label names (never fragile coordinates)."""
    if not learned_labels:
        return None
    try:
        from ai_self_learning import (
            canonical_agent_name,
            canonical_label_signature,
            find_canonical_label_owner,
            label_has_percent_semantics,
            normalize_region_label,
        )
    except Exception:
        return None

    target_ag = canonical_agent_name(agent_name)
    relevant = [
        lbl for lbl in learned_labels
        if isinstance(lbl, dict) and canonical_agent_name(str(lbl.get("agentName") or "")) == target_ag
    ]
    if not relevant:
        return None

    r_boxes = pg.get("readingBoxes") or []
    lines = pg.get("lines") or []
    prim_tbl = pg.get("primaryTableBox")
    cand_groups: List[Tuple[List[Dict[str, Any]], float]] = []

    for lbl in relevant:
        l_txt = str(lbl.get("labelText") or "").strip()
        l_norm = str(lbl.get("labelNorm") or "").strip().lower() or normalize_region_label(l_txt)
        l_sig = str(lbl.get("canonicalSig") or "").strip().lower() or canonical_label_signature(l_txt)
        l_role = str(lbl.get("fieldRole") or "").strip().lower()
        has_pct = bool(lbl.get("hasPercent")) or label_has_percent_semantics(l_txt)
        if not l_norm or len(l_norm) < 3:
            continue

        anchor_hits: List[Dict[str, Any]] = []
        for b in r_boxes:
            b_txt = str(b.get("text") or "")
            b_norm = str(b.get("norm") or "")
            if label_has_percent_semantics(b_txt) and not has_pct and l_role not in ("disc_pct", "gstrate", "half_gstrate"):
                continue
            owner = find_canonical_label_owner(b_txt)
            if owner and owner != target_ag:
                continue
            b_sig = canonical_label_signature(b_txt)
            if b_norm == l_norm or (len(l_norm) >= 5 and l_norm in b_norm) or (l_sig and b_sig == l_sig):
                anchor_hits.append(b)

        for anc in anchor_hits:
            in_table_hdr = (
                prim_tbl is not None
                and prim_tbl[0] - 0.025 <= anc["uc"] <= prim_tbl[2] + 0.025
                and prim_tbl[1] - 0.01 <= anc["v1"] <= prim_tbl[1] + 0.075
                and target_ag in ("discount_charges", "hsn_classification", "line_items")
            )
            if in_table_hdr and prim_tbl is not None:
                u_lo = anc["u1"] - 0.022
                u_hi = anc["u2"] + 0.022
                col_boxes = [
                    rb for rb in r_boxes
                    if prim_tbl[1] - 0.01 <= rb["vc"] <= prim_tbl[3] + 0.01
                    and u_lo <= rb["uc"] <= u_hi
                    and (find_canonical_label_owner(str(rb.get("text") or "")) in (None, target_ag))
                ]
                if col_boxes:
                    cand_groups.append((col_boxes, 2.8 + 0.08 * len(col_boxes)))
                continue

            group = [anc]
            # Pull right-hand value on the same line (without stealing peer zones)
            for ln in lines:
                if abs(ln["vc"] - anc["vc"]) <= 0.018:
                    for rb in ln["boxes"]:
                        if rb is anc or rb["u1"] < anc["u2"] - 0.01:
                            continue
                        if rb["u1"] - anc["u2"] > 0.28:
                            continue
                        if find_canonical_label_owner(str(rb.get("text") or "")) not in (None, target_ag):
                            continue
                        if any(k in rb["norm"] for k in ("netpayable", "grandtotal", "taxableamt", "cgst", "sgst", "igst")):
                            continue
                        if target_ag == "discount_charges" and any(k in rb["norm"] for k in ("roundoff", "rounding")):
                            continue
                        if target_ag == "round_off" and any(k in rb["norm"] for k in ("scheme", "totaldisc", "otherdisc", "dbdisc")):
                            continue
                        group.append(rb)
                        if re.search(r"\d", rb["text"]):
                            break
            score = 2.4 + (0.6 if any(re.search(r"\d", g["text"]) for g in group if g is not anc) else 0.0)
            cand_groups.append((group, score))

    if not cand_groups:
        return None
    best_group, best_score = max(cand_groups, key=lambda x: x[1])
    best_group = _cluster_filter(best_group, max_v_gap=0.14, max_u_gap=0.35)
    uv = _union_reading_boxes(best_group, pad_u=0.008, pad_v=0.006)
    return (uv, best_score) if uv is not None else None


def locate_agent_regions_from_agents(
    pages_idx: List[Dict[str, Any]],
    canonical: Dict[str, Any],
    audit: Dict[str, Any],
    agent_notes: Dict[str, Any],
    qr_info: Dict[str, Any],
    learned_region_labels: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Tuple[int, Optional[Tuple[float, float, float, float]], float]]:
    """Method A: Link each sub-agent's emitted evidenceSpans directly to multi-page DocumentLineIndex."""
    results: Dict[str, Tuple[int, Optional[Tuple[float, float, float, float]], float]] = {}
    if not pages_idx:
        return results

    pg0 = pages_idx[0]
    seller = canonical.get("seller") if isinstance(canonical.get("seller"), dict) else {}
    buyer = canonical.get("buyer") if isinstance(canonical.get("buyer"), dict) else {}

    def _find_anchors_for_party(pg: Dict[str, Any], spans: Dict[str, Any], other_gstin: str, is_seller: bool) -> List[Dict[str, Any]]:
        v_ceil = _page_band_ceil(pg)
        exact = [_norm_alnum(x) for x in (spans.get("exactStrings") or []) if len(_norm_alnum(x)) >= 4]
        segs = [_norm_alnum(x) for x in (spans.get("addressSegments") or []) if len(_norm_alnum(x)) >= 6]
        reject_other = ("buyersstate", "billto", "shipto", "originalfor", "consignee", "irn:", "ackno", "ackdate", "billedto", "shippedto") if is_seller else ("sellersstate", "soldby", "sellerdetails", "originalfor", "irn:", "ackno", "ackdate", "from:")
        other_norm = _norm_alnum(other_gstin)
        matched = []
        for b in pg["readingBoxes"]:
            if b["v1"] > v_ceil or _box_is_rejected(b, reject_other):
                continue
            tn = b["norm"]
            # Ignore 64-char hex e-Invoice IRN hashes and wide cross-column full lines
            if re.fullmatch(r"[0-9a-f\-]{24,}", b["low"].strip()):
                continue
            if other_norm and other_norm in tn:
                continue
            hit = any(ex in tn or (len(tn) >= 6 and tn in ex) for ex in exact) or any(sg in tn for sg in segs)
            if (not is_seller) and any(lbl in tn for lbl in ("billto", "shipto", "billedto", "buyer(", "party:")):
                hit = True
            if hit:
                # Split giant full-page-width line boxes containing multiple header phrases horizontally if needed
                if (b["u2"] - b["u1"]) > 0.45 and (
                    ("from" in tn and ("to" in tn or "bill" in tn))
                    or ("fssai" in tn and tn.count("fssai") >= 2)
                    or ("state" in tn and tn.count("state") >= 2)
                    or ("gst" in tn and tn.count("gst") >= 2)
                ):
                    sub_u2 = b["u1"] + 0.46 * (b["u2"] - b["u1"]) if is_seller else b["u2"]
                    sub_u1 = b["u1"] if is_seller else (b["u1"] + 0.48 * (b["u2"] - b["u1"]))
                    b = {**b, "u1": sub_u1, "u2": sub_u2, "uc": 0.5 * (sub_u1 + sub_u2)}
                matched.append(b)
        return matched

    # Evaluate each agent
    for ag in ("qr_authority", "supplier_identity", "buyer_direction", "invoice_header", "line_items", "hsn_classification", "tax_summary_slab", "discount_charges", "round_off", "totals_words"):
        note = agent_notes.get(ag) if isinstance(agent_notes.get(ag), dict) else {}
        spans = note.get("evidenceSpans") if isinstance(note.get("evidenceSpans"), dict) else {}
        if not spans:
            continue

        if ag == "qr_authority":
            best_p, best_uv, best_conf = 0, None, 0.0
            has_irn = bool(qr_info.get("einvoice") or canonical.get("irn") or canonical.get("ackNo") or canonical.get("ackDate"))
            if has_irn:
                for pg in pages_idx:
                    p_path = Path(pg["imagePath"]) if pg.get("imagePath") else None
                    if p_path is not None and p_path.is_file():
                        q_img = _detect_qr_box(p_path)
                        if q_img is not None:
                            q_uv = _image_box_to_reading(q_img[0], q_img[1], q_img[2], q_img[3], pg["orient"])
                            best_p, best_uv, best_conf = pg["pageIndex"], q_uv, 0.96
                            break
                if best_uv is None and isinstance(spans.get("qrBoxNorm"), (list, tuple)) and len(spans["qrBoxNorm"]) == 4:
                    q_p = int(spans.get("qrPageIndex") or 0)
                    target_pg = pages_idx[q_p] if 0 <= q_p < len(pages_idx) else pg0
                    qb = spans["qrBoxNorm"]
                    best_p = target_pg["pageIndex"]
                    best_uv = _image_box_to_reading(float(qb[0]), float(qb[1]), float(qb[2]), float(qb[3]), target_pg["orient"])
                    best_conf = 0.90
                if best_uv is None:
                    for pg in pages_idx:
                        txt_uv = _locate_qr_authority_text_box(pg, canonical)
                        if txt_uv is not None:
                            best_p, best_uv, best_conf = pg["pageIndex"], txt_uv, 0.85
                            break
            if best_uv is not None:
                results[ag] = (best_p, best_uv, best_conf)
            continue

        if ag in ("supplier_identity", "buyer_direction"):
            is_sel = (ag == "supplier_identity")
            other_note = agent_notes.get("buyer_direction" if is_sel else "supplier_identity") or {}
            other_spans = other_note.get("evidenceSpans") if isinstance(other_note.get("evidenceSpans"), dict) else {}
            other_gstin = str((buyer if is_sel else seller).get("gstin") or "")
            anchors = _find_anchors_for_party(pg0, spans, other_gstin, is_sel)
            other_anchors = _find_anchors_for_party(pg0, other_spans, str((seller if is_sel else buyer).get("gstin") or ""), not is_sel)
            if anchors:
                uv = _column_locked_party_box(
                    anchors,
                    pg0["readingBoxes"],
                    v_ceil=_page_band_ceil(pg0),
                    other_anchors=other_anchors,
                    is_seller=is_sel,
                    extra_reject=("buyersstate", "billto", "shipto", "consignee") if is_sel else ("sellersstate", "soldby", "sellerdetails"),
                    keep_norms=("gstin", "state", "tel", "mob", "ph", "pan", "pin", "fssai", "email") if is_sel else ("gstin", "state", "tel", "mob", "ph", "billto", "shipto", "pan", "pin", "urp", "buyer"),
                )
                if uv is not None:
                    results[ag] = (pg0["pageIndex"], uv, min(0.95, 0.55 + 0.08 * len(anchors)))
            continue

        if ag == "invoice_header":
            v_ceil = _page_band_ceil(pg0)
            ex_norms = [_norm_alnum(x) for x in (spans.get("exactStrings") or []) if len(_norm_alnum(x)) >= 4]
            anc_norms = [_norm_alnum(x) for x in (spans.get("anchorLabels") or [])]
            # Keep invoice_header out of Seller name/address block when Invoice No/Date sit in their own header box/strip
            sel_norms = [_norm_alnum(seller.get("name") or ""), _norm_alnum(seller.get("gstin") or "")]
            hits = [
                b for b in pg0["readingBoxes"]
                if b["v1"] <= v_ceil
                and not _box_is_rejected(b, ("billto", "shipto", "sellername", "originalfor", "taxinvoice", "irn:", "ackdate", "ackno"))
                and not any(sn and len(sn) >= 6 and sn[:10] in b["norm"] for sn in sel_norms)
                and (any(ex in b["norm"] for ex in ex_norms) or any(an in b["norm"] for an in anc_norms))
            ]
            hits = _cluster_filter(hits, max_v_gap=0.055, max_u_gap=0.14)
            if hits:
                # Expand within invoice metadata column only
                u_lo = max(0.0, min(b["u1"] for b in hits) - 0.03)
                u_hi = min(1.0, max(b["u2"] for b in hits) + 0.04)
                v_lo = max(0.0, min(b["v1"] for b in hits) - 0.015)
                v_hi = min(v_ceil, max(b["v2"] for b in hits) + 0.025)
                col_hits = [
                    b for b in pg0["readingBoxes"]
                    if v_lo <= b["vc"] <= v_hi and u_lo <= b["uc"] <= u_hi
                    and not _box_is_rejected(b, ("billto", "shipto", "sellername", "originalfor", "taxinvoice"))
                ]
                uv = _union_reading_boxes(col_hits or hits, pad_u=0.008, pad_v=0.006)
                if uv is not None:
                    results[ag] = (pg0["pageIndex"], uv, min(0.92, 0.50 + 0.06 * len(col_hits or hits)))
            continue

        if ag == "line_items":
            prim = pg0.get("primaryTableBox")
            if prim is not None:
                ex_toks = {t for s in (spans.get("exactStrings") or []) for t in re.findall(r"[a-z0-9]{3,}", s.lower())}
                in_tbl = [b for b in pg0["readingBoxes"] if prim[1] <= b["vc"] <= prim[3] and prim[0] <= b["uc"] <= prim[2]]
                hit_cnt = sum(1 for b in in_tbl if any(w in b["low"] for w in ex_toks))
                conf = 0.90 if hit_cnt >= 2 else (0.72 if in_tbl else 0.35)
                results[ag] = (pg0["pageIndex"], prim, conf)
            continue

        if ag == "hsn_classification":
            prim = pg0.get("primaryTableBox")
            if prim is not None:
                uv = _locate_table_hsn_box(pg0["readingBoxes"], pg0["lines"], prim, canonical)
                if uv is not None:
                    results[ag] = (pg0["pageIndex"], uv, 0.88)
            continue

        if ag == "tax_summary_slab":
            best = None
            for pg in pages_idx:
                cand = _locate_footer_tax_box(pg, canonical)
                if cand is not None and (best is None or cand[1] > best[2]):
                    best = (pg["pageIndex"], cand[0], cand[1])
            if best is not None:
                results[ag] = (best[0], best[1], min(0.95, 0.55 + 0.1 * best[2]))
            continue

        if ag == "discount_charges":
            best = None
            learned_best = None
            for pg in pages_idx:
                cand_l = _locate_by_learned_labels(pg, "discount_charges", learned_region_labels or [], canonical)
                if cand_l is not None and (learned_best is None or cand_l[1] > learned_best[2]):
                    learned_best = (pg["pageIndex"], cand_l[0], cand_l[1])
                cand = _locate_footer_discount_box(pg, canonical, include_roundoff=False)
                if cand is not None and (best is None or cand[1] > best[2]):
                    best = (pg["pageIndex"], cand[0], cand[1])
            if learned_best is not None and (
                best is None or float(canonical.get("discountTotal") or canonical.get("invoiceDiscount") or 0.0) > 0.0
            ):
                results[ag] = (learned_best[0], learned_best[1], min(0.95, 0.55 + 0.1 * learned_best[2]))
                agent_notes.setdefault("_learnedZoneAgents", []).append(ag)
            elif best is not None:
                results[ag] = (best[0], best[1], min(0.92, 0.55 + 0.1 * best[2]))
            continue

        if ag == "round_off":
            best = None
            learned_best = None
            for pg in pages_idx:
                cand_l = _locate_by_learned_labels(pg, "round_off", learned_region_labels or [], canonical)
                if cand_l is not None and (learned_best is None or cand_l[1] > learned_best[2]):
                    learned_best = (pg["pageIndex"], cand_l[0], cand_l[1])
                cand = _locate_footer_roundoff_box(pg, canonical)
                if cand is not None and (best is None or cand[1] > best[2]):
                    best = (pg["pageIndex"], cand[0], cand[1])
            if learned_best is not None and (best is None or abs(float(canonical.get("roundOff") or 0.0)) > 0.0):
                results[ag] = (learned_best[0], learned_best[1], min(0.95, 0.55 + 0.1 * learned_best[2]))
                agent_notes.setdefault("_learnedZoneAgents", []).append(ag)
            elif best is not None:
                results[ag] = (best[0], best[1], min(0.94, 0.55 + 0.1 * best[2]))
            continue

        if ag == "totals_words":
            best = None
            for pg in pages_idx:
                cand = _locate_footer_totals_box(pg, canonical, audit)
                if cand is not None and (best is None or cand[1] > best[2]):
                    best = (pg["pageIndex"], cand[0], cand[1])
            if best is not None:
                results[ag] = (best[0], best[1], min(0.96, 0.50 + 0.1 * best[2]))
            continue

    return results


def _polish_method_b_multipage(
    pages_idx: List[Dict[str, Any]],
    uv_by_agent: Dict[str, Optional[Tuple[float, float, float, float]]],
    canonical: Dict[str, Any],
    audit: Dict[str, Any],
    qr_info: Dict[str, Any],
) -> Dict[str, Tuple[int, Optional[Tuple[float, float, float, float]]]]:
    """Apply all multi-page & secondary-table heuristic refinements (Method B) over Page-0 boxes."""
    out: Dict[str, Tuple[int, Optional[Tuple[float, float, float, float]]]] = {
        ag: (0, uv_by_agent.get(ag))
        for ag in AGENT_ORDER
    }
    if not pages_idx:
        return out

    pg0 = pages_idx[0]
    r0 = pg0["readingBoxes"]
    l0 = pg0["lines"]
    prim0 = pg0.get("primaryTableBox")
    v_ceil0 = _page_band_ceil(pg0)

    def _boxes_inside(uv: Optional[Tuple[float, float, float, float]], r_boxes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if uv is None:
            return []
        return [b for b in r_boxes if uv[0] - 0.004 <= b["uc"] <= uv[2] + 0.004 and uv[1] - 0.004 <= b["vc"] <= uv[3] + 0.004]

    def _contains_any_norm(uv: Optional[Tuple[float, float, float, float]], r_boxes: List[Dict[str, Any]], bad_norms: Tuple[str, ...]) -> bool:
        return any(_box_is_rejected(b, bad_norms) for b in _boxes_inside(uv, r_boxes))

    # 1. line_items: clamp strictly above secondary HSN summary / No.of Items sold / Material Value / CGST@
    if prim0 is not None:
        cur_li = out["line_items"][1]
        if (
            cur_li is None
            or not (canonical.get("rows") or [])
            or cur_li[3] > prim0[3] + 0.012
            or cur_li[1] < prim0[1] - 0.012
            or cur_li[0] > prim0[0] + 0.04
            or (cur_li[3] - cur_li[1]) < 0.075
        ):
            out["line_items"] = (0, prim0)
        else:
            out["line_items"] = (
                0,
                (
                    round(min(cur_li[0], prim0[0]), 4),
                    round(max(cur_li[1], prim0[1]), 4),
                    round(max(cur_li[2], prim0[2]), 4),
                    round(min(cur_li[3], prim0[3]), 4),
                ),
            )

    # 2. hsn_classification: cover last HSN group item row, exclude S.No & Material Value & secondary tables
    if prim0 is not None:
        hsn_uv = _locate_table_hsn_box(r0, l0, prim0, canonical)
        if hsn_uv is not None:
            cur_hsn = out["hsn_classification"][1]
            cur_bad = _contains_any_norm(cur_hsn, r0, ("slno", "srno", "sno", "materialvalue", "noofitems", "gst%", "cgst%", "sgst%"))
            if cur_hsn is None or cur_bad or cur_hsn[3] > prim0[3] + 0.012 or abs(hsn_uv[3] - cur_hsn[3]) > 0.035 or cur_hsn[0] < (out["line_items"][1] or prim0)[0] + 0.015:
                out["hsn_classification"] = (0, hsn_uv)

    # 3. supplier_identity & buyer_direction: clamp Original For Buyer / IRN / Ack Date & split bled seller/buyer columns
    seller = canonical.get("seller") if isinstance(canonical.get("seller"), dict) else {}
    buyer = canonical.get("buyer") if isinstance(canonical.get("buyer"), dict) else {}
    cur_sup = out["supplier_identity"][1]
    cur_buy = out["buyer_direction"][1]
    overlap_parties = (
        cur_sup is not None
        and cur_buy is not None
        and max(cur_sup[0], cur_buy[0]) < min(cur_sup[2], cur_buy[2]) - 0.03
        and max(cur_sup[1], cur_buy[1]) < min(cur_sup[3], cur_buy[3]) - 0.02
    )
    sup_bad = _contains_any_norm(cur_sup, r0, ("irn", "ackno", "ackdate", "buyersstate", "billto", "originalfor"))
    buy_bad = _contains_any_norm(cur_buy, r0, ("irn", "ackno", "ackdate", "sellersstate", "originalfor"))
    if overlap_parties or sup_bad or buy_bad:
        s_toks = [_norm_alnum(x) for x in (seller.get("name"), seller.get("gstin"), seller.get("phone")) if len(_norm_alnum(x)) >= 4]
        b_toks = [_norm_alnum(x) for x in (buyer.get("name"), buyer.get("gstin"), buyer.get("phone")) if len(_norm_alnum(x)) >= 4]
        s_anc = [b for b in r0 if b["v1"] <= v_ceil0 and not _box_is_rejected(b, ("billto", "shipto", "buyersstate", "originalfor")) and any(t in b["norm"] for t in s_toks)]
        b_anc = [b for b in r0 if b["v1"] <= v_ceil0 and not _box_is_rejected(b, ("sellersstate", "soldby", "originalfor")) and (any(t in b["norm"] for t in b_toks) or any(k in b["norm"] for k in ("billto", "shipto", "billedto")))]
        if (sup_bad or overlap_parties) and s_anc:
            fixed_sup = _column_locked_party_box(
                s_anc, r0, v_ceil=v_ceil0, other_anchors=b_anc, is_seller=True,
                extra_reject=("buyersstate", "billto", "shipto", "consignee"),
                keep_norms=("gstin", "state", "tel", "mob", "ph", "pan", "pin"),
            )
            if fixed_sup is not None:
                out["supplier_identity"] = (0, fixed_sup)
        if (buy_bad or overlap_parties) and b_anc:
            fixed_buy = _column_locked_party_box(
                b_anc, r0, v_ceil=v_ceil0, other_anchors=s_anc, is_seller=False,
                extra_reject=("sellersstate", "soldby", "sellerdetails"),
                keep_norms=("gstin", "state", "tel", "mob", "ph", "billto", "shipto", "pan", "pin", "urp"),
            )
            if fixed_buy is not None:
                out["buyer_direction"] = (0, fixed_buy)

    # 4. tax_summary_slab: scan all pages, fix blank-space/secondary-table misses & missing leftmost Rate%/GST(INR)
    best_tax = None
    for pg in pages_idx:
        cand = _locate_footer_tax_box(pg, canonical)
        if cand is not None and (best_tax is None or cand[1] > best_tax[2]):
            best_tax = (pg["pageIndex"], cand[0], cand[1])
    if best_tax is not None:
        cur_tax = out["tax_summary_slab"][1]
        cur_cnt = len(_boxes_inside(cur_tax, r0))
        cur_area_bleed = cur_tax is not None and ((cur_tax[2] - cur_tax[0]) * (cur_tax[3] - cur_tax[1]) > 0.14 or _contains_any_norm(cur_tax, r0, ("scheme", "roundoff", "netamountpayable")))
        if best_tax[0] > 0 or pg0.get("secondaryTableBox") is not None or cur_tax is None or cur_cnt < 2 or cur_area_bleed or best_tax[2] >= 2.2:
            out["tax_summary_slab"] = (best_tax[0], best_tax[1])

    # 5. discount_charges: scan all pages & keep strictly off Net Amount / Total Tax / Dr.Note / AdjVal / CGST / Round Off
    best_disc = None
    for pg in pages_idx:
        cand = _locate_footer_discount_box(pg, canonical, include_roundoff=False)
        if cand is not None and (best_disc is None or cand[1] > best_disc[2]):
            best_disc = (pg["pageIndex"], cand[0], cand[1])
    if best_disc is not None:
        cur_disc = out["discount_charges"][1]
        disc_bad = _contains_any_norm(
            cur_disc,
            r0,
            ("netamount", "totaltax", "drnote", "crnote", "adjval", "creditadj", "tcs", "cgst", "sgst", "igst", "roundoff", "rounding"),
        )
        if best_disc[0] > 0 or cur_disc is None or disc_bad:
            out["discount_charges"] = (best_disc[0], best_disc[1])

    # 5b. round_off: scan all pages independently of discount_charges
    best_ro = None
    for pg in pages_idx:
        cand_ro = _locate_footer_roundoff_box(pg, canonical)
        if cand_ro is not None and (best_ro is None or cand_ro[1] > best_ro[2]):
            best_ro = (pg["pageIndex"], cand_ro[0], cand_ro[1])
    if best_ro is not None:
        cur_ro = out.get("round_off", (0, None))[1]
        if best_ro[0] > 0 or cur_ro is None or best_ro[2] >= 2.0:
            out["round_off"] = (best_ro[0], best_ro[1])

    # 6. totals_words: scan ALL pages (e.g. Page 2 of multi-page bills) & include Net Amount / Total above words
    best_tot = None
    for pg in pages_idx:
        cand = _locate_footer_totals_box(pg, canonical, audit)
        if cand is not None and (best_tot is None or cand[1] > best_tot[2]):
            best_tot = (pg["pageIndex"], cand[0], cand[1])
    if best_tot is not None:
        cur_tot = out["totals_words"][1]
        if best_tot[0] > 0 or cur_tot is None or best_tot[1][1] < cur_tot[1] - 0.015:
            out["totals_words"] = (best_tot[0], best_tot[1])

    return out


def locate_agent_regions(
    image_paths: List[str],
    canonical: Dict[str, Any],
    audit: Optional[Dict[str, Any]] = None,
    agent_notes: Optional[Dict[str, Any]] = None,
    qr_info: Optional[Dict[str, Any]] = None,
    cache_dir: Optional[Path] = None,
    audit_child_agents: Optional[List[Dict[str, Any]]] = None,
    engine_used: str = "",
    pipeline_trace: Optional[Dict[str, Any]] = None,
    supplier_memory: Optional[Dict[str, Any]] = None,
    document_index: Optional[Dict[str, Any]] = None,
    prefer_agent_zones: bool = True,
    learned_region_labels: Optional[List[Dict[str, Any]]] = None,
    bypass_cache: bool = False,
) -> List[Dict[str, Any]]:
    """Build tight, orientation-aware, multi-page [x1,y1,x2,y2] regions using Agent-Emitted Zones + polished Method B fallback."""
    audit = audit or {}
    trace = pipeline_trace if isinstance(pipeline_trace, dict) else {}
    agent_notes = dict(agent_notes or (trace.get("agentNotes") if isinstance(trace.get("agentNotes"), dict) else {}) or {})
    if learned_region_labels is None:
        learned_region_labels = list(agent_notes.get("_learnedRegionLabels") or [])
    supplier_memory = supplier_memory if isinstance(supplier_memory, dict) else {}
    qr_info = qr_info or {}

    raw_children = audit_child_agents if audit_child_agents is not None else (trace.get("auditChildAgents") or audit.get("perAgentAudit") or [])
    audit_by_cat: Dict[str, Dict[str, Any]] = {}
    audit_status_by_cat: Dict[str, Tuple[bool, List[str]]] = {}
    for ch in raw_children:
        if not isinstance(ch, dict):
            continue
        cat = str(ch.get("category") or "")
        if cat:
            audit_by_cat[cat] = ch
            audit_status_by_cat[cat] = (
                bool(ch.get("passed", True)),
                list(ch.get("blocking") or []) + list(ch.get("warnings") or []),
            )

    seller = canonical.get("seller") if isinstance(canonical.get("seller"), dict) else {}
    buyer = canonical.get("buyer") if isinstance(canonical.get("buyer"), dict) else {}
    rows = canonical.get("rows") or []

    if document_index and isinstance(document_index.get("pages"), list) and document_index["pages"]:
        pages_idx = _reorient_document_index(document_index, canonical)
    else:
        doc_built = build_document_line_index(image_paths, canonical, cache_dir=cache_dir, bypass_cache=bypass_cache)
        pages_idx = doc_built["pages"]

    pg0 = pages_idx[0] if pages_idx else {"pageIndex": 0, "imagePath": "", "orient": "0", "detectedOrientationDeg": 0, "rawBoxes": [], "readingBoxes": [], "lines": [], "primaryTableBox": None, "secondaryTableBox": None}
    first_img = Path(pg0["imagePath"]) if pg0.get("imagePath") else None
    boxes: List[Dict[str, Any]] = pg0["rawBoxes"]
    qr_box_img: Optional[Tuple[float, float, float, float]] = None
    has_irn_or_qr = bool(
        qr_info.get("einvoice")
        or canonical.get("irn")
        or canonical.get("ackNo")
        or canonical.get("ackDate")
        or any(
            any(tok in rb["norm"] for tok in ("irn", "ackno", "ackdate", "ackdt", "einvdt", "invoicereferenceno"))
            and not any(k in rb["low"] for k in ("irn no: na", "irn: na"))
            for pg_c in pages_idx
            for rb in (pg_c.get("readingBoxes") or [])
        )
    )
    if has_irn_or_qr and first_img is not None and first_img.is_file():
        qr_box_img = _detect_qr_box(first_img)

    orient = pg0["orient"]
    orient_deg = pg0["detectedOrientationDeg"]
    r_boxes = pg0["readingBoxes"]

    # 1. Item table first (clamped above any secondary HSN tax summary table)
    table_uv = pg0.get("primaryTableBox")
    if table_uv is None:
        table_uv, v_table_top, v_table_bottom = _locate_table_band_and_box(r_boxes, canonical)
    else:
        v_table_top, v_table_bottom = table_uv[1], table_uv[3]
    hdr_v_ceil = max(0.14, v_table_top - 0.004) if table_uv is not None else 0.44

    # 2. Match exact anchors inside header band (exclude shared city names so Seller & Buyer never cross-match)
    def _distinct_addr_segs(addr: str, other_addr: str) -> List[str]:
        other_norm = _norm_alnum(other_addr)
        out: List[str] = []
        for seg in str(addr or "").split(",")[:3]:
            ns = _norm_alnum(seg)
            if len(ns) >= 10 and ns not in _COMMON_PLACE_WORDS and ns not in other_norm:
                out.append(ns)
        return out

    seller_ex = [_norm_alnum(str(seller.get("gstin") or "")), _norm_alnum(str(seller.get("pan") or ""))]
    seller_ex = [x for x in seller_ex if len(x) >= 10]
    seller_name_norm = _norm_alnum(str(seller.get("name") or ""))
    seller_ph = ["sellerdetails", "sellername", seller_name_norm] + _distinct_addr_segs(str(seller.get("address") or ""), str(buyer.get("address") or ""))
    sup_raw = _match_boxes(
        r_boxes,
        v_range=(0.0, hdr_v_ceil),
        exact_norms=seller_ex,
        phrase_norms=seller_ph,
        reject_norms=("billto", "billedto", "placeofsupply", "shipto", "for" + seller_name_norm[:6]),
    )
    sup_anchors = _cluster_filter(sup_raw, max_v_gap=0.18, max_u_gap=0.45)
    # Retain split right-side Seller GSTIN/PAN in the same vertical header strip (e.g. wide top seller banner)
    if sup_anchors and seller_ex:
        sv1 = min(b["v1"] for b in sup_anchors)
        sv2 = max(b["v2"] for b in sup_anchors)
        seen_sup = {id(b) for b in sup_anchors}
        for rb in sup_raw:
            if id(rb) not in seen_sup and any(ex in rb["norm"] for ex in seller_ex):
                if sv1 - 0.04 <= rb["vc"] <= sv2 + 0.08:
                    sup_anchors.append(rb)
                    seen_sup.add(id(rb))

    buyer_ex = [_norm_alnum(str(buyer.get("gstin") or "")), _norm_alnum(str(buyer.get("pan") or ""))]
    buyer_ex = [x for x in buyer_ex if len(x) >= 10]
    buyer_name_norm = _norm_alnum(str(buyer.get("name") or ""))
    buyer_ph = ["billto", "billedto", "placeofsupply", "buyerbillto", buyer_name_norm] + _distinct_addr_segs(str(buyer.get("address") or ""), str(seller.get("address") or ""))
    buy_raw = _match_boxes(
        r_boxes,
        v_range=(0.02, hdr_v_ceil),
        exact_norms=buyer_ex,
        phrase_norms=buyer_ph,
        reject_norms=("sellerdetails", "sellername", "sellersstate", "buyersstate", "fromaddress", "taxinvoice", "gstinvoice"),
    )
    buy_anchors = _cluster_filter(buy_raw, max_v_gap=0.20, max_u_gap=0.45)

    inv_no_str = str(canonical.get("invoiceNumber") or "").strip()
    inv_no_norm = _norm_alnum(inv_no_str)
    inv_date_str = str(canonical.get("invoiceDate") or "").strip()
    hdr_exact = [inv_no_norm] if len(inv_no_norm) >= 3 else []
    hdr_date_pats: List[re.Pattern[str]] = []
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", inv_date_str):
        y_s, m_s, d_s = inv_date_str.split("-")
        hdr_date_pats.append(re.compile(rf"(?<!\d){int(d_s):02d}[./-]{int(m_s):02d}[./-](?:{y_s}|{y_s[2:]})(?!\d)"))
    hdr_anchors = _cluster_filter(
        _match_boxes(
            r_boxes,
            v_range=(0.0, hdr_v_ceil),
            exact_norms=hdr_exact,
            phrase_norms=[
                "invoiceno", "billno", "invoicedate", "billdate", "dated",
                "sono", "sodate", "deldate", "deliverydate", "orderno",
                "beatname", "salesman", "salesrep", "pymtmode", "modeofpayment", "docno",
            ],
            regex_patterns=hdr_date_pats,
            reject_norms=("sellerdetails", "sellersstate", "buyersstate", "billto", "billedto", "gstin", "ewaybill"),
        ),
        max_v_gap=0.14,
        max_u_gap=0.45,
    )

    # Pull same-row label/value pairs strictly to the LEFT for Buyer (never cross right into Invoice Header column)
    buy_anchors = _pull_same_row_values(
        buy_anchors,
        r_boxes,
        exclude_boxes=sup_raw + sup_anchors + hdr_anchors,
        max_right_gap=0.0,
        max_left_gap=0.18,
        reject_norms=("sellerdetails", "sellername", "sellersstate", "buyersstate", "fromaddress", "taxinvoice", "gstinvoice"),
    )

    # Expand header blocks cleanly along their own columns (strictly above table band, resolved against neighbors)
    sup_uv = _expand_party_column(sup_anchors, r_boxes, v_floor=0.0, v_ceil=hdr_v_ceil, exclude_boxes=buy_anchors + hdr_anchors, pad_v=0.004)
    buy_uv = _expand_party_column(buy_anchors, r_boxes, v_floor=0.02, v_ceil=hdr_v_ceil, exclude_boxes=sup_anchors + hdr_anchors, pad_v=0.004)
    hdr_uv = _expand_party_column(hdr_anchors, r_boxes, v_floor=0.0, v_ceil=hdr_v_ceil, exclude_boxes=sup_anchors + buy_anchors, max_expand_down=0.08, pad_v=0.004)

    hdr_boxes_map: Dict[str, Optional[Tuple[float, float, float, float]]] = {
        "supplier_identity": sup_uv,
        "buyer_direction": buy_uv,
        "invoice_header": hdr_uv,
    }
    hdr_anchors_map = {
        "supplier_identity": sup_anchors,
        "buyer_direction": buy_anchors,
        "invoice_header": hdr_anchors,
    }
    _trim_overlapping_regions(
        hdr_boxes_map,
        hdr_anchors_map,
        [("supplier_identity", "buyer_direction"), ("supplier_identity", "invoice_header"), ("buyer_direction", "invoice_header")],
        gap=0.004,
    )
    sup_uv = hdr_boxes_map["supplier_identity"]
    buy_uv = hdr_boxes_map["buyer_direction"]
    hdr_uv = hdr_boxes_map["invoice_header"]

    # 3. HSN & GST %: prefer actual HSN codes + header inside the item table column; fallback to GST % / lower summary
    hsn_pats = _compile_hsn_patterns([str(r.get("hsnSac") or "") for r in rows[:16]])
    hsn_matches: List[Dict[str, Any]] = []
    if table_uv is not None:
        tbl_hsn = _match_boxes(
            r_boxes,
            v_range=(max(0.0, v_table_top - 0.004), min(1.0, v_table_bottom + 0.004)),
            u_range=(max(0.0, table_uv[0] - 0.01), min(1.0, table_uv[2] + 0.01)),
            phrase_norms=["hsncode", "hsnsac"],
            word_tokens=["hsn"],
            regex_patterns=hsn_pats,
            reject_norms=("gstin", "gstn", "tin", "goodscannotbesold"),
        )
        if tbl_hsn:
            # Keep tight vertical HSN column (clustered horizontally) & pull any dotted/plain HSN tokens in that column
            u_ord = sorted(tbl_hsn, key=lambda b: b["uc"])
            u_groups: List[List[Dict[str, Any]]] = [[u_ord[0]]]
            for b in u_ord[1:]:
                if b["u1"] - u_groups[-1][-1]["u2"] <= 0.14:
                    u_groups[-1].append(b)
                else:
                    u_groups.append([b])
            best_col = max(u_groups, key=lambda g: (sum(1 for x in g if any(p.search(x["text"]) for p in hsn_pats)), len(g)))
            col_u1 = min(b["u1"] for b in best_col) - 0.025
            col_u2 = max(b["u2"] for b in best_col) + 0.025
            hsn_matches = [
                rb for rb in r_boxes
                if (v_table_top - 0.004) <= rb["vc"] <= (v_table_bottom + 0.004)
                and rb["uc"] >= col_u1 and rb["uc"] <= col_u2
                and (
                    "hsn" in rb["norm"]
                    or any(p.search(rb["text"]) for p in hsn_pats)
                    or re.search(r"(?<!\d)\d{4,8}(?!\d)", re.sub(r"\.", "", rb["text"])) is not None
                )
                and not _box_is_rejected(rb, ("gstin", "gstn", "tin"))
            ]
    if not hsn_matches:
        hsn_matches = _cluster_filter(
            _match_boxes(
                r_boxes,
                v_range=(max(0.12, v_table_top - 0.015), min(0.94, max(v_table_bottom + 0.25, 0.88))),
                phrase_norms=["hsncode", "hsnsac", "cgst%", "sgst%", "igst%", "tax%"],
                word_tokens=["hsn"],
                regex_patterns=hsn_pats + [re.compile(r"\b(?:gst|cgst|sgst|igst)\s*(?:\(\s*%\s*\)|%)", re.IGNORECASE)],
                reject_norms=("gstin", "gstn", "tin", "goodscannotbesold"),
            ),
            max_v_gap=0.22,
            max_u_gap=0.30,
        )
    hsn_uv = _union_reading_boxes(hsn_matches, pad_u=0.008, pad_v=0.006)

    # 4. Lower summary band: strictly at/below bottom of item table with clean disjoint ownership
    v_sum_floor = max(0.32, v_table_bottom - 0.008) if table_uv is not None else 0.45
    sum_reject_extra = (
        ("for" + seller_name_norm[:6],) if len(seller_name_norm) >= 6 else ()
    ) + ("totalsave", "freeproduct", "collamt", "swarna", "from1", "taxamountinwords")
    sum_reject_base = (
        "gstin", "goodscannotbesold", "jurisdiction", "termsconditions",
        "authorised", "authorized", "openingbalance", "closingbalance", "currentbill",
    ) + sum_reject_extra

    tot_floor = max(v_sum_floor, 0.45)
    tot_amt_val = float(canonical.get("invoiceTotal") or 0.0)
    tot_amts = [tot_amt_val]
    # Avoid matching bare integers like "Coll.Amt 12219" without decimals in totals_words unless paired with Grand Total/Net Payable
    tot_dec_pats: List[re.Pattern[str]] = []
    if tot_amt_val > 0.0:
        s_tot = f"{abs(tot_amt_val):.2f}"
        wh, fr = s_tot.split(".")
        wh_re = ",?".join(list(wh)) if len(wh) > 3 else re.escape(wh)
        tot_dec_pats.append(re.compile(rf"(?<!\d){wh_re}\.{fr}(?!\d)"))
    tot_word_pat = re.compile(r"\b(?:rs\.?\s+[a-z]+|[a-z]+\s+(?:thousand|hundred|lakhs?|crores?))\b", re.IGNORECASE)
    tot_raw = _match_boxes(
        r_boxes,
        v_range=(tot_floor, 0.99),
        phrase_norms=[
            "netpayable", "netamountpayable", "netamtpayable", "grandtotal",
            "invoiceamt", "netinvoiceamount", "invoicetotal", "totalpayable",
            "amountinwords", "amountchargeable", "rupeesonly", "inwords",
        ],
        word_tokens=["rupees"],
        regex_patterns=tot_dec_pats + [tot_word_pat],
        reject_norms=sum_reject_base + (
            "roundoff", "crnote", "creditnote", "drnote", "totalscheme",
            "otherdisc", "dbdisc", "specialdisc", "discountallowed", "lessdiscount", "subtotal",
        ),
    )

    disc_amts = [
        float(canonical.get("invoiceDiscount") or 0.0),
        float(canonical.get("creditNoteTotal") or 0.0),
    ]
    disc_non_zero_pats = _compile_amount_patterns([v for v in disc_amts if v >= 0.05])
    disc_extra_reject = ("discamt", "otherdiscamt") if float(canonical.get("invoiceDiscount") or 0.0) <= 0.0 else ()
    disc_raw = _match_boxes(
        r_boxes,
        v_range=(v_sum_floor, 0.96),
        phrase_norms=[
            "totalscheme", "schemeamt", "schemedisc", "schemediscount",
            "specialdisc", "dbdisc", "otherdisc", "addlsalesdisc", "salesspecldisc",
            "discountallowed", "lessdiscount", "discamt", "otherdiscamt",
            "crnote", "creditnote", "creditadj", "drnote", "dbnote",
            "cdamt", "sramt",
        ],
        regex_patterns=disc_non_zero_pats,
        reject_norms=sum_reject_base + disc_extra_reject + (
            "netpayable", "netamountpayable", "netamtpayable", "grandtotal", "netinvoiceamount",
            "netamount", "netamt", "tcsbase", "nonproductdisc", "tcsus",
            "amountinwords", "amountchargeable", "rupeesonly", "taxableamt", "taxablevalue",
            "taxamount", "totaltaxamt", "gstinr", "materialvalue", "cgst", "sgst", "igst",
            "thousand", "hundred", "rupees", "roundoff", "rounding",
        ),
    )

    ro_val = abs(float(canonical.get("roundOff") or 0.0))
    ro_pats = _compile_amount_patterns([ro_val] if ro_val >= 0.005 else [])
    ro_raw = _match_boxes(
        r_boxes,
        v_range=(max(0.28, v_sum_floor - 0.06), 0.96),
        phrase_norms=["roundoff", "rounding"],
        reject_norms=sum_reject_base + (
            "netpayable", "netamountpayable", "netamtpayable", "grandtotal", "netinvoiceamount",
            "netamount", "netamt", "taxableamt", "taxablevalue", "cgst", "sgst", "igst",
            "hsncode", "amountinwords", "totalscheme", "schemedisc", "otherdisc", "dbdisc",
        ),
    )
    ro_anchors = _cluster_filter(ro_raw, max_v_gap=0.06, max_u_gap=0.78) if ro_raw else []
    ro_full = _pull_same_row_values(
        ro_anchors,
        r_boxes,
        exclude_boxes=disc_raw + tot_raw,
        exclude_block_boxes=disc_raw + tot_raw,
        max_right_gap=0.45,
        max_left_gap=0.0,
        reject_norms=sum_reject_base + ("netpayable", "netamtpayable", "grandtotal", "taxableamt", "cgst", "sgst", "igst", "totalscheme"),
    ) if ro_anchors else []
    ro_uv = _union_reading_boxes(ro_full, pad_u=0.008, pad_v=0.005) if ro_full else None

    tax_amts = [
        float(canonical.get("taxableTotal") or 0.0),
        float(canonical.get("cgstTotal") or 0.0),
        float(canonical.get("sgstTotal") or 0.0),
        float(canonical.get("igstTotal") or 0.0),
    ]
    tax_raw = _match_boxes(
        r_boxes,
        v_range=(v_sum_floor, 0.96),
        phrase_norms=["taxsummary", "taxableamt", "taxablevalue", "taxamount", "totaltaxamt", "gstinr", "cgstamt", "sgstamt", "cgst%", "sgst%"],
        word_tokens=["cgst", "sgst", "igst", "cess"],
        regex_patterns=_compile_amount_patterns(tax_amts) + [re.compile(r"\b(?:g|cg|sg|ig)st\s*(?:\(\s*%\s*\)|%)", re.IGNORECASE)],
        reject_norms=sum_reject_base + (
            "materialvalue", "totalscheme", "otherdisc", "dbdisc", "specialdisc",
            "roundoff", "crnote", "creditnote", "netpayable", "netamountpayable",
            "netamtpayable", "grandtotal", "netinvoiceamount", "netamount", "netamt",
            "tcsbase", "nonproductdisc", "amountinwords", "amountchargeable",
        ),
    )

    # Drop numeric-only tax_raw cells that actually belong to a rejected left summary row (e.g. Material Value 554.70)
    rej_summary_rows = _match_boxes(
        r_boxes,
        v_range=(v_sum_floor, 0.96),
        phrase_norms=["materialvalue", "totalscheme", "otherdisc", "dbdisc", "specialdisc", "subtotal"],
    )
    if rej_summary_rows and tax_raw:
        tax_raw = [
            b for b in tax_raw
            if re.search(r"[a-z]", b["low"]) or not any(
                abs(b["vc"] - rj["vc"]) <= 0.015 and -0.005 <= (b["u1"] - rj["u2"]) <= 0.16
                for rj in rej_summary_rows
            )
        ]

    # Compute primary clusters FIRST so block-level column stops accurately prevent cross-column jumps
    tot_anchors = _cluster_filter(tot_raw, max_v_gap=0.14, max_u_gap=0.85, prefer_v_high=True)
    tot_strong = [
        b for b in tot_anchors
        if any(k in b["norm"] for k in ("netpayable", "netamountpayable", "netamtpayable", "grandtotal", "netinvoice", "amountinwords", "amountchargeable", "rupees"))
        or bool(tot_word_pat.search(b["text"]))
    ]
    if tot_strong:
        tv_min = min(b["v1"] for b in tot_strong) - 0.025
        tot_anchors = [b for b in tot_anchors if b["v1"] >= tv_min]

    disc_v_clusters: List[List[Dict[str, Any]]] = []
    if disc_raw:
        for b in sorted(disc_raw, key=lambda x: x["vc"]):
            placed = False
            for c in disc_v_clusters:
                if min(abs(b["vc"] - p["vc"]) for p in c) <= 0.14:
                    c.append(b)
                    placed = True
                    break
            if not placed:
                disc_v_clusters.append([b])
    disc_anchors: List[Dict[str, Any]] = []
    if disc_v_clusters:
        best_v_disc = max(disc_v_clusters, key=lambda c: len(c))
        u_ord = sorted(best_v_disc, key=lambda b: b["uc"])
        disc_u_groups: List[List[Dict[str, Any]]] = [[u_ord[0]]]
        for b in u_ord[1:]:
            if b["u1"] - disc_u_groups[-1][-1]["u2"] <= 0.15:
                disc_u_groups[-1].append(b)
            else:
                disc_u_groups.append([b])
        disc_anchors = max(
            disc_u_groups,
            key=lambda g: (
                sum(1 for b in g if any(k in b["norm"] for k in ("scheme", "discount", "crnote", "credit", "dbnote", "cdamt"))) > 0,
                sum(1 for b in g if any(p.search(b["text"]) for p in disc_non_zero_pats)),
                sum(1 for b in g if any(k in b["norm"] for k in ("scheme", "discount"))),
                len(g),
            ),
        )

    tax_anchors = _cluster_filter(tax_raw, max_v_gap=0.14, max_u_gap=0.15, prefer_v_high=True)

    # Keep right-hand GRAND TOTAL intact instead of stretching diagonally across tax/discount blocks (e.g. bairava_6126)
    if tot_anchors:
        t_u_lo = min(b["u1"] for b in tot_anchors)
        t_u_hi = max(b["u2"] for b in tot_anchors)
        t_v_lo = min(b["v1"] for b in tot_anchors)
        t_v_hi = max(b["v2"] for b in tot_anchors)
        blockers_mid = [
            b for b in (tax_anchors + disc_anchors)
            if t_u_lo < b["uc"] < t_u_hi and t_v_lo < b["vc"] < t_v_hi
        ]
        if blockers_mid:
            blk_v_hi = max(b["v2"] for b in blockers_mid)
            bottom_tot = [b for b in tot_anchors if b["v1"] >= blk_v_hi - 0.012]
            if bottom_tot:
                tot_anchors = bottom_tot

    # Keep middle Credit Note table separate when totals_words forms a dedicated right column (e.g. gangadhareshwara)
    if disc_anchors and tot_anchors:
        tot_u1 = min(b["u1"] for b in tot_anchors)
        if tot_u1 >= 0.60:
            left_disc = [b for b in disc_anchors if b["u2"] <= tot_u1 + 0.005]
            if len(left_disc) >= 2 and any(k in b["norm"] for b in left_disc for k in ("crnot", "credit", "qps", "scheme", "discount")):
                disc_anchors = left_disc

    tot_full = _pull_same_row_values(
        tot_anchors,
        r_boxes,
        exclude_boxes=disc_raw + tax_raw,
        exclude_block_boxes=disc_anchors + tax_anchors,
        max_right_gap=0.35,
        max_left_gap=0.0,
        reject_norms=sum_reject_base + ("roundoff", "crnote", "creditnote", "taxamount", "taxableamt", "subtotal"),
    )
    tot_uv = _union_reading_boxes(tot_full, pad_u=0.008, pad_v=0.005)

    # If disc cluster spans top header to bottom total in a narrow column (e.g. Scheme Discount Details .. Total Scheme Discount), include intermediate rows
    if len(disc_anchors) >= 2:
        du1, dv1, du2, dv2 = (
            min(b["u1"] for b in disc_anchors) - 0.02,
            min(b["v1"] for b in disc_anchors) - 0.004,
            min(min((b["u1"] - 0.005 for b in tax_anchors if b["u1"] > min(x["u2"] for x in disc_anchors)), default=1.0), max(b["u2"] for b in disc_anchors) + 0.015),
            max(b["v2"] for b in disc_anchors) + 0.004,
        )
        seen_d = {id(b) for b in disc_anchors}
        ex_nt = {id(b) for b in tax_raw + tot_raw}
        for rb in r_boxes:
            if id(rb) in seen_d or id(rb) in ex_nt:
                continue
            if dv1 <= rb["vc"] <= dv2 and rb["u1"] >= du1 and rb["u2"] <= min(0.95, du2):
                if not _box_is_rejected(rb, sum_reject_base + ("taxableamt", "cgst", "sgst", "igst", "hsncode", "netpayable", "netamtpayable", "netamount", "grandtotal", "thousand", "hundred")):
                    disc_anchors.append(rb)
                    seen_d.add(id(rb))
    disc_max_right = 0.18 if (tot_anchors and min(b["u1"] for b in tot_anchors) >= 0.60 and max((b["u2"] for b in disc_anchors), default=0.0) <= min(b["u1"] for b in tot_anchors) + 0.01) else 0.58
    disc_full = _pull_same_row_values(
        disc_anchors,
        r_boxes,
        exclude_boxes=tax_raw + tot_raw,
        exclude_block_boxes=tax_anchors + tot_anchors,
        max_right_gap=disc_max_right,
        max_left_gap=0.15,
        reject_norms=sum_reject_base + ("taxableamt", "cgst", "sgst", "igst", "netpayable", "netamtpayable", "netamount", "tcsbase", "grandtotal", "thousand", "hundred", "rupees"),
    )
    disc_uv = _union_reading_boxes(disc_full, pad_u=0.008, pad_v=0.005)

    # Expand lower HSN/GST tax summary table vertically (to pull numeric rows & left HSN column in tax summary block)
    tax_full = list(tax_anchors)
    if tax_full:
        tv_lo = min(b["v1"] for b in tax_full)
        tv_hi = max(b["v2"] for b in tax_full)
        tu_lo = min(b["u1"] for b in tax_full)
        tu_hi = max(b["u2"] for b in tax_full)
        is_tax_table_hdr = any(k in b["norm"] for b in tax_full for k in ("taxableamt", "taxablevalue", "cgstamt", "sgstamt", "cgst", "sgst"))
        seen_t = {id(b) for b in tax_full}
        ex_dt = {id(b) for b in disc_raw + tot_raw}
        if is_tax_table_hdr:
            # Check for left-hand HSN/SAC / Rate% column in the same lower summary band (e.g. nilgiri)
            for rb in r_boxes:
                if id(rb) in seen_t or id(rb) in ex_dt:
                    continue
                if tv_lo - 0.008 <= rb["vc"] <= tv_hi + 0.055:
                    tn = rb["norm"]
                    if ("hsnsac" in tn or "hsncode" in tn or "rate%" in tn or tn == "total" or (tu_lo - 0.01 <= rb["uc"] <= tu_hi + 0.02)):
                        if not rb["text"].lstrip().startswith("-") and not _box_is_rejected(rb, sum_reject_base + ("materialvalue", "totalscheme", "otherdisc", "roundoff", "netpayable", "netamtpayable", "netamount", "netamt", "tcsbase", "nonproductdisc", "grandtotal", "amountchargeable", "amountinwords", "rupees")):
                            if (re.search(r"\d", rb["text"]) and not any(abs(rb["vc"] - rj["vc"]) <= 0.015 and -0.005 <= (rb["u1"] - rj["u2"]) <= 0.16 for rj in rej_summary_rows)) or any(k in tn for k in ("hsn", "rate", "tax", "cgst", "sgst", "igst", "total", "value", "amt", "amount")):
                                tax_full.append(rb)
                                seen_t.add(id(rb))
                                if "hsnsac" in tn or "hsncode" in tn or tn == "total":
                                    tax_anchors.append(rb)
            has_hsn_col = any("hsnsac" in b["norm"] or "hsncode" in b["norm"] for b in tax_full)
            hsn_u1 = min((b["u1"] for b in tax_full if "hsnsac" in b["norm"] or "hsncode" in b["norm"]), default=min(b["u1"] for b in tax_full))
            # Pull numeric cells aligned horizontally under tax summary header without crossing into left discount/scheme column
            if tax_full:
                disc_left_wall = max(
                    (b["u2"] + 0.005 for b in disc_anchors if b["vc"] >= tv_lo - 0.03 and b["vc"] <= tv_hi + 0.06 and b["u2"] <= tu_lo + 0.01),
                    default=0.0,
                )
                nt_lo = max(disc_left_wall, (hsn_u1 - 0.14) if has_hsn_col else (tu_lo - 0.005))
                nt_hi = max(b["u2"] for b in tax_full) + 0.025
                nv_hi = max(b["v2"] for b in tax_full) + 0.022
                for rb in r_boxes:
                    if id(rb) in seen_t or id(rb) in ex_dt:
                        continue
                    if tv_lo - 0.005 <= rb["vc"] <= min(0.95, nv_hi) and nt_lo <= rb["uc"] <= nt_hi:
                        if re.search(r"\d", rb["text"]) and not rb["text"].lstrip().startswith("-") and not any(abs(rb["vc"] - rj["vc"]) <= 0.015 and -0.005 <= (rb["u1"] - rj["u2"]) <= 0.16 for rj in rej_summary_rows) and not _box_is_rejected(rb, sum_reject_base + ("materialvalue", "totalscheme", "roundoff", "netpayable", "netamtpayable", "netamount", "netamt", "tcsbase", "nonproductdisc", "grandtotal", "seal")):
                            tax_full.append(rb)
                            seen_t.add(id(rb))
                            if has_hsn_col:
                                tax_anchors.append(rb)
        tax_full = _pull_same_row_values(
            tax_full,
            r_boxes,
            exclude_boxes=disc_raw + tot_raw,
            exclude_block_boxes=disc_anchors + tot_anchors,
            max_right_gap=0.25,
            max_left_gap=0.0,
            reject_norms=sum_reject_base + ("materialvalue", "totalscheme", "roundoff", "netpayable", "netamtpayable", "netamount", "netamt", "tcsbase", "nonproductdisc", "grandtotal", "crnote"),
        )
    tax_uv = _union_reading_boxes(tax_full, pad_u=0.008, pad_v=0.005)

    sum_boxes_map: Dict[str, Optional[Tuple[float, float, float, float]]] = {
        "tax_summary_slab": tax_uv,
        "discount_charges": disc_uv,
        "round_off": ro_uv,
        "totals_words": tot_uv,
    }
    sum_anchors_map = {
        "tax_summary_slab": tax_anchors,
        "discount_charges": disc_full or disc_anchors,
        "round_off": ro_full or ro_anchors,
        "totals_words": tot_anchors,
    }
    _trim_overlapping_regions(
        sum_boxes_map,
        sum_anchors_map,
        [
            ("tax_summary_slab", "discount_charges"),
            ("tax_summary_slab", "round_off"),
            ("tax_summary_slab", "totals_words"),
            ("discount_charges", "round_off"),
            ("discount_charges", "totals_words"),
            ("round_off", "totals_words"),
        ],
        gap=0.004,
    )
    tax_uv = sum_boxes_map["tax_summary_slab"]
    disc_uv = sum_boxes_map["discount_charges"]
    ro_uv = sum_boxes_map["round_off"]
    tot_uv = sum_boxes_map["totals_words"]

    uv_by_agent: Dict[str, Optional[Tuple[float, float, float, float]]] = {
        "supplier_identity": sup_uv,
        "buyer_direction": buy_uv,
        "invoice_header": hdr_uv,
        "line_items": table_uv,
        "hsn_classification": hsn_uv,
        "tax_summary_slab": tax_uv,
        "discount_charges": disc_uv,
        "round_off": ro_uv,
        "totals_words": tot_uv,
    }

    dispatched = list(trace.get("dispatchedCategories") or [])
    two_stage = (trace.get("twoStageVerification") or audit.get("two_stage_verification") or {})
    if not isinstance(two_stage, dict):
        two_stage = {}
    th_assisted = bool(trace.get("tableHelperAssisted")) or bool(trace.get("tableAnalyzerRan")) or ("GLM" in str(engine_used or ""))
    th_model = str(trace.get("tableHelperModel") or ("GLM-OCR-Q8_0" if th_assisted else ""))
    qwen_esc = bool(trace.get("qwenEscalated")) or ("Qwen" in str(engine_used or "")) or bool(two_stage.get("stage2AiCrossChecked"))

    qr_page_idx = 0
    if qr_box_img is None and has_irn_or_qr:
        for pg in pages_idx[1:]:
            p_path = Path(pg["imagePath"]) if pg.get("imagePath") else None
            if p_path is not None and p_path.is_file():
                cand_qr = _detect_qr_box(p_path)
                if cand_qr is not None:
                    qr_box_img = cand_qr
                    qr_page_idx = pg["pageIndex"]
                    break
        if qr_box_img is None:
            for pg in pages_idx:
                txt_uv = _locate_qr_authority_text_box(pg, canonical)
                if txt_uv is not None:
                    qr_box_img = _reading_box_to_image(txt_uv[0], txt_uv[1], txt_uv[2], txt_uv[3], pg["orient"])
                    qr_page_idx = pg["pageIndex"]
                    break

    method_b_map = _polish_method_b_multipage(pages_idx, uv_by_agent, canonical, audit, qr_info)
    method_a_map = (
        locate_agent_regions_from_agents(
            pages_idx,
            canonical,
            audit,
            agent_notes,
            qr_info,
            learned_region_labels=learned_region_labels,
        )
        if prefer_agent_zones
        else {}
    )
    # Also allow learned_region_labels to locate zones directly when prefer_agent_zones or Method A had no evidenceSpans
    learned_zone_agents: set[str] = set(agent_notes.get("_learnedZoneAgents") or [])
    if learned_region_labels:
        for ag_l in AGENT_ORDER:
            if ag_l in learned_zone_agents and ag_l in method_a_map:
                continue
            best_l = None
            for pg in pages_idx:
                cand_l = _locate_by_learned_labels(pg, ag_l, learned_region_labels, canonical)
                if cand_l is not None and (best_l is None or cand_l[1] > best_l[2]):
                    best_l = (pg["pageIndex"], cand_l[0], cand_l[1])
            if best_l is not None:
                # Never let a narrow single-label learned match shrink a multi-row table zone
                # (e.g. matching one column header "Rate (INR)" instead of the full Line Items table).
                _allow_learned_override = True
                if ag_l in ("line_items", "hsn_classification"):
                    _cand_uv = best_l[1]
                    _cand_w = max(0.0, _cand_uv[2] - _cand_uv[0])
                    _cand_h = max(0.0, _cand_uv[3] - _cand_uv[1])
                    _cand_area = _cand_w * _cand_h
                    _existing = method_a_map.get(ag_l) or method_b_map.get(ag_l)
                    if _existing is not None and _existing[1] is not None:
                        _ex_uv = _existing[1]
                        _ex_w = max(0.0, _ex_uv[2] - _ex_uv[0])
                        _ex_h = max(0.0, _ex_uv[3] - _ex_uv[1])
                        _ex_area = _ex_w * _ex_h
                        if _ex_area > 0.01 and (_cand_area < _ex_area * 0.45 or (ag_l == "line_items" and _cand_w < 0.25 and _ex_w >= 0.40)):
                            _allow_learned_override = False
                if _allow_learned_override:
                    method_a_map[ag_l] = (best_l[0], best_l[1], min(0.95, 0.55 + 0.1 * best_l[2]))
                    learned_zone_agents.add(ag_l)
    if method_a_map:
        def _uv_iou(u_a: Optional[Tuple[float, float, float, float]], u_b: Optional[Tuple[float, float, float, float]]) -> float:
            if u_a is None or u_b is None:
                return 0.0
            ix1 = max(u_a[0], u_b[0])
            iy1 = max(u_a[1], u_b[1])
            ix2 = min(u_a[2], u_b[2])
            iy2 = min(u_a[3], u_b[3])
            if ix2 <= ix1 or iy2 <= iy1:
                return 0.0
            inter = (ix2 - ix1) * (iy2 - iy1)
            area_a = max(1e-6, (u_a[2] - u_a[0]) * (u_a[3] - u_a[1]))
            area_b = max(1e-6, (u_b[2] - u_b[0]) * (u_b[3] - u_b[1]))
            return inter / max(1e-6, area_a + area_b - inter)

        for ag1, ag2 in (
            ("supplier_identity", "buyer_direction"),
            ("supplier_identity", "invoice_header"),
            ("buyer_direction", "invoice_header"),
            ("tax_summary_slab", "discount_charges"),
            ("tax_summary_slab", "round_off"),
            ("tax_summary_slab", "totals_words"),
            ("discount_charges", "round_off"),
            ("discount_charges", "totals_words"),
            ("round_off", "totals_words"),
        ):
            ma1 = method_a_map.get(ag1)
            ma2 = method_a_map.get(ag2)
            if not (ma1 and ma2 and ma1[1] is not None and ma2[1] is not None and ma1[0] == ma2[0]):
                continue
            iou_a = _uv_iou(ma1[1], ma2[1])
            if iou_a <= 0.06:
                continue
            mb1 = method_b_map.get(ag1)
            mb2 = method_b_map.get(ag2)
            iou_b = _uv_iou(mb1[1], mb2[1]) if (mb1 and mb2 and mb1[0] == mb2[0]) else iou_a
            if iou_b < iou_a:
                # Fall back the colliding Method A pair cleanly to disjoint Polished Method B
                method_a_map.pop(ag1, None)
                method_a_map.pop(ag2, None)

    regions: List[Dict[str, Any]] = []
    for ag in AGENT_ORDER:
        chosen_p = 0
        zone_method = "heuristic_fallback"
        coords: Optional[Tuple[float, float, float, float]] = None

        ma = method_a_map.get(ag)
        mb_p, mb_uv = method_b_map.get(ag, (0, uv_by_agent.get(ag)))

        if ma is not None and ma[1] is not None and ma[2] >= 0.45:
            ma_p, ma_uv, _conf = ma
            if (ma_uv[2] - ma_uv[0]) > 0.008 and (ma_uv[3] - ma_uv[1]) > 0.008:
                chosen_p = ma_p
                target_pg = pages_idx[chosen_p] if 0 <= chosen_p < len(pages_idx) else pg0
                coords = _reading_box_to_image(ma_uv[0], ma_uv[1], ma_uv[2], ma_uv[3], target_pg["orient"])
                zone_method = "learned_label_match" if ag in learned_zone_agents else "agent_emitted"

        if coords is None:
            if ag == "qr_authority":
                chosen_p = qr_page_idx
                target_pg = pages_idx[chosen_p] if 0 <= chosen_p < len(pages_idx) else pg0
                if qr_box_img is not None:
                    coords = qr_box_img
                else:
                    uv = mb_uv
                    coords = _reading_box_to_image(uv[0], uv[1], uv[2], uv[3], target_pg["orient"]) if uv is not None else None
            else:
                chosen_p = mb_p
                target_pg = pages_idx[chosen_p] if 0 <= chosen_p < len(pages_idx) else pg0
                coords = _reading_box_to_image(mb_uv[0], mb_uv[1], mb_uv[2], mb_uv[3], target_pg["orient"]) if mb_uv is not None else None
            zone_method = "heuristic_fallback"

        pg_orient_deg = int((pages_idx[chosen_p] if 0 <= chosen_p < len(pages_idx) else pg0).get("detectedOrientationDeg") or 0)
        passed, issues = audit_status_by_cat.get(ag, (True, []))

        if ag == "supplier_identity" and not audit.get("seller_gstin_valid", True):
            passed = False
            issues = issues or ["Seller GSTIN checksum invalid or missing."]
        elif ag == "buyer_direction" and not audit.get("buyer_gstin_valid", True):
            passed = False
            issues = issues or ["Buyer GSTIN checksum invalid or missing."]
        elif ag == "invoice_header" and audit.get("missing_invoice_date"):
            passed = False
            issues = issues or ["Invoice Date missing."]
        elif ag == "tax_summary_slab" and (not audit.get("tax_match", True) or not audit.get("slab_match", True)):
            passed = False
        elif ag == "totals_words" and (not audit.get("grand_balanced", True) or not audit.get("words_match", True)):
            passed = False

        # Sparse/rejected-bill safety: when real OCR word boxes exist on the page (>=3 boxes, never blank images),
        # keep a real text-band box for core agents that failed audit or have extracted data so rejected bills never
        # show agents in the list with missing boxes on the photo.
        if coords is None and len(r_boxes) >= 3 and ag in (
            "supplier_identity",
            "buyer_direction",
            "invoice_header",
            "line_items",
            "totals_words",
        ):
            has_core_value = (
                (ag == "supplier_identity" and bool(seller.get("name") or seller.get("gstin")))
                or (ag == "buyer_direction" and bool(buyer.get("name") or buyer.get("gstin")))
                or (ag == "invoice_header" and bool(canonical.get("invoiceNumber") or canonical.get("invoiceDate")))
                or (ag == "line_items" and bool(rows))
                or (ag == "totals_words" and float(canonical.get("invoiceTotal") or 0.0) > 0.0)
            )
            is_rejected_bill = not bool(audit.get("fully_balanced", True))
            if (not passed) or has_core_value or is_rejected_bill:
                if ag in ("supplier_identity", "buyer_direction", "invoice_header"):
                    band_cands = [b for b in r_boxes if b["v1"] <= max(0.38, hdr_v_ceil)]
                    if ag == "invoice_header":
                        right_cands = [b for b in band_cands if b["uc"] >= 0.45]
                        if right_cands:
                            band_cands = right_cands
                    elif ag == "buyer_direction":
                        mid_cands = [b for b in band_cands if b["vc"] >= 0.10]
                        if mid_cands:
                            band_cands = mid_cands
                elif ag == "line_items":
                    band_cands = [b for b in r_boxes if 0.22 <= b["vc"] <= 0.80]
                else:
                    band_cands = [b for b in r_boxes if b["v2"] >= 0.65]
                band_uv = _union_reading_boxes(band_cands, pad_u=0.01, pad_v=0.008) if band_cands else None
                if band_uv is not None:
                    chosen_p = 0
                    coords = _reading_box_to_image(band_uv[0], band_uv[1], band_uv[2], band_uv[3], pg0["orient"])
                    pg_orient_deg = int(pg0.get("detectedOrientationDeg") or 0)
                    zone_method = "band_fallback"

        has_region = coords is not None and (coords[2] - coords[0]) > 0.005 and (coords[3] - coords[1]) > 0.005
        x1, y1, x2, y2 = coords if has_region and coords is not None else (0.0, 0.0, 0.0, 0.0)

        note = agent_notes.get(ag) if isinstance(agent_notes.get(ag), dict) else {}
        formula = str(note.get("formulaText") or "")
        props = {str(k): str(v) for k, v in (note.get("properties") or {}).items()}
        props["zoneMethod"] = zone_method

        extracted_by, sub_agent, child_agent, chain = _build_agent_provenance(
            ag,
            engine_used=engine_used,
            dispatched=dispatched,
            agent_notes=agent_notes,
            audit_by_cat=audit_by_cat,
            two_stage=two_stage,
            supplier_memory=supplier_memory,
            qr_info=qr_info,
            table_helper_assisted=th_assisted,
            table_helper_model=th_model,
            qwen_escalated=qwen_esc,
        )

        summary = _summarize_agent(ag, canonical, audit, props)
        regions.append({
            "agentName": ag,
            "displayName": AGENT_DISPLAY_NAMES.get(ag, ag),
            "pageIndex": int(chosen_p),
            "x1": float(x1),
            "y1": float(y1),
            "x2": float(x2),
            "y2": float(y2),
            "hasRegion": bool(has_region),
            "isUserDrawn": False,
            "detectedOrientationDeg": pg_orient_deg,
            "zoneMethod": zone_method,
            "passed": bool(passed),
            "summary": summary,
            "issueText": "; ".join(dict.fromkeys(str(x) for x in issues if x)),
            "formulaText": formula,
            "sourceEngine": extracted_by,
            "extractedBy": extracted_by,
            "subAgent": sub_agent,
            "childAgent": child_agent,
            "provenanceChain": chain,
            "userHint": "",
            "isModified": False,
            "properties": props,
        })
    return regions


def _summarize_agent(ag: str, canonical: Dict[str, Any], audit: Dict[str, Any], props: Dict[str, str]) -> str:
    s = canonical.get("seller") or {}
    b = canonical.get("buyer") or {}
    if ag == "supplier_identity":
        return f"{s.get('name') or 'Unknown'} · {s.get('gstin') or 'No GSTIN'}"
    if ag == "buyer_direction":
        return f"{b.get('name') or 'Buyer'} · {b.get('gstin') or 'URP/Missing'}"
    if ag == "invoice_header":
        return f"{canonical.get('invoiceNumber') or 'No#'} · {canonical.get('invoiceDate') or 'No Date'}"
    if ag == "line_items":
        rows = canonical.get("rows") or []
        return f"{len(rows)} row(s) · Basis: {canonical.get('taxBasis', 'Exclusive')}"
    if ag == "hsn_classification":
        rows = canonical.get("rows") or []
        rates = sorted({f"{float(r.get('gstRate') or 0):g}%" for r in rows})
        return f"Slabs: {', '.join(rates) or '0%'}"
    if ag == "discount_charges":
        box_disc = props.get("boxDiscountAmount")
        box_cn = props.get("boxCreditNoteAmount")
        if box_disc is not None or box_cn is not None:
            try:
                b_d = float(box_disc or 0.0)
            except Exception:
                b_d = 0.0
            try:
                b_c = float(box_cn or 0.0)
            except Exception:
                b_c = 0.0
            b_mode = str(props.get("boxDiscountMode") or canonical.get("discountMode") or "PreTax").strip()
            net_tag = " · in Taxable" if str(props.get("boxAlreadyNetted") or "").lower() == "true" else ""
            if b_d > 0 and b_c > 0:
                return f"Disc: {b_d:.2f} ({b_mode}{net_tag}) · CN: {b_c:.2f}"
            if b_c > 0 and b_d <= 0:
                return f"CN: {b_c:.2f}"
            return f"Disc: {b_d:.2f} ({b_mode}{net_tag})"
        eff_disc = max(float(canonical.get("discountTotal") or 0.0), float(canonical.get("invoiceDiscount") or 0.0))
        d_mode = str(canonical.get("discountMode") or "PreTax")
        cn = float(canonical.get("creditNoteTotal") or 0.0)
        return f"Disc: {eff_disc:.2f} ({d_mode}) · CN: {cn:.2f}" if cn > 0 else f"Disc: {eff_disc:.2f} ({d_mode})"
    if ag == "round_off":
        return f"Round Off: {float(canonical.get('roundOff') or 0.0):+.2f}"
    if ag == "tax_summary_slab":
        return f"Taxable {float(canonical.get('taxableTotal') or 0):.2f} + Tax {float(canonical.get('cgstTotal') or 0)+float(canonical.get('sgstTotal') or 0)+float(canonical.get('igstTotal') or 0):.2f}"
    if ag == "totals_words":
        return f"Total {float(canonical.get('invoiceTotal') or 0):.2f} (Words {float(audit.get('amount_in_words') or 0):.2f})"
    irn_s = str(canonical.get("irn") or "").strip()
    ack_s = str(canonical.get("ackNo") or "").strip()
    ack_dt = str(canonical.get("ackDate") or "").strip()
    if props.get("detected") == "true" or irn_s or ack_s or ack_dt:
        parts_qr = []
        if irn_s:
            is_exact_irn = bool(re.fullmatch(r"[0-9a-f]{64}", irn_s.lower()))
            parts_qr.append(f"IRN {irn_s[:12]}..." if is_exact_irn else f"IRN (OCR {len(irn_s)}/64) {irn_s[:12]}...")
        elif props.get("detected") == "true":
            parts_qr.append("NIC QR Detected")
        if ack_s:
            parts_qr.append(f"Ack# {ack_s}")
        if ack_dt:
            parts_qr.append(ack_dt if ack_s or irn_s else f"Ack Date {ack_dt}")
        return " · ".join(parts_qr) if parts_qr else "NIC QR Detected"
    return "No e-Invoice IRN/QR on invoice"
