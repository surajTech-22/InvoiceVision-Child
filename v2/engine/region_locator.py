#!/usr/bin/env python3
"""Fast CPU/OpenCV bounding-box locator mapping each category agent to its photo area."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np

_RAPID_OCR_SINGLETON: Any = None
_RAPID_OCR_TRIED = False

AGENT_DISPLAY_NAMES = {
    "supplier_identity": "Supplier Info",
    "buyer_direction": "Buyer & Direction",
    "invoice_header": "Invoice Header",
    "line_items": "Line Items & Table",
    "hsn_classification": "HSN & GST %",
    "discount_charges": "Discounts & Round Off",
    "tax_summary_slab": "Tax Summary & Slabs",
    "totals_words": "Totals & Words",
    "qr_authority": "NIC e-Invoice QR",
}

DEFAULT_AGENT_BANDS: Dict[str, Tuple[float, float, float, float]] = {
    "supplier_identity": (0.02, 0.02, 0.55, 0.22),
    "buyer_direction": (0.02, 0.14, 0.65, 0.30),
    "invoice_header": (0.50, 0.02, 0.98, 0.26),
    "line_items": (0.02, 0.26, 0.98, 0.72),
    "hsn_classification": (0.18, 0.26, 0.85, 0.72),
    "discount_charges": (0.02, 0.66, 0.98, 0.84),
    "tax_summary_slab": (0.02, 0.68, 0.98, 0.88),
    "totals_words": (0.02, 0.76, 0.98, 0.97),
    "qr_authority": (0.72, 0.02, 0.98, 0.22),
}


def _get_rapid_ocr() -> Any:
    global _RAPID_OCR_SINGLETON, _RAPID_OCR_TRIED
    if not _RAPID_OCR_TRIED:
        _RAPID_OCR_TRIED = True
        try:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore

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


def _detect_word_boxes(img_path: Path, cache_dir: Optional[Path] = None) -> Tuple[int, int, List[Dict[str, Any]]]:
    """Run RapidOCR box detection on CPU with on-disk SHA-256 JSON cache."""
    img = cv2.imread(str(img_path))
    if img is None or img.size == 0:
        return 0, 0, []
    h, w = img.shape[:2]

    cache_file: Optional[Path] = None
    if cache_dir is not None:
        try:
            box_cache = Path(cache_dir) / "region_boxes"
            box_cache.mkdir(parents=True, exist_ok=True)
            cache_file = box_cache / f"{_sha256_file(img_path)}.json"
            if cache_file.is_file():
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                return int(cached.get("w") or w), int(cached.get("h") or h), list(cached.get("boxes") or [])
        except Exception:
            cache_file = None

    ocr = _get_rapid_ocr()
    boxes_out: List[Dict[str, Any]] = []
    if ocr is not None and h > 0 and w > 0:
        try:
            # Downscale oversized (>1800px) image temporarily only for fast layout box detection
            scale = 1.0
            det_img = img
            max_dim = max(h, w)
            if max_dim > 1600:
                scale = 1600.0 / float(max_dim)
                det_img = cv2.resize(img, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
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
            boxes_out = []

    if cache_file is not None and boxes_out:
        try:
            cache_file.write_text(json.dumps({"w": w, "h": h, "boxes": boxes_out}), encoding="utf-8")
        except Exception:
            pass
    return w, h, boxes_out


def _detect_table_band(img_path: Path) -> Optional[Tuple[float, float]]:
    """Estimate vertical table band [y1, y2] via horizontal ruled lines."""
    img = cv2.imread(str(img_path), cv2.IMREAD_GRAYSCALE)
    if img is None or img.size == 0:
        return None
    h, w = img.shape[:2]
    if h < 100 or w < 100:
        return None
    try:
        inv = cv2.adaptiveThreshold(img, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 25, 10)
        hk = cv2.getStructuringElement(cv2.MORPH_RECT, (max(40, int(w * 0.25)), 1))
        hlines = cv2.morphologyEx(inv, cv2.MORPH_OPEN, hk)
        row_sums = (hlines > 0).sum(axis=1)
        ys = np.where(row_sums >= w * 0.25)[0]
        if len(ys) >= 2:
            y1 = max(0.08, float(ys[0]) / float(h) - 0.015)
            y2 = min(0.92, float(ys[-1]) / float(h) + 0.015)
            if y2 - y1 >= 0.15:
                return (round(y1, 4), round(y2, 4))
    except Exception:
        pass
    return None


def _detect_qr_box(img_path: Path) -> Optional[Tuple[float, float, float, float]]:
    img = cv2.imread(str(img_path))
    if img is None or img.size == 0:
        return None
    h, w = img.shape[:2]
    try:
        det = cv2.QRCodeDetector()
        ok, decoded, pts, _ = det.detectAndDecodeMulti(img)
        if ok and pts is not None:
            for d_str, poly in zip(decoded, pts):
                if "eyJ" in str(d_str or "") or "SellerGstin" in str(d_str or ""):
                    xs = [float(p[0]) / max(1, w) for p in poly]
                    ys = [float(p[1]) / max(1, h) for p in poly]
                    return (round(max(0.0, min(xs)), 4), round(max(0.0, min(ys)), 4), round(min(1.0, max(xs)), 4), round(min(1.0, max(ys)), 4))
    except Exception:
        pass
    return None


def _union_matching_boxes(
    boxes: List[Dict[str, Any]],
    keywords: List[str],
    y_range: Tuple[float, float] = (0.0, 1.0),
    pad_x: float = 0.015,
    pad_y: float = 0.012,
) -> Optional[Tuple[float, float, float, float]]:
    clean_kw = [re.sub(r"[^a-z0-9]", "", k.lower()) for k in keywords if k and len(re.sub(r"[^a-z0-9]", "", k.lower())) >= 3]
    if not clean_kw or not boxes:
        return None
    matched = []
    for b in boxes:
        ym = 0.5 * (b["y1"] + b["y2"])
        if not (y_range[0] <= ym <= y_range[1]):
            continue
        tn = re.sub(r"[^a-z0-9]", "", str(b.get("text") or "").lower())
        if len(tn) < 2:
            continue
        if any(kw in tn or (len(tn) >= 4 and tn in kw) for kw in clean_kw):
            matched.append(b)
    if not matched:
        return None
    x1 = max(0.0, min(b["x1"] for b in matched) - pad_x)
    y1 = max(0.0, min(b["y1"] for b in matched) - pad_y)
    x2 = min(1.0, max(b["x2"] for b in matched) + pad_x)
    y2 = min(1.0, max(b["y2"] for b in matched) + pad_y)
    if x2 - x1 < 0.04:
        x2 = min(1.0, x1 + 0.12)
    if y2 - y1 < 0.03:
        y2 = min(1.0, y1 + 0.06)
    return (round(x1, 4), round(y1, 4), round(x2, 4), round(y2, 4))


def locate_agent_regions(
    image_paths: List[str],
    canonical: Dict[str, Any],
    audit: Optional[Dict[str, Any]] = None,
    agent_notes: Optional[Dict[str, Any]] = None,
    qr_info: Optional[Dict[str, Any]] = None,
    cache_dir: Optional[Path] = None,
    audit_child_agents: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Build normalized [x1,y1,x2,y2] bounding boxes & calculation properties for every invoice agent."""
    audit = audit or {}
    agent_notes = agent_notes or {}
    seller = canonical.get("seller") if isinstance(canonical.get("seller"), dict) else {}
    buyer = canonical.get("buyer") if isinstance(canonical.get("buyer"), dict) else {}
    rows = canonical.get("rows") or []

    first_img = next((Path(p) for p in image_paths if p and Path(p).is_file()), None)
    boxes: List[Dict[str, Any]] = []
    tbl_band: Optional[Tuple[float, float]] = None
    qr_box: Optional[Tuple[float, float, float, float]] = None
    if first_img is not None:
        _, _, boxes = _detect_word_boxes(first_img, cache_dir=cache_dir)
        tbl_band = _detect_table_band(first_img)
        if (qr_info or {}).get("einvoice"):
            qr_box = _detect_qr_box(first_img)

    audit_status_by_cat: Dict[str, Tuple[bool, List[str]]] = {}
    for ch in (audit_child_agents or []):
        cat = str(ch.get("category") or "")
        if cat:
            audit_status_by_cat[cat] = (bool(ch.get("passed", True)), list(ch.get("blocking") or []) + list(ch.get("warnings") or []))

    # Keywords per agent from extracted values
    sup_kw = [str(seller.get("name") or ""), str(seller.get("gstin") or ""), str(seller.get("pan") or ""), str(seller.get("pincode") or "")]
    if seller.get("address"):
        sup_kw.extend([seg.strip() for seg in str(seller["address"]).split(",")[:2] if len(seg.strip()) >= 4])

    buy_kw = [str(buyer.get("name") or ""), str(buyer.get("gstin") or ""), "billto", "billedto", "shipto", "party"]
    hdr_kw = [str(canonical.get("invoiceNumber") or ""), str(canonical.get("invoiceDate") or ""), "invoiceno", "billno", "dated"]

    item_kw: List[str] = ["hsnsac", "particulars", "description", "product"]
    for rw in rows[:10]:
        dn = str(rw.get("description") or "").strip()
        if len(dn) >= 4:
            item_kw.append(dn[:18])
        if rw.get("hsnSac"):
            item_kw.append(str(rw["hsnSac"]))
        if float(rw.get("lineTotal") or 0.0) > 0:
            item_kw.append(f"{float(rw['lineTotal']):.2f}")

    hsn_kw = [str(rw.get("hsnSac") or "") for rw in rows[:10] if rw.get("hsnSac")] + ["hsn", "gst", "cgst", "sgst", "tax%"]
    disc_kw = ["discount", "scheme", "schamt", "roundoff", "creditnote", "dbdisc"]
    tax_kw = [
        f"{float(canonical.get('taxableTotal') or 0):.2f}" if float(canonical.get("taxableTotal") or 0) > 0 else "",
        f"{float(canonical.get('cgstTotal') or 0):.2f}" if float(canonical.get("cgstTotal") or 0) > 0 else "",
        f"{float(canonical.get('sgstTotal') or 0):.2f}" if float(canonical.get("sgstTotal") or 0) > 0 else "",
        "taxsummary", "cgst", "sgst", "igst", "taxable",
    ]
    tot_kw = [
        f"{float(canonical.get('invoiceTotal') or 0):.2f}" if float(canonical.get("invoiceTotal") or 0) > 0 else "",
        "netpayable", "grandtotal", "netamount", "rupees", "amountinwords",
    ]

    agent_order = [
        "supplier_identity",
        "buyer_direction",
        "invoice_header",
        "line_items",
        "hsn_classification",
        "tax_summary_slab",
        "discount_charges",
        "totals_words",
        "qr_authority",
    ]

    kw_map = {
        "supplier_identity": (sup_kw, (0.0, 0.42)),
        "buyer_direction": (buy_kw, (0.04, 0.45)),
        "invoice_header": (hdr_kw, (0.0, 0.38)),
        "line_items": (item_kw, (0.15, 0.88)),
        "hsn_classification": (hsn_kw, (0.15, 0.90)),
        "discount_charges": (disc_kw, (0.50, 0.98)),
        "tax_summary_slab": (tax_kw, (0.45, 0.98)),
        "totals_words": (tot_kw, (0.62, 1.0)),
    }

    regions: List[Dict[str, Any]] = []
    for ag in agent_order:
        coords: Optional[Tuple[float, float, float, float]] = None
        if ag == "qr_authority":
            coords = qr_box
        else:
            kws, yr = kw_map.get(ag, ([], (0.0, 1.0)))
            coords = _union_matching_boxes(boxes, kws, y_range=yr)
            if ag == "line_items" and tbl_band is not None:
                if coords is None:
                    coords = (0.02, tbl_band[0], 0.98, tbl_band[1])
                else:
                    coords = (min(0.04, coords[0]), min(coords[1], tbl_band[0]), max(0.96, coords[2]), max(coords[3], tbl_band[1]))
        if coords is None:
            coords = DEFAULT_AGENT_BANDS.get(ag, (0.02, 0.02, 0.98, 0.30))

        note = agent_notes.get(ag) if isinstance(agent_notes.get(ag), dict) else {}
        formula = str(note.get("formulaText") or "")
        props = {str(k): str(v) for k, v in (note.get("properties") or {}).items()}
        passed, issues = audit_status_by_cat.get(ag, (True, []))

        # Map overall audit flags for specific agents if audit_child_agents wasn't passed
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

        summary = _summarize_agent(ag, canonical, audit, props)
        regions.append({
            "agentName": ag,
            "displayName": AGENT_DISPLAY_NAMES.get(ag, ag),
            "pageIndex": 0,
            "x1": float(coords[0]),
            "y1": float(coords[1]),
            "x2": float(coords[2]),
            "y2": float(coords[3]),
            "passed": bool(passed),
            "summary": summary,
            "issueText": "; ".join(dict.fromkeys(str(x) for x in issues if x)),
            "formulaText": formula,
            "sourceEngine": "GLM-OCR" if ag == "line_items" else "LightOnOCR",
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
        return f"Disc: {float(canonical.get('invoiceDiscount') or 0):.2f} · RO: {float(canonical.get('roundOff') or 0):+.2f}"
    if ag == "tax_summary_slab":
        return f"Taxable {float(canonical.get('taxableTotal') or 0):.2f} + Tax {float(canonical.get('cgstTotal') or 0)+float(canonical.get('sgstTotal') or 0)+float(canonical.get('igstTotal') or 0):.2f}"
    if ag == "totals_words":
        return f"Total {float(canonical.get('invoiceTotal') or 0):.2f} (Words {float(audit.get('amount_in_words') or 0):.2f})"
    return ag
