from __future__ import annotations

import base64
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image, ImageOps


def ensure_logo_schema(conn: sqlite3.Connection) -> None:
    """Create supplier_logos table inside supplier_memory.db if absent."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS supplier_logos (
            supplier_gstin TEXT PRIMARY KEY,
            canonical_name TEXT NOT NULL DEFAULT '',
            logo_dhash TEXT NOT NULL DEFAULT '',
            hsv_hist_json TEXT NOT NULL DEFAULT '',
            orb_desc_b64 TEXT NOT NULL DEFAULT '',
            orb_cols INTEGER NOT NULL DEFAULT 32,
            bbox_norm_json TEXT NOT NULL DEFAULT '[]',
            logo_png_blob BLOB,
            hit_count INTEGER NOT NULL DEFAULT 1,
            updated_utc TEXT NOT NULL DEFAULT ''
        );
        """
    )


def _open_bgr_upright(image_path: str | Path) -> Optional[np.ndarray]:
    try:
        p = Path(image_path)
        if not p.is_file():
            return None
        with Image.open(p) as im:
            im_up = ImageOps.exif_transpose(im).convert("RGB")
            arr = np.asarray(im_up)
            return cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
    except Exception:
        return None


def _compute_dhash_hex(crop_bgr: np.ndarray) -> str:
    gray = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2GRAY) if crop_bgr.ndim == 3 else crop_bgr
    small = cv2.resize(gray, (9, 8), interpolation=cv2.INTER_AREA)
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (1 if int(small[row, col]) > int(small[row, col + 1]) else 0)
    return f"{bits:016x}"


def _dhash_hamming(h1: str, h2: str) -> int:
    if not h1 or not h2 or len(h1) != len(h2):
        return 64
    try:
        return bin(int(h1, 16) ^ int(h2, 16)).count("1")
    except Exception:
        return 64


def _compute_hsv_hist(crop_bgr: np.ndarray) -> List[float]:
    hsv = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2HSV)
    # Focus on saturated/non-white ink pixels when present so paper shade doesn't dominate
    mask = cv2.inRange(hsv, np.array([0, 35, 30], dtype=np.uint8), np.array([180, 255, 245], dtype=np.uint8))
    if int(cv2.countNonZero(mask)) < max(30, int(crop_bgr.shape[0] * crop_bgr.shape[1] * 0.015)):
        mask = None
    hist = cv2.calcHist([hsv], [0, 1], mask, [12, 4], [0, 180, 0, 256])
    cv2.normalize(hist, hist, alpha=1.0, norm_type=cv2.NORM_L1)
    return [round(float(x), 6) for x in hist.flatten()]


def _compute_orb_descriptors(crop_bgr: np.ndarray) -> Tuple[Optional[np.ndarray], str]:
    gray = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2GRAY) if crop_bgr.ndim == 3 else crop_bgr
    h, w = gray.shape[:2]
    if max(h, w) > 520:
        scale = 520.0 / float(max(h, w))
        gray = cv2.resize(gray, (max(32, int(w * scale)), max(32, int(h * scale))), interpolation=cv2.INTER_AREA)
    orb = cv2.ORB_create(nfeatures=256, fastThreshold=12)
    _kps, desc = orb.detectAndCompute(gray, None)
    if desc is None or len(desc) < 8:
        return None, ""
    return desc, base64.b64encode(desc.tobytes()).decode("ascii")


def _decode_orb_descriptors(b64_str: str, cols: int = 32) -> Optional[np.ndarray]:
    if not b64_str or cols <= 0:
        return None
    try:
        raw = base64.b64decode(b64_str)
        if not raw or (len(raw) % cols) != 0:
            return None
        return np.frombuffer(raw, dtype=np.uint8).reshape((-1, cols))
    except Exception:
        return None


def extract_top_logo_region(img_bgr: np.ndarray) -> Tuple[np.ndarray, List[float]]:
    """Locate the supplier's top letterhead logo/banner crop (preferring colored graphic logo blocks,
    falling back to the top-left letterhead badge)."""
    h, w = img_bgr.shape[:2]
    top_h = max(48, int(h * 0.22))
    top_band = img_bgr[0:top_h, 0:w]

    # Prefer a distinct high-saturation graphic logo block in the top 22% (e.g., yellow/blue METRO logo, brand marks)
    hsv = cv2.cvtColor(top_band, cv2.COLOR_BGR2HSV)
    sat_mask = cv2.inRange(hsv, np.array([0, 75, 45], dtype=np.uint8), np.array([180, 255, 255], dtype=np.uint8))
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (max(7, w // 90), max(5, top_h // 40)))
    closed = cv2.morphologyEx(sat_mask, cv2.MORPH_CLOSE, kernel)
    contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    best_box: Optional[Tuple[int, int, int, int]] = None
    best_area = 0.0
    min_area = float(w * top_h) * 0.004
    max_area = float(w * top_h) * 0.45
    for cnt in contours:
        x, y, bw, bh = cv2.boundingRect(cnt)
        area = float(bw * bh)
        if area < min_area or area > max_area:
            continue
        if bw < 36 or bh < 18:
            continue
        # Ignore right-edge tiny stamps/QR noise; supplier logos live in left 70% or top-center
        if x > int(w * 0.72):
            continue
        if area > best_area:
            best_area = area
            pad_x = max(8, int(bw * 0.08))
            pad_y = max(6, int(bh * 0.10))
            best_box = (
                max(0, x - pad_x),
                max(0, y - pad_y),
                min(w, x + bw + pad_x),
                min(top_h, y + bh + pad_y),
            )

    if best_box is not None:
        x1, y1, x2, y2 = best_box
        return img_bgr[y1:y2, x1:x2], [round(x1 / w, 4), round(y1 / h, 4), round(x2 / w, 4), round(y2 / h, 4)]

    # Monochrome/text letterhead fallback: top-left 48% x 18% supplier identity banner
    x1, y1 = 0, 0
    x2, y2 = max(64, int(w * 0.48)), max(48, int(h * 0.18))
    return img_bgr[y1:y2, x1:x2], [0.0, 0.0, round(x2 / w, 4), round(y2 / h, 4)]


def compute_logo_fingerprint(crop_bgr: np.ndarray) -> Dict[str, Any]:
    dhash = _compute_dhash_hex(crop_bgr)
    hsv_hist = _compute_hsv_hist(crop_bgr)
    desc, orb_b64 = _compute_orb_descriptors(crop_bgr)
    return {
        "dhash": dhash,
        "hsvHist": hsv_hist,
        "orbDescB64": orb_b64,
        "orbCount": int(len(desc)) if desc is not None else 0,
    }


def save_supplier_logo_memory(
    db_path: str,
    image_path: str | Path,
    supplier_gstin: str,
    canonical_name: str = "",
) -> Dict[str, Any]:
    """Extract and upsert the supplier's top letterhead logo fingerprint into supplier_memory.db."""
    gstin = "".join(ch for ch in str(supplier_gstin or "").upper() if ch.isalnum())
    if not db_path or len(gstin) != 15:
        return {"saved": False, "reason": "invalid_gstin_or_db"}
    img_bgr = _open_bgr_upright(image_path)
    if img_bgr is None or img_bgr.size == 0:
        return {"saved": False, "reason": "image_unreadable"}

    crop, bbox_norm = extract_top_logo_region(img_bgr)
    fp = compute_logo_fingerprint(crop)
    if fp["orbCount"] < 8 and not fp["dhash"]:
        return {"saved": False, "reason": "insufficient_logo_features"}

    # Store compact thumbnail PNG (max 320px wide) so future migrations/upgrades can re-index if needed
    ch, cw = crop.shape[:2]
    thumb = crop
    if cw > 320:
        sc = 320.0 / float(cw)
        thumb = cv2.resize(crop, (320, max(24, int(ch * sc))), interpolation=cv2.INTER_AREA)
    ok_enc, png_buf = cv2.imencode(".png", thumb)
    png_bytes = png_buf.tobytes() if ok_enc else b""

    now_utc = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(db_path, timeout=10.0)
    try:
        ensure_logo_schema(conn)
        conn.execute(
            """
            INSERT INTO supplier_logos(
                supplier_gstin, canonical_name, logo_dhash, hsv_hist_json,
                orb_desc_b64, orb_cols, bbox_norm_json, logo_png_blob, hit_count, updated_utc
            ) VALUES (?, ?, ?, ?, ?, 32, ?, ?, 1, ?)
            ON CONFLICT(supplier_gstin) DO UPDATE SET
                canonical_name = CASE WHEN excluded.canonical_name <> '' THEN excluded.canonical_name ELSE supplier_logos.canonical_name END,
                logo_dhash = excluded.logo_dhash,
                hsv_hist_json = excluded.hsv_hist_json,
                orb_desc_b64 = excluded.orb_desc_b64,
                bbox_norm_json = excluded.bbox_norm_json,
                logo_png_blob = CASE WHEN length(excluded.logo_png_blob) > 0 THEN excluded.logo_png_blob ELSE supplier_logos.logo_png_blob END,
                hit_count = supplier_logos.hit_count + 1,
                updated_utc = excluded.updated_utc;
            """,
            (
                gstin,
                str(canonical_name or "").strip(),
                fp["dhash"],
                json.dumps(fp["hsvHist"]),
                fp["orbDescB64"],
                json.dumps(bbox_norm),
                sqlite3.Binary(png_bytes) if png_bytes else None,
                now_utc,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "saved": True,
        "supplierGstin": gstin,
        "orbCount": fp["orbCount"],
        "bboxNorm": bbox_norm,
    }


def match_supplier_logo(db_path: str, image_path: str | Path) -> Dict[str, Any]:
    """Match the incoming invoice's top letterhead logo against saved supplier_logos (~20ms CPU)."""
    empty = {"matched": False, "supplierGstin": "", "canonicalName": "", "confidence": 0.0, "goodMatches": 0}
    if not db_path or not Path(db_path).is_file():
        return empty
    img_bgr = _open_bgr_upright(image_path)
    if img_bgr is None or img_bgr.size == 0:
        return empty

    h, w = img_bgr.shape[:2]
    top_band = img_bgr[0:max(48, int(h * 0.24)), 0:w]
    crop_q, bbox_q = extract_top_logo_region(img_bgr)
    q_dhash = _compute_dhash_hex(crop_q)
    q_hist = np.array(_compute_hsv_hist(crop_q), dtype=np.float32)
    q_desc_crop, _ = _compute_orb_descriptors(crop_q)
    q_desc_band, _ = _compute_orb_descriptors(top_band)

    try:
        conn = sqlite3.connect(db_path, timeout=5.0)
    except Exception:
        return empty

    rows: List[Tuple[Any, ...]] = []
    upgrades: List[Tuple[str, str, str, str]] = []
    try:
        ensure_logo_schema(conn)
        rows = conn.execute(
            """
            SELECT supplier_gstin, canonical_name, logo_dhash, hsv_hist_json,
                   orb_desc_b64, orb_cols, logo_png_blob
            FROM supplier_logos
            ORDER BY hit_count DESC
            LIMIT 200
            """
        ).fetchall()
    except Exception:
        conn.close()
        return empty

    bf = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=False)
    best: Optional[Dict[str, Any]] = None

    for row in rows:
        gstin, cname, dhash_s, hist_json, orb_b64, orb_cols, png_blob = row
        ref_desc = _decode_orb_descriptors(str(orb_b64 or ""), int(orb_cols or 32))
        ref_hist: Optional[np.ndarray] = None
        if hist_json:
            try:
                ref_hist = np.array(json.loads(hist_json), dtype=np.float32)
            except Exception:
                ref_hist = None

        # Lazily compute ORB + HSV descriptors for rows saved directly as PNG blobs from AAH C# on Confirm
        if (ref_desc is None or ref_hist is None) and png_blob:
            try:
                arr_b = np.frombuffer(png_blob, dtype=np.uint8)
                dec_img = cv2.imdecode(arr_b, cv2.IMREAD_COLOR)
                if dec_img is not None and dec_img.size > 0:
                    fp_up = compute_logo_fingerprint(dec_img)
                    ref_desc = _decode_orb_descriptors(fp_up["orbDescB64"], 32)
                    ref_hist = np.array(fp_up["hsvHist"], dtype=np.float32)
                    if not dhash_s:
                        dhash_s = fp_up["dhash"]
                    upgrades.append((dhash_s, json.dumps(fp_up["hsvHist"]), fp_up["orbDescB64"], str(gstin)))
            except Exception:
                pass

        good_matches = 0
        for qd in (q_desc_crop, q_desc_band):
            if ref_desc is None or qd is None or len(ref_desc) < 8 or len(qd) < 8:
                continue
            try:
                knn = bf.knnMatch(ref_desc, qd, k=2)
                gm = 0
                for pair in knn:
                    if len(pair) == 2 and pair[0].distance < 0.74 * pair[1].distance:
                        gm += 1
                if gm > good_matches:
                    good_matches = gm
            except Exception:
                continue

        dh_dist = _dhash_hamming(q_dhash, str(dhash_s or ""))
        dh_sim = max(0.0, 1.0 - (dh_dist / 64.0))
        hist_sim = 0.0
        if ref_hist is not None and len(ref_hist) == len(q_hist):
            try:
                hist_sim = max(0.0, float(cv2.compareHist(q_hist, ref_hist, cv2.HISTCMP_CORREL)))
            except Exception:
                hist_sim = 0.0

        orb_ratio = min(1.0, good_matches / max(18.0, float(len(ref_desc)) * 0.16)) if ref_desc is not None and len(ref_desc) > 0 else 0.0
        conf = round(0.60 * orb_ratio + 0.25 * dh_sim + 0.15 * hist_sim, 4)

        # Require color-histogram agreement when both query & reference logos carry color saturation,
        # so distinct-colored rectangular borders (hist_sim == 0.0) never false-match on ORB box corners!
        both_colored = bool(ref_hist is not None and float(np.sum(q_hist)) > 0.05 and float(np.sum(ref_hist)) > 0.05)
        color_ok = (not both_colored) or (hist_sim >= 0.22)
        is_strong = (
            (good_matches >= 14 and conf >= 0.58 and color_ok)
            or (good_matches >= 10 and dh_dist <= 12 and hist_sim >= 0.55)
            or (dh_dist <= 8 and hist_sim >= 0.72 and good_matches >= 6)
        )
        if is_strong and (best is None or conf > best["confidence"]):
            best = {
                "matched": True,
                "supplierGstin": str(gstin),
                "canonicalName": str(cname or ""),
                "confidence": conf,
                "goodMatches": int(good_matches),
                "dhashDist": int(dh_dist),
                "histSim": round(hist_sim, 3),
                "bboxNorm": bbox_q,
            }

    if upgrades:
        try:
            for dh_u, hist_u, orb_u, g_u in upgrades:
                conn.execute(
                    "UPDATE supplier_logos SET logo_dhash=?, hsv_hist_json=?, orb_desc_b64=? WHERE supplier_gstin=?",
                    (dh_u, hist_u, orb_u, g_u),
                )
            conn.commit()
        except Exception:
            pass
    conn.close()
    return best if best is not None else empty


def suppress_colored_letterhead_overprint(
    image_path: str | Path,
    out_path: str | Path,
    *,
    is_continuation_page: bool = False,
) -> Dict[str, Any]:
    """Detect and neutralize high-saturation pre-printed colored letterhead logos (e.g. yellow/blue METRO
    stationery logo on Page 2) when they overlap printed dark table text/gridlines, keeping dark printed
    invoice text crisp so OCR & Table Analyzer can read hidden HSN/Taxable headers and Row 1 cleanly."""
    res: Dict[str, Any] = {"applied": False, "outputPath": str(image_path), "coloredRatio": 0.0}
    img_bgr = _open_bgr_upright(image_path)
    if img_bgr is None or img_bgr.size == 0:
        return res

    h, w = img_bgr.shape[:2]
    band_h = max(64, int(h * 0.26))
    top_band = img_bgr[0:band_h, 0:w]
    hsv = cv2.cvtColor(top_band, cv2.COLOR_BGR2HSV)
    gray_top = cv2.cvtColor(top_band, cv2.COLOR_BGR2GRAY)

    # High-saturation colored stationery ink (bright yellow, cobalt/navy blue, red, green logos)
    # Also catch dark navy/blue letterhead ink (where B channel clearly exceeds R channel by >= 20),
    # while strictly preserving neutral black/charcoal laser-printed text (|B-R| < 18 and S < 45).
    hue = hsv[:, :, 0]
    sat = hsv[:, :, 1]
    val = hsv[:, :, 2]
    b_ch = top_band[:, :, 0].astype(np.int16)
    g_ch = top_band[:, :, 1].astype(np.int16)
    r_ch = top_band[:, :, 2].astype(np.int16)
    chroma_span = np.maximum(np.maximum(b_ch, g_ch), r_ch) - np.minimum(np.minimum(b_ch, g_ch), r_ch)
    is_vivid_color = (sat >= 72) & (val >= 55) & (chroma_span >= 28)
    is_navy_logo = (hue >= 92) & (hue <= 140) & (sat >= 45) & ((b_ch - r_ch) >= 18) & (val >= 32)
    colored_mask = (is_vivid_color | is_navy_logo).astype(np.uint8) * 255
    colored_ratio = float(cv2.countNonZero(colored_mask)) / float(max(1, band_h * w))
    res["coloredRatio"] = round(colored_ratio, 4)

    # Require a substantial colored banner (>= 1.2% of top-26% band)
    if colored_ratio < 0.012:
        return res

    # Verify table gridlines exist inside the same top-26% band (proves pre-printed logo collides with a table!)
    edges_bin = cv2.adaptiveThreshold(gray_top, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 21, 10)
    horiz_k = cv2.getStructuringElement(cv2.MORPH_RECT, (max(45, w // 12), 1))
    horiz_lines = cv2.morphologyEx(edges_bin, cv2.MORPH_OPEN, horiz_k)
    has_top_table_grid = int(cv2.countNonZero(horiz_lines)) >= max(120, int(w * 0.25))

    if not has_top_table_grid:
        return res

    # Suppress colored/navy letterhead ink while strictly keeping neutral dark black printed text
    # (chroma_span < 20 and gray < 105 = genuine black laser/thermal ink!)
    is_neutral_black_ink = (chroma_span < 20) & (gray_top < 115)
    k_close = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
    logo_zone = cv2.morphologyEx(colored_mask, cv2.MORPH_CLOSE, k_close)
    logo_zone = cv2.dilate(logo_zone, cv2.getStructuringElement(cv2.MORPH_RECT, (2, 2)), iterations=1)

    # Compute local paper-white color from neutral bright pixels in the top band
    paper_mask = (sat < 35) & (val > 175)
    if int(np.count_nonzero(paper_mask)) >= 200:
        paper_bgr = np.median(top_band[paper_mask], axis=0).astype(np.uint8)
    else:
        paper_bgr = np.array([245, 245, 245], dtype=np.uint8)

    replace_mask = (logo_zone > 0) & (~is_neutral_black_ink)
    if int(np.count_nonzero(replace_mask)) < max(300, int(band_h * w * 0.008)):
        return res

    cleaned = img_bgr.copy()
    cleaned_top = cleaned[0:band_h, 0:w]
    cleaned_top[replace_mask] = paper_bgr
    cleaned[0:band_h, 0:w] = cleaned_top

    out_p = Path(out_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out_p), cleaned)
    res["applied"] = True
    res["outputPath"] = str(out_p)
    res["suppressedPixels"] = int(np.count_nonzero(replace_mask))
    return res
