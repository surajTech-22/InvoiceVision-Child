from __future__ import annotations

import base64
import json
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

import cv2
import numpy as np
from PIL import Image, ImageOps
import zxingcpp


def decode_b64url(s: str) -> bytes:
    s = s.strip()
    pad = (-len(s)) % 4
    return base64.urlsafe_b64decode(s + ("=" * pad))


def parse_upi_invoice_meta(raw_text: str) -> Optional[Dict[str, Any]]:
    if not raw_text:
        return None
    s = raw_text.strip()
    if not s.lower().startswith("upi://"):
        return None
    try:
        parsed = urlparse(s)
        qs = parse_qs(parsed.query, keep_blank_values=False)
        lowered = {k.lower(): (v[0].strip() if v else "") for k, v in qs.items()}
        gstin = re.sub(r"[^A-Za-z0-9]", "", lowered.get("gstin") or "").upper()
        if not re.fullmatch(r"[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]", gstin):
            gstin = ""
        inv_no = (lowered.get("invoiceno") or lowered.get("tr") or "").strip()
        inv_dt_raw = (lowered.get("invoicedate") or lowered.get("td") or "").strip()
        inv_dt = inv_dt_raw.split(" ")[0].split("T")[0].strip() if inv_dt_raw else ""
        payee = (lowered.get("pn") or "").strip()
        amt = (lowered.get("am") or "").strip()
        upi_pa = (lowered.get("pa") or "").strip()
        upi_tn = (lowered.get("tn") or "").strip()
        upi_cgst = upi_sgst = upi_igst = upi_cess = 0.0
        brkup = (lowered.get("gstbrkup") or "").strip()
        if brkup:
            for key_b in ("cgst", "sgst", "igst", "cess"):
                mb = re.search(rf"\b{key_b}\s*[:=]\s*([0-9]+(?:\.[0-9]+)?)", brkup, re.IGNORECASE)
                if mb:
                    val_b = float(mb.group(1))
                    if key_b == "cgst":
                        upi_cgst = val_b
                    elif key_b == "sgst":
                        upi_sgst = val_b
                    elif key_b == "igst":
                        upi_igst = val_b
                    elif key_b == "cess":
                        upi_cess = val_b
        if not gstin and not inv_no and (upi_cgst + upi_sgst + upi_igst) <= 0.0:
            return None
        return {
            "sellerGstin": gstin,
            "payeeName": payee,
            "invoiceNo": inv_no,
            "invoiceDate": inv_dt,
            "amount": amt,
            "vpa": upi_pa,
            "note": upi_tn,
            "cgst": round(upi_cgst, 2),
            "sgst": round(upi_sgst, 2),
            "igst": round(upi_igst, 2),
            "cess": round(upi_cess, 2),
        }
    except Exception:
        return None


def parse_einvoice_jwt(raw_text: str) -> Optional[Dict[str, Any]]:
    if not raw_text:
        return None
    s = raw_text.strip()
    if s.lower().startswith("upi://"):
        return None
    if s.count(".") >= 2 and s.startswith("eyJ"):
        parts = s.split(".")
        try:
            payload = json.loads(decode_b64url(parts[1]).decode("utf-8", errors="replace"))
            data_field = payload.get("data")
            if isinstance(data_field, str):
                inner = json.loads(data_field)
            elif isinstance(data_field, dict):
                inner = data_field
            else:
                inner = payload
            if isinstance(inner, dict) and any(k in inner for k in ("SellerGstin", "BuyerGstin", "DocNo", "Irn")):
                return inner
        except Exception:
            return None
    if s.startswith("{"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict) and any(k in obj for k in ("SellerGstin", "BuyerGstin", "DocNo", "Irn")):
                return obj
        except Exception:
            return None
    return None


def _try_wechat_sr_qr(img_bgr: np.ndarray) -> List[tuple[str, Optional[tuple[float, float, float, float]]]]:
    """Optional WeChatQRCode CNN Super-Resolution fallback when opencv-contrib C++ binding is present."""
    cls = getattr(cv2, "wechat_qrcode_WeChatQRCode", None)
    if cls is None and hasattr(cv2, "wechat_qrcode"):
        cls = getattr(cv2.wechat_qrcode, "WeChatQRCode", None)
    if cls is None:
        return []
    out: List[tuple[str, Optional[tuple[float, float, float, float]]]] = []
    h, w = img_bgr.shape[:2]
    try:
        det = cls()
        texts, pts = det.detectAndDecode(img_bgr)
        for idx_t, txt in enumerate(texts or ()):
            if not txt:
                continue
            box_norm: Optional[tuple[float, float, float, float]] = None
            try:
                if pts is not None and idx_t < len(pts):
                    poly = pts[idx_t]
                    xs = [float(p[0]) / max(1, w) for p in poly]
                    ys = [float(p[1]) / max(1, h) for p in poly]
                    box_norm = (round(max(0.0, min(xs)), 4), round(max(0.0, min(ys)), 4), round(min(1.0, max(xs)), 4), round(min(1.0, max(ys)), 4))
            except Exception:
                box_norm = None
            out.append((str(txt), box_norm))
    except Exception:
        return []
    return out


def _scan_array_with_boxes(
    img_bgr: np.ndarray,
    qr_det: cv2.QRCodeDetector,
    use_cv2: bool = True,
    try_global_binarizer: bool = False,
) -> List[tuple[str, Optional[tuple[float, float, float, float]]]]:
    """Return list of (decoded_text, norm_box_in_img_bgr) pairs."""
    found: List[tuple[str, Optional[tuple[float, float, float, float]]]] = []
    seen_local: set[str] = set()
    h, w = img_bgr.shape[:2]
    binarizers = (
        [zxingcpp.Binarizer.LocalAverage, zxingcpp.Binarizer.GlobalHistogram]
        if try_global_binarizer
        else [zxingcpp.Binarizer.LocalAverage]
    )
    for bzr in binarizers:
        try:
            for res in zxingcpp.read_barcodes(
                img_bgr,
                formats=zxingcpp.BarcodeFormat.QRCode,
                binarizer=bzr,
                try_rotate=True,
                try_downscale=True,
            ):
                if not res.text or res.text in seen_local:
                    continue
                seen_local.add(res.text)
                box_norm: Optional[tuple[float, float, float, float]] = None
                try:
                    pos = res.position
                    xs = [
                        float(pos.top_left.x) / max(1, w),
                        float(pos.top_right.x) / max(1, w),
                        float(pos.bottom_right.x) / max(1, w),
                        float(pos.bottom_left.x) / max(1, w),
                    ]
                    ys = [
                        float(pos.top_left.y) / max(1, h),
                        float(pos.top_right.y) / max(1, h),
                        float(pos.bottom_right.y) / max(1, h),
                        float(pos.bottom_left.y) / max(1, h),
                    ]
                    bx1, by1 = max(0.0, min(xs)), max(0.0, min(ys))
                    bx2, by2 = min(1.0, max(xs)), min(1.0, max(ys))
                    if bx2 > bx1 + 0.005 and by2 > by1 + 0.005:
                        box_norm = (round(bx1, 4), round(by1, 4), round(bx2, 4), round(by2, 4))
                except Exception:
                    box_norm = None
                found.append((res.text, box_norm))
        except Exception:
            pass
    if not found:
        for wt, wb in _try_wechat_sr_qr(img_bgr):
            if wt not in seen_local:
                seen_local.add(wt)
                found.append((wt, wb))
    if not use_cv2 or found:
        return found
    try:
        ok, decoded_info, pts, _ = qr_det.detectAndDecodeMulti(img_bgr)
        if ok and decoded_info is not None:
            for idx_d, item in enumerate(decoded_info):
                if not item:
                    continue
                box_norm = None
                try:
                    if pts is not None and idx_d < len(pts):
                        poly = pts[idx_d]
                        xs = [float(p[0]) / max(1, w) for p in poly]
                        ys = [float(p[1]) / max(1, h) for p in poly]
                        box_norm = (round(max(0.0, min(xs)), 4), round(max(0.0, min(ys)), 4), round(min(1.0, max(xs)), 4), round(min(1.0, max(ys)), 4))
                except Exception:
                    box_norm = None
                found.append((item, box_norm))
    except Exception:
        pass
    if not found:
        try:
            val, poly, _ = qr_det.detectAndDecode(img_bgr)
            if val:
                box_norm = None
                try:
                    if poly is not None and len(poly) > 0:
                        arr_pts = poly[0] if len(poly.shape) == 3 else poly
                        xs = [float(p[0]) / max(1, w) for p in arr_pts]
                        ys = [float(p[1]) / max(1, h) for p in arr_pts]
                        box_norm = (round(max(0.0, min(xs)), 4), round(max(0.0, min(ys)), 4), round(min(1.0, max(xs)), 4), round(min(1.0, max(ys)), 4))
                except Exception:
                    box_norm = None
                found.append((val, box_norm))
        except Exception:
            pass
    return found


def _scan_array(img_bgr: np.ndarray, qr_det: cv2.QRCodeDetector, use_cv2: bool = True) -> List[str]:
    return [txt for txt, _ in _scan_array_with_boxes(img_bgr, qr_det, use_cv2=use_cv2)]


def _prep_variants(crop_bgr: np.ndarray, heavy: bool = False) -> List[tuple]:
    out = [("orig", crop_bgr)]
    h, w = crop_bgr.shape[:2]
    gray = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8)).apply(gray)
    out.append(("clahe", cv2.cvtColor(clahe, cv2.COLOR_GRAY2BGR)))
    if heavy:
        # Adaptive Gaussian threshold handles uneven mobile shadows & glare far better than global Otsu alone
        adapt = cv2.adaptiveThreshold(clahe, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 8)
        out.append(("adapt", cv2.cvtColor(adapt, cv2.COLOR_GRAY2BGR)))
        _, otsu = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        out.append(("otsu", cv2.cvtColor(otsu, cv2.COLOR_GRAY2BGR)))
        if max(h, w) >= 1600:
            # Downscale pass removes moire / camera grain on 12MP-48MP phone captures
            down = cv2.resize(crop_bgr, None, fx=0.65, fy=0.65, interpolation=cv2.INTER_AREA)
            out.append(("down065", down))
        if max(h, w) <= 3200:
            scale_up = 2.0 if max(h, w) <= 2200 else 1.5
            up2 = cv2.resize(crop_bgr, None, fx=scale_up, fy=scale_up, interpolation=cv2.INTER_CUBIC)
            out.append(("up2", up2))
            up2_gray = cv2.cvtColor(up2, cv2.COLOR_BGR2GRAY)
            up2_clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8)).apply(up2_gray)
            out.append(("up2_clahe", cv2.cvtColor(up2_clahe, cv2.COLOR_GRAY2BGR)))
            blur = cv2.GaussianBlur(up2_clahe, (0, 0), 1.0)
            sharp = cv2.addWeighted(up2_clahe, 1.7, blur, -0.7, 0)
            out.append(("up2_sharp", cv2.cvtColor(sharp, cv2.COLOR_GRAY2BGR)))
    return out


def _decode_single(image_path: str) -> Dict[str, Any]:
    pil_img = ImageOps.exif_transpose(Image.open(image_path)).convert("RGB")
    img_bgr = cv2.cvtColor(np.array(pil_img), cv2.COLOR_RGB2BGR)
    full_h, full_w = img_bgr.shape[:2]

    state_lock = threading.Lock()
    stop_event = threading.Event()
    raw_codes: List[str] = []
    seen_texts = set()
    einvoice: Optional[Dict[str, Any]] = None
    upi_codes: List[str] = []
    upi_meta: Optional[Dict[str, Any]] = None
    decode_pass = None
    qr_box_norm: Optional[List[float]] = None

    def try_region(
        region_name: str,
        region_bgr: np.ndarray,
        heavy: bool = False,
        roi_frac: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0),
    ) -> bool:
        nonlocal einvoice, upi_meta, decode_pass, qr_box_norm
        if stop_event.is_set():
            return False
        qr_det = cv2.QRCodeDetector()
        rx1, ry1, rx2, ry2 = roi_frac
        for vname, var in _prep_variants(region_bgr, heavy=heavy):
            if stop_event.is_set():
                return False
            hits = _scan_array_with_boxes(var, qr_det, use_cv2=(not heavy), try_global_binarizer=heavy)
            for t, local_box in hits:
                parsed = parse_einvoice_jwt(t)
                mapped_box: Optional[List[float]] = None
                if local_box is not None:
                    lx1, ly1, lx2, ly2 = local_box
                    mapped_box = [
                        round(max(0.0, min(1.0, rx1 + lx1 * (rx2 - rx1))), 4),
                        round(max(0.0, min(1.0, ry1 + ly1 * (ry2 - ry1))), 4),
                        round(max(0.0, min(1.0, rx1 + lx2 * (rx2 - rx1))), 4),
                        round(max(0.0, min(1.0, ry1 + ly2 * (ry2 - ry1))), 4),
                    ]
                with state_lock:
                    if t not in seen_texts:
                        seen_texts.add(t)
                        raw_codes.append(t)
                        if t.strip().lower().startswith("upi://"):
                            upi_codes.append(t)
                            if upi_meta is None:
                                upi_meta = parse_upi_invoice_meta(t)
                    if parsed and einvoice is None:
                        einvoice = parsed
                        decode_pass = f"{region_name}:{vname}"
                        if mapped_box is not None:
                            qr_box_norm = mapped_box
                        stop_event.set()
                        return True
        return False

    # Fast path: zxingcpp.read_barcodes(try_rotate=True) natively checks 0/90/180/270 in C++
    if not try_region("full_rot0", img_bgr, heavy=False, roi_frac=(0.0, 0.0, 1.0, 1.0)):
        h, w = full_h, full_w
        # Wave 1: overlapping quadrant + top/bottom/center strips so centered QRs are never sliced
        quads = [
            ("quad_tr", img_bgr[0:int(h * 0.55), int(w * 0.45):w], (0.45, 0.0, 1.0, 0.55)),
            ("quad_br", img_bgr[int(h * 0.45):h, int(w * 0.45):w], (0.45, 0.45, 1.0, 1.0)),
            ("quad_tl", img_bgr[0:int(h * 0.55), 0:int(w * 0.55)], (0.0, 0.0, 0.55, 0.55)),
            ("quad_bl", img_bgr[int(h * 0.45):h, 0:int(w * 0.55)], (0.0, 0.45, 0.55, 1.0)),
            ("quad_mid_r", img_bgr[int(h * 0.15):int(h * 0.65), int(w * 0.45):w], (0.45, 0.15, 1.0, 0.65)),
            ("top_50", img_bgr[0:int(h * 0.50), 0:w], (0.0, 0.0, 1.0, 0.50)),
            ("bottom_50", img_bgr[int(h * 0.50):h, 0:w], (0.0, 0.50, 1.0, 1.0)),
        ]
        with ThreadPoolExecutor(max_workers=6, thread_name_prefix="QRChild") as pool:
            for f in [pool.submit(try_region, rn, reg, False, rf) for rn, reg, rf in quads]:
                f.result()
            if not stop_event.is_set():
                # Wave 2: upscaled/adaptive/global-binarizer pass across overlapping header/corner ROIs + tight top-right NIC QR crop
                tr_tight = ("tr_tight", img_bgr[0:int(h * 0.38), int(w * 0.55):w], (0.55, 0.0, 1.0, 0.38))
                heavy_rois = [tr_tight, quads[0], quads[5], quads[4], quads[2], quads[1], quads[6], quads[3]]
                for f in [pool.submit(try_region, rn, reg, True, rf) for rn, reg, rf in heavy_rois]:
                    f.result()

    return {
        "raw_codes": raw_codes,
        "upi_codes": upi_codes,
        "upi_meta": upi_meta,
        "einvoice": einvoice,
        "decode_pass": decode_pass,
        "qr_box_norm": qr_box_norm,
    }


def decode_qr_from_image(image_path: str, extra_paths: Optional[List[str]] = None) -> Dict[str, Any]:
    paths = [image_path] + [p for p in (extra_paths or []) if p and os.path.exists(p)]
    if len(paths) <= 1:
        results = [_decode_single(p) for p in paths]
    else:
        with ThreadPoolExecutor(max_workers=min(4, len(paths)), thread_name_prefix="QRPageChild") as pool:
            results = list(pool.map(_decode_single, paths))
    all_raw: List[str] = []
    all_upi: List[str] = []
    einvoice: Optional[Dict[str, Any]] = None
    upi_meta: Optional[Dict[str, Any]] = None
    decode_pass = None
    qr_box_norm: Optional[List[float]] = None
    qr_page_index: Optional[int] = None
    for p_idx, r in enumerate(results):
        for code in r["raw_codes"]:
            if code not in all_raw:
                all_raw.append(code)
        for code in r["upi_codes"]:
            if code not in all_upi:
                all_upi.append(code)
        if r.get("upi_meta") and upi_meta is None:
            upi_meta = r["upi_meta"]
        if r["einvoice"] and einvoice is None:
            einvoice = r["einvoice"]
            decode_pass = r["decode_pass"]
            qr_box_norm = r.get("qr_box_norm")
            qr_page_index = p_idx
    return {
        "image": os.path.basename(image_path),
        "einvoice_found": einvoice is not None,
        "decode_pass": decode_pass,
        "einvoice": einvoice,
        "upi_meta": upi_meta,
        "raw_codes": all_raw,
        "upi_ignored_count": len(all_upi),
        "other_qr_count": max(0, len(all_raw) - len(all_upi) - (1 if einvoice else 0)),
        "qr_box_norm": qr_box_norm,
        "qr_page_index": qr_page_index,
    }
