#!/usr/bin/env python3
"""Orientation-aware bounding-box locator & real provenance tracker for invoice agents."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2

_RAPID_OCR_SINGLETON: Any = None
_RAPID_OCR_TRIED = False

AGENT_DISPLAY_NAMES = {
    "supplier_identity": "Supplier Info",
    "buyer_direction": "Buyer & Direction",
    "invoice_header": "Invoice Header",
    "line_items": "Line Items & Table",
    "hsn_classification": "HSN & GST %",
    "tax_summary_slab": "Tax Summary & Slabs",
    "discount_charges": "Discounts & Round Off",
    "totals_words": "Totals & Words",
    "qr_authority": "NIC e-Invoice QR",
}

AGENT_ORDER = [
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
                    return (
                        round(max(0.0, min(xs)), 4),
                        round(max(0.0, min(ys)), 4),
                        round(min(1.0, max(xs)), 4),
                        round(min(1.0, max(ys)), 4),
                    )
    except Exception:
        pass
    return None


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


def _compile_amount_patterns(amounts: List[float]) -> List[re.Pattern[str]]:
    pats: List[re.Pattern[str]] = []
    seen = set()
    for val in amounts:
        if val is None or float(val) <= 0.0:
            continue
        s = f"{float(val):.2f}"
        if s in seen:
            continue
        seen.add(s)
        whole, frac = s.split(".")
        # Match 13047.32 or 13,047.32 without matching substring of a larger number
        whole_re = ",?".join(list(whole)) if len(whole) > 3 else re.escape(whole)
        pats.append(re.compile(rf"(?<!\d){whole_re}\.{frac}(?!\d)"))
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
) -> Optional[Tuple[float, float, float, float]]:
    """Expand a matched party/header anchor set cleanly down its own column without leaking into neighbors."""
    base = _union_reading_boxes(anchors, pad_u=0.010, pad_v=0.008)
    if base is None:
        return None
    au1, av1, au2, av2 = base
    ex_set = {id(b) for b in exclude_boxes}
    # Find nearest excluded box to left/right (same horizontal band) AND top/bottom (same vertical column)
    u_left_limit = 0.0
    u_right_limit = 1.0
    v_top_limit = max(v_floor, av1 - 0.025)
    v_bot_limit = min(v_ceil, av2 + 0.12)
    for eb in exclude_boxes:
        if eb["vc"] > v_ceil + 0.02 or eb["vc"] < v_floor - 0.02:
            continue
        h_overlap = min(eb["u2"], au2) - max(eb["u1"], au1)
        if h_overlap > 0.04:
            if eb["v1"] >= av2 - 0.008:
                v_bot_limit = min(v_bot_limit, eb["v1"] - 0.005)
            elif eb["v2"] <= av1 + 0.008:
                v_top_limit = max(v_top_limit, eb["v2"] + 0.005)
            continue
        if eb["u1"] >= au2 - 0.01:
            u_right_limit = min(u_right_limit, eb["u1"] - 0.006)
        elif eb["u2"] <= au1 + 0.01:
            u_left_limit = max(u_left_limit, eb["u2"] + 0.006)

    col_u1 = max(u_left_limit, au1 - 0.03)
    col_u2 = min(u_right_limit, au2 + 0.04)
    if col_u2 <= col_u1:
        col_u1, col_u2 = au1, au2
    if v_bot_limit <= v_top_limit:
        v_top_limit, v_bot_limit = av1, av2

    # Pull aligned lines (address / phone / state / GSTIN) belonging strictly to this party/header block
    col_boxes = list(anchors)
    for rb in r_boxes:
        if id(rb) in ex_set:
            continue
        if not (v_top_limit <= rb["vc"] <= v_bot_limit):
            continue
        if rb["u1"] >= col_u1 - 0.005 and rb["u2"] <= col_u2 + 0.015:
            if not _box_is_rejected(rb, ("taxinvoice", "originalforrecipient", "ewaybill")):
                col_boxes.append(rb)
    return _union_reading_boxes(col_boxes, pad_u=0.010, pad_v=0.008)


_COMMON_PLACE_WORDS = {
    "tumkur", "tumakuru", "bengaluru", "bangalore", "karnataka", "india", "apmc", "apmcyard",
    "road", "mainroad", "cross", "nagar", "colony", "market", "bazaar", "street", "floor",
}


def _locate_table_band_and_box(
    r_boxes: List[Dict[str, Any]],
    canonical: Dict[str, Any],
) -> Tuple[Optional[Tuple[float, float, float, float]], float, float]:
    rows = canonical.get("rows") or []
    hsn_pats = [re.compile(rf"(?<!\d){re.escape(str(r.get('hsnSac') or '').strip())}(?!\d)") for r in rows[:12] if len(str(r.get("hsnSac") or "").strip()) >= 4]
    amt_vals: List[float] = []
    desc_tokens: List[str] = []
    for rw in rows[:12]:
        for fld in ("taxable", "lineTotal"):
            v = float(rw.get(fld) or 0.0)
            if v > 0.0:
                amt_vals.append(v)
        for tok in re.findall(r"[a-z]{5,}", str(rw.get("description") or "").lower()):
            if tok not in _ITEM_STOP_WORDS and tok not in desc_tokens:
                desc_tokens.append(tok)

    # 1) Table header row inside upper-middle document band
    hdr_phrases = [
        "slno", "srno", "itemdescription", "descriptionofgoods", "productname", "particulars",
        "hsncode", "hsnsac", "grossamt", "rateinr", "mrpinr", "casepcs", "discamt", "taxableamt",
    ]
    hdr_matches = _match_boxes(
        r_boxes,
        v_range=(0.12, 0.56),
        phrase_norms=hdr_phrases,
        reject_norms=_TABLE_FOOTER_REJECT,
    )
    v_tbl_top_anchor = min((b["v1"] for b in hdr_matches), default=0.0)

    # Detect Sub Total divider early so summary blocks below Sub Total (e.g. Material Value) cannot stretch table downward
    sub_early = _match_boxes(
        r_boxes,
        v_range=(max(0.24, v_tbl_top_anchor + 0.04), 0.85),
        phrase_norms=["subtotal"],
        reject_norms=_TABLE_FOOTER_REJECT,
    )
    v_body_max = min(0.86, min(b["v2"] for b in sub_early) + 0.010) if sub_early else 0.86

    # 2) Item body & Sub Total row matches (strictly bounded below disclaimer/summary keywords)
    body_search_min = max(0.14, v_tbl_top_anchor - 0.01) if hdr_matches else 0.18
    body_matches = _match_boxes(
        r_boxes,
        v_range=(body_search_min, v_body_max),
        word_tokens=desc_tokens[:16],
        regex_patterns=hsn_pats + _compile_amount_patterns(amt_vals),
        reject_norms=_TABLE_FOOTER_REJECT + ("gstin",),
    )

    combined = _cluster_filter(hdr_matches + body_matches + sub_early, max_v_gap=0.14, max_u_gap=0.55)

    if combined:
        v_top = min(b["v1"] for b in combined)
        v_bot = min(v_body_max, max(b["v2"] for b in combined))
        # Pull other item-table cells strictly within [v_top .. v_bot] so full row width (Qty/Rate/Net Amt) is included
        for rb in r_boxes:
            if v_top - 0.005 <= rb["vc"] <= v_bot + 0.005 and not _box_is_rejected(rb, _TABLE_FOOTER_REJECT + ("gstin",)):
                if rb["uc"] >= min(b["u1"] for b in combined) - 0.25 and rb["uc"] <= max(b["u2"] for b in combined) + 0.25:
                    combined.append(rb)
        tbl_uv = _union_reading_boxes(combined, pad_u=0.012, pad_v=0.010)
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
) -> List[Dict[str, Any]]:
    """Build tight, orientation-aware [x1,y1,x2,y2] regions & truthful provenance for each invoice agent."""
    audit = audit or {}
    trace = pipeline_trace if isinstance(pipeline_trace, dict) else {}
    agent_notes = agent_notes or (trace.get("agentNotes") if isinstance(trace.get("agentNotes"), dict) else {}) or {}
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

    first_img = next((Path(p) for p in image_paths if p and Path(p).is_file()), None)
    boxes: List[Dict[str, Any]] = []
    qr_box_img: Optional[Tuple[float, float, float, float]] = None
    if first_img is not None:
        _, _, boxes = _detect_word_boxes(first_img, cache_dir=cache_dir)
        if qr_info.get("einvoice"):
            qr_box_img = _detect_qr_box(first_img)

    orient = _detect_reading_orientation(boxes, canonical)
    orient_deg = _orient_deg(orient)
    r_boxes = _to_reading_boxes(boxes, orient)

    # 1. Item table first so header & summary regions never cross into/out of the table band
    table_uv, v_table_top, v_table_bottom = _locate_table_band_and_box(r_boxes, canonical)
    hdr_v_ceil = min(0.46, max(0.24, v_table_top + 0.015))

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
    seller_name_norm = _norm_alnum(str(seller.get("name") or ""))
    seller_ph = ["sellerdetails", seller_name_norm] + _distinct_addr_segs(str(seller.get("address") or ""), str(buyer.get("address") or ""))
    sup_anchors = _cluster_filter(
        _match_boxes(
            r_boxes,
            v_range=(0.0, hdr_v_ceil),
            exact_norms=[x for x in seller_ex if len(x) >= 10],
            phrase_norms=seller_ph,
            reject_norms=("billto", "billedto", "placeofsupply", "shipto", "for" + seller_name_norm[:6]),
        ),
        max_v_gap=0.12,
        max_u_gap=0.35,
    )

    buyer_ex = [_norm_alnum(str(buyer.get("gstin") or "")), _norm_alnum(str(buyer.get("pan") or ""))]
    buyer_name_norm = _norm_alnum(str(buyer.get("name") or ""))
    buyer_ph = ["billto", "billedto", "placeofsupply", "buyerbillto", buyer_name_norm] + _distinct_addr_segs(str(buyer.get("address") or ""), str(seller.get("address") or ""))
    buy_anchors = _cluster_filter(
        _match_boxes(
            r_boxes,
            v_range=(0.02, hdr_v_ceil + 0.04),
            exact_norms=[x for x in buyer_ex if len(x) >= 10],
            phrase_norms=buyer_ph,
            reject_norms=("sellerdetails", "fromaddress", "taxinvoice"),
        ),
        max_v_gap=0.12,
        max_u_gap=0.30,
    )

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
            phrase_norms=["invoiceno", "billno", "invoicedate", "billdate", "dated"],
            regex_patterns=hdr_date_pats,
            reject_norms=("sellerdetails", "billto", "billedto", "gstin", "ewaybill"),
        ),
        max_v_gap=0.10,
        max_u_gap=0.35,
    )

    # Expand header blocks cleanly along their own columns (without crossing into neighboring party/header columns)
    sup_uv = _expand_party_column(sup_anchors, r_boxes, v_floor=0.0, v_ceil=v_table_top, exclude_boxes=buy_anchors + hdr_anchors)
    buy_uv = _expand_party_column(buy_anchors, r_boxes, v_floor=0.02, v_ceil=v_table_top + 0.02, exclude_boxes=sup_anchors + hdr_anchors)
    hdr_uv = _expand_party_column(hdr_anchors, r_boxes, v_floor=0.0, v_ceil=v_table_top, exclude_boxes=sup_anchors + buy_anchors)

    # 3. HSN & GST %: strictly HSN codes & percentage column headers, NEVER matching "GSTIN"
    hsn_pats = [re.compile(rf"(?<!\d){re.escape(str(r.get('hsnSac') or '').strip())}(?!\d)") for r in rows[:12] if len(str(r.get("hsnSac") or "").strip()) >= 4]
    hsn_matches = _cluster_filter(
        _match_boxes(
            r_boxes,
            v_range=(max(0.12, v_table_top - 0.015), min(0.92, max(v_table_bottom + 0.25, 0.85))),
            phrase_norms=["hsncode", "hsnsac", "cgst%", "sgst%", "igst%", "tax%"],
            word_tokens=["hsn"],
            regex_patterns=hsn_pats + [re.compile(r"\b(?:gst|cgst|sgst|igst)\s*(?:\(\s*%\s*\)|%)", re.IGNORECASE)],
            reject_norms=("gstin", "gstn", "tin", "goodscannotbesold"),
        ),
        max_v_gap=0.22,
        max_u_gap=0.45,
    )
    hsn_uv = _union_reading_boxes(hsn_matches, pad_u=0.012, pad_v=0.010)

    # 4. Lower summary band: strictly at/below bottom of item table so boxes never climb into Gross Amt
    v_sum_floor = max(0.36, v_table_bottom - 0.012) if table_uv is not None else 0.45
    tax_amts = [
        float(canonical.get("taxableTotal") or 0.0),
        float(canonical.get("cgstTotal") or 0.0),
        float(canonical.get("sgstTotal") or 0.0),
        float(canonical.get("igstTotal") or 0.0),
    ]
    tax_matches = _cluster_filter(
        _match_boxes(
            r_boxes,
            v_range=(v_sum_floor, 0.96),
            phrase_norms=["taxsummary", "taxableamt", "taxablevalue", "taxamount", "gstinr"],
            word_tokens=["cgst", "sgst", "igst", "cess"],
            regex_patterns=_compile_amount_patterns(tax_amts) + [re.compile(r"\bgst\s*\(\s*%\s*\)", re.IGNORECASE)],
            reject_norms=("gstin", "goodscannotbesold", "jurisdiction"),
        ),
        max_v_gap=0.16,
        max_u_gap=0.35,
    )
    tax_uv = _union_reading_boxes(tax_matches, pad_u=0.012, pad_v=0.010)

    disc_amts = [
        float(canonical.get("invoiceDiscount") or 0.0),
        float(canonical.get("creditNoteTotal") or 0.0),
        abs(float(canonical.get("roundOff") or 0.0)),
    ]
    disc_matches = _cluster_filter(
        _match_boxes(
            r_boxes,
            v_range=(v_sum_floor, 0.96),
            phrase_norms=[
                "totalscheme", "schemeamt", "specialdisc", "dbdisc", "otherdisc",
                "addlsalesdisc", "salesspecldisc", "discountallowed", "lessdiscount",
                "roundoff", "crnote", "creditnote", "drnote",
            ],
            regex_patterns=_compile_amount_patterns([v for v in disc_amts if v >= 0.05]),
            reject_norms=("goodscannotbesold", "jurisdiction"),
        ),
        max_v_gap=0.15,
        max_u_gap=0.35,
    )
    disc_uv = _union_reading_boxes(disc_matches, pad_u=0.012, pad_v=0.010)

    tot_floor = max(v_sum_floor, 0.45)
    tot_amts = [float(canonical.get("invoiceTotal") or 0.0)]
    tot_matches = _cluster_filter(
        _match_boxes(
            r_boxes,
            v_range=(tot_floor, 0.99),
            phrase_norms=["netpayable", "grandtotal", "invoiceamt", "amountinwords", "amountchargeable", "rupeesonly", "inwords"],
            word_tokens=["rupees"],
            regex_patterns=_compile_amount_patterns(tot_amts),
            reject_norms=("goodscannotbesold", "jurisdiction", "termsconditions", "authorised"),
        ),
        max_v_gap=0.16,
        max_u_gap=0.40,
        prefer_v_high=True,
    )
    tot_uv = _union_reading_boxes(tot_matches, pad_u=0.012, pad_v=0.010)

    uv_by_agent: Dict[str, Optional[Tuple[float, float, float, float]]] = {
        "supplier_identity": sup_uv,
        "buyer_direction": buy_uv,
        "invoice_header": hdr_uv,
        "line_items": table_uv,
        "hsn_classification": hsn_uv,
        "tax_summary_slab": tax_uv,
        "discount_charges": disc_uv,
        "totals_words": tot_uv,
    }

    dispatched = list(trace.get("dispatchedCategories") or [])
    two_stage = (trace.get("twoStageVerification") or audit.get("two_stage_verification") or {})
    if not isinstance(two_stage, dict):
        two_stage = {}
    th_assisted = bool(trace.get("tableHelperAssisted")) or ("GLM-TableHelper" in str(engine_used or ""))
    th_model = str(trace.get("tableHelperModel") or ("GLM-OCR-Q8_0" if th_assisted else ""))
    qwen_esc = bool(trace.get("qwenEscalated")) or ("Qwen3-VL" in str(engine_used or ""))

    regions: List[Dict[str, Any]] = []
    for ag in AGENT_ORDER:
        if ag == "qr_authority":
            coords = qr_box_img
        else:
            uv = uv_by_agent.get(ag)
            coords = _reading_box_to_image(uv[0], uv[1], uv[2], uv[3], orient) if uv is not None else None

        has_region = coords is not None and (coords[2] - coords[0]) > 0.005 and (coords[3] - coords[1]) > 0.005
        x1, y1, x2, y2 = coords if has_region and coords is not None else (0.0, 0.0, 0.0, 0.0)

        note = agent_notes.get(ag) if isinstance(agent_notes.get(ag), dict) else {}
        formula = str(note.get("formulaText") or "")
        props = {str(k): str(v) for k, v in (note.get("properties") or {}).items()}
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
            "pageIndex": 0,
            "x1": float(x1),
            "y1": float(y1),
            "x2": float(x2),
            "y2": float(y2),
            "hasRegion": bool(has_region),
            "isUserDrawn": False,
            "detectedOrientationDeg": orient_deg,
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
        return f"Disc: {float(canonical.get('invoiceDiscount') or 0):.2f} · RO: {float(canonical.get('roundOff') or 0):+.2f}"
    if ag == "tax_summary_slab":
        return f"Taxable {float(canonical.get('taxableTotal') or 0):.2f} + Tax {float(canonical.get('cgstTotal') or 0)+float(canonical.get('sgstTotal') or 0)+float(canonical.get('igstTotal') or 0):.2f}"
    if ag == "totals_words":
        return f"Total {float(canonical.get('invoiceTotal') or 0):.2f} (Words {float(audit.get('amount_in_words') or 0):.2f})"
    return "NIC QR Detected" if props.get("detected") == "true" else "No e-Invoice QR on invoice"
