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
        abs(float(canonical.get("roundOff") or 0.0)),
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
            "roundoff", "crnote", "creditnote", "creditadj", "drnote", "dbnote",
            "cdamt", "sramt",
        ],
        regex_patterns=disc_non_zero_pats,
        reject_norms=sum_reject_base + disc_extra_reject + (
            "netpayable", "netamountpayable", "netamtpayable", "grandtotal", "netinvoiceamount",
            "netamount", "netamt", "tcsbase", "nonproductdisc", "tcsus",
            "amountinwords", "amountchargeable", "rupeesonly", "taxableamt", "taxablevalue",
            "taxamount", "totaltaxamt", "gstinr", "materialvalue", "cgst", "sgst", "igst",
            "thousand", "hundred", "rupees",
        ),
    )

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
                sum(1 for b in g if any(k in b["norm"] for k in ("scheme", "discount", "roundoff", "crnote", "credit", "dbnote", "cdamt"))) > 0,
                sum(1 for b in g if any(p.search(b["text"]) for p in disc_non_zero_pats)),
                sum(1 for b in g if any(k in b["norm"] for k in ("scheme", "discount", "roundoff"))),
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
        "totals_words": tot_uv,
    }
    sum_anchors_map = {
        "tax_summary_slab": tax_anchors,
        "discount_charges": disc_full or disc_anchors,
        "totals_words": tot_anchors,
    }
    _trim_overlapping_regions(
        sum_boxes_map,
        sum_anchors_map,
        [("tax_summary_slab", "discount_charges"), ("tax_summary_slab", "totals_words"), ("discount_charges", "totals_words")],
        gap=0.004,
    )
    tax_uv = sum_boxes_map["tax_summary_slab"]
    disc_uv = sum_boxes_map["discount_charges"]
    tot_uv = sum_boxes_map["totals_words"]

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
