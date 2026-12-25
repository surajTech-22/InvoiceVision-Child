#!/usr/bin/env python3
"""Deterministic OCR & spatial geometry cross-checker for Table Analyzer HTML outputs.

Cross-checks HTML tables produced by GLM-OCR (or any VLM table parser) against:
1. HSN group headers (Sr.No=0 / 'HSN: xxxx.xx.xx') vs shifted row amounts,
2. Free / zero-value promotional rows where GST% slid into currency columns,
3. Blank-description totals rows & trailing summary/tax sections leaked into tbody,
4. Per-row item arithmetic (Gross - Disc == Taxable; Taxable + Tax == Net) and
   spatial RapidOCR horizontal-row cell alignment.
"""
from __future__ import annotations

import html as _html
import re
from typing import Any, Dict, List, Optional, Tuple


_NUM_RE = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?")
_RATE_SET = {0.0, 1.5, 2.5, 3.0, 5.0, 6.0, 9.0, 12.0, 14.0, 18.0, 28.0}
_HALF_RATE_SET = {1.5, 2.5, 6.0, 9.0, 14.0}
_HSN_HDR_DESC_RE = re.compile(r"^\s*hsn(?:\s*/\s*sac)?\s*[:\-]?\s*([\d.\s]{4,16})\s*$", re.IGNORECASE)
_SUMMARY_SECTION_RE = re.compile(
    r"^\s*(?:scheme\s+discount\s+details|total\s+scheme\s+discount|less\s*:\s*disc|discount\s+allowed|"
    r"amount\s+(?:chargeable|in\s+words)|authori[sz]ed\s+signatory|"
    r"for\s+[a-z0-9&.,\s]{2,50}\b(?:pvt\.?|private|ltd\.?|limited|llp|traders|enterprises|agencies|marketing|distributors|industries|company|co\.?)\s*$|"
    r"declaration|e\.?\s*&\s*o\.?\s*e|"
    r"gross\s*/\s*gst\s*totals?|grand\s*total|net\s+payable|net\s+invoice\s+amount|sub\s*total|subtotal)\b",
    re.IGNORECASE,
)


def _strip_tags(s: str) -> str:
    txt = re.sub(r"<br\s*/?>", " ", s or "", flags=re.IGNORECASE)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = _html.unescape(txt)
    return re.sub(r"\s+", " ", txt).strip()


def _parse_num(s: str) -> float:
    m = _NUM_RE.search(_strip_tags(s))
    if not m:
        return 0.0
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return 0.0


def _has_num(s: str) -> bool:
    return bool(_NUM_RE.search(_strip_tags(s)))


def _round2(v: float) -> float:
    return round(float(v) + (1e-9 if v >= 0 else -1e-9), 2)


def _parse_tr_cells(tr_html: str) -> Tuple[List[Dict[str, Any]], bool]:
    cells: List[Dict[str, Any]] = []
    has_th = False
    for m in re.finditer(r"<(t[hd])\b([^>]*)>(.*?)</\1>", tr_html, flags=re.IGNORECASE | re.DOTALL):
        tag = m.group(1).lower()
        attrs = m.group(2) or ""
        if tag == "th":
            has_th = True
        cs = 1
        rs = 1
        mcs = re.search(r"colspan\s*=\s*['\"]?(\d+)", attrs, re.IGNORECASE)
        mrs = re.search(r"rowspan\s*=\s*['\"]?(\d+)", attrs, re.IGNORECASE)
        if mcs:
            cs = max(1, int(mcs.group(1)))
        if mrs:
            rs = max(1, int(mrs.group(1)))
        cells.append({
            "tag": tag,
            "attrs": attrs,
            "text": _strip_tags(m.group(3)),
            "colspan": cs,
            "rowspan": rs,
        })
    return cells, has_th


def _expand_header_labels(hdr_rows: List[List[Dict[str, Any]]]) -> List[str]:
    if not hdr_rows:
        return []
    width = max(sum(c["colspan"] for c in row) for row in hdr_rows)
    grid: List[List[Optional[str]]] = [[None] * width for _ in range(len(hdr_rows))]
    for r_i, row in enumerate(hdr_rows):
        c_i = 0
        for cell in row:
            while c_i < width and grid[r_i][c_i] is not None:
                c_i += 1
            if c_i >= width:
                break
            cs = min(cell["colspan"], width - c_i)
            rs = min(cell["rowspan"], len(hdr_rows) - r_i)
            for rr in range(r_i, r_i + rs):
                for cc in range(c_i, c_i + cs):
                    grid[rr][cc] = cell["text"]
            c_i += cs
    out: List[str] = []
    for c_i in range(width):
        parts = []
        for r_i in range(len(hdr_rows)):
            v = (grid[r_i][c_i] or "").strip()
            if v and (not parts or v.lower() != parts[-1].lower()):
                parts.append(v)
        out.append(" ".join(parts).strip().lower())
    return out


def _map_columns(headers: List[str]) -> Dict[str, List[int]]:
    cols: Dict[str, List[int]] = {
        "sl_no": [], "desc": [], "hsn": [], "mrp": [], "rate": [],
        "qty": [], "free_qty": [], "gross": [], "disc": [], "taxable": [],
        "cgst_pct": [], "cgst_amt": [], "sgst_pct": [], "sgst_amt": [],
        "igst_pct": [], "igst_amt": [], "gst_pct": [], "tax_amt": [], "net": [],
    }
    for i, h in enumerate(headers):
        hn = re.sub(r"\s+", " ", h or "").strip().lower()
        if any(k in hn for k in ("sl.", "sr.", "s.no", "sr no", "sl no", "sno")):
            cols["sl_no"].append(i)
        elif any(k in hn for k in ("hsn", "sac")):
            cols["hsn"].append(i)
        elif any(k in hn for k in ("description", "sku", "product", "particular", "item name", "goods")):
            cols["desc"].append(i)
        elif "mrp" in hn:
            cols["mrp"].append(i)
        elif "free" in hn:
            cols["free_qty"].append(i)
        elif any(k in hn for k in ("gross", "total val")) and "net" not in hn:
            cols["gross"].append(i)
        elif any(k in hn for k in ("disc", "sch")):
            cols["disc"].append(i)
        elif any(k in hn for k in ("taxable", "salval", "assessable")):
            cols["taxable"].append(i)
        elif ("cgst" in hn and "%" in hn) or hn.strip() == "cgst":
            cols["cgst_pct"].append(i)
        elif "cgst" in hn:
            cols["cgst_amt"].append(i)
        elif (("sgst" in hn or "utgst" in hn) and "%" in hn) or hn.strip() in ("sgst", "utgst", "sgst/utgst"):
            cols["sgst_pct"].append(i)
        elif "sgst" in hn or "utgst" in hn:
            cols["sgst_amt"].append(i)
        elif ("igst" in hn and "%" in hn) or hn.strip() == "igst":
            cols["igst_pct"].append(i)
        elif "igst" in hn:
            cols["igst_amt"].append(i)
        elif "tax" in hn and "%" in hn:
            cols["gst_pct"].append(i)
        elif "tax" in hn and any(k in hn for k in ("amt", "amount", "val")):
            cols["tax_amt"].append(i)
        elif any(k in hn for k in ("net amt", "net amount", "inv amt", "line total", "total amt")) or (hn == "amount"):
            cols["net"].append(i)
        elif "rate" in hn:
            cols["rate"].append(i)
        elif any(k in hn for k in ("qty", "cs", "doz", "case", "pcs", "ea/ip")):
            cols["qty"].append(i)
    return cols


def _build_spatial_rows(word_boxes: Optional[List[Dict[str, Any]]], orientation_deg: int = 0) -> List[List[Dict[str, Any]]]:
    """Cluster normalized RapidOCR word boxes into reading-order horizontal rows."""
    if not word_boxes:
        return []
    rot: List[Dict[str, Any]] = []
    for b in word_boxes:
        x1, y1, x2, y2 = float(b.get("x1") or 0), float(b.get("y1") or 0), float(b.get("x2") or 0), float(b.get("y2") or 0)
        if orientation_deg == 270:
            u1, v1, u2, v2 = y1, 1.0 - x2, y2, 1.0 - x1
        elif orientation_deg == 90:
            u1, v1, u2, v2 = 1.0 - y2, x1, 1.0 - y1, x2
        elif orientation_deg == 180:
            u1, v1, u2, v2 = 1.0 - x2, 1.0 - y2, 1.0 - x1, 1.0 - y1
        else:
            u1, v1, u2, v2 = x1, y1, x2, y2
        rot.append({"u1": u1, "v1": v1, "u2": u2, "v2": v2, "uc": (u1 + u2) / 2, "vc": (v1 + v2) / 2, "text": str(b.get("text") or "")})
    rot.sort(key=lambda r: (r["vc"], r["u1"]))
    lines: List[List[Dict[str, Any]]] = []
    for b in rot:
        placed = False
        for ln in reversed(lines[-5:]):
            avg_v = sum(x["vc"] for x in ln) / len(ln)
            if abs(b["vc"] - avg_v) <= 0.014:
                ln.append(b)
                placed = True
                break
        if not placed:
            lines.append([b])
    for ln in lines:
        ln.sort(key=lambda r: r["u1"])
    return lines


def _render_clean_table(hdr_rows_raw: List[str], body_rows: List[List[str]]) -> str:
    thead = "<thead>" + "".join(hdr_rows_raw) + "</thead>" if hdr_rows_raw else ""
    trs = []
    for r in body_rows:
        tds = "".join(f"<td>{_html.escape(str(c or ''))}</td>" for c in r)
        trs.append(f"<tr>{tds}</tr>")
    return f"<table>{thead}<tbody>{''.join(trs)}</tbody></table>"


def _verify_single_table(
    table_html: str,
    spatial_lines: List[List[Dict[str, Any]]],
    summary_taxable: float,
    invoice_total: float,
    full_page_ocr_text: str = "",
) -> Tuple[str, Dict[str, Any]]:
    report: Dict[str, Any] = {
        "hsnRows": [],
        "freeRows": [],
        "itemRows": [],
        "droppedRows": [],
        "shiftRepaired": False,
    }
    tr_matches = list(re.finditer(r"<tr\b[^>]*>.*?</tr>", table_html, flags=re.IGNORECASE | re.DOTALL))
    if len(tr_matches) < 2:
        return table_html, report

    hdr_raw: List[str] = []
    hdr_parsed: List[List[Dict[str, Any]]] = []
    data_rows: List[List[str]] = []

    in_thead = bool(re.search(r"<thead\b", table_html, flags=re.IGNORECASE))
    for i, m in enumerate(tr_matches):
        tr_s = m.group(0)
        cells, has_th = _parse_tr_cells(tr_s)
        if not cells:
            continue
        is_hdr = has_th or (i == 0 and not in_thead)
        if not hdr_parsed and not is_hdr:
            is_hdr = True
        if is_hdr and not data_rows:
            hdr_raw.append(tr_s)
            hdr_parsed.append(cells)
        else:
            # Expand any colspan > 1 only for pure blank/filler prefix cells if simple, otherwise preserve texts
            flat: List[str] = []
            for c in cells:
                flat.append(c["text"])
                for _ in range(1, c["colspan"]):
                    flat.append("")
            data_rows.append(flat)

    headers = _expand_header_labels(hdr_parsed)
    width = len(headers)
    if width == 0 or not data_rows:
        return table_html, report

    col_map = _map_columns(headers)
    if not col_map["desc"] or not (col_map["taxable"] or col_map["net"] or col_map["gross"]):
        return table_html, report

    # Normalize row widths to header width
    for r in data_rows:
        if len(r) < width:
            r.extend([""] * (width - len(r)))

    desc_idx = col_map["desc"][0]
    sl_idx = col_map["sl_no"][0] if col_map["sl_no"] else -1
    gross_idx = col_map["gross"][0] if col_map["gross"] else -1
    taxable_idx = col_map["taxable"][0] if col_map["taxable"] else -1
    net_idx = col_map["net"][0] if col_map["net"] else -1
    rate_idx = col_map["rate"][0] if col_map["rate"] else -1
    mrp_idx = col_map["mrp"][0] if col_map["mrp"] else -1
    free_idx = col_map["free_qty"][0] if col_map["free_qty"] else -1
    disc_idxs = col_map["disc"]
    qty_idxs = col_map["qty"]

    # Determine tail columns (taxable .. net or end of row) for shift checks
    tail_candidates = [
        idx for key in ("taxable", "cgst_pct", "cgst_amt", "sgst_pct", "sgst_amt", "igst_pct", "igst_amt", "gst_pct", "tax_amt", "net")
        for idx in col_map[key]
    ]
    tail_start = min(tail_candidates) if tail_candidates else width

    def _row_gross_minus_disc(r: List[str]) -> Optional[float]:
        if gross_idx < 0 or gross_idx >= len(r) or not _has_num(r[gross_idx]):
            return None
        g = _parse_num(r[gross_idx])
        if g <= 0:
            return None
        d_sum = sum(abs(_parse_num(r[di])) for di in disc_idxs if di < len(r) and _has_num(r[di]))
        return _round2(g - d_sum) if d_sum <= g else None

    def _row_taxable(r: List[str]) -> float:
        return _parse_num(r[taxable_idx]) if (0 <= taxable_idx < len(r)) else 0.0

    # 1. Truncate footer summary / discount-details / secondary HSN tax summary sections embedded inside tbody
    hsn_idx = col_map["hsn"][0] if col_map["hsn"] else -1
    trimmed_rows: List[List[str]] = []
    for r in data_rows:
        d_txt = r[desc_idx] if desc_idx < len(r) else ""
        joined_row = " ".join(c for c in r if c).strip()
        row_has_item_evidence = (
            (0 <= hsn_idx < len(r) and bool(re.search(r"\b\d{4,8}\b", r[hsn_idx])))
            and (_row_taxable(r) > 0.0 or (0 <= net_idx < len(r) and _parse_num(r[net_idx]) > 0.0))
        )
        if trimmed_rows and not row_has_item_evidence and _SUMMARY_SECTION_RE.match(d_txt or joined_row):
            report["droppedRows"].append(joined_row[:80])
            # Stop keeping further rows once summary/scheme footer section starts (except if blank rows remain)
            break
        if re.match(r"^\s*hsn(?:\s*/\s*sac)?\s*(?:code)?\s*$", d_txt, re.IGNORECASE) and any("taxable" in c.lower() for c in r):
            report["droppedRows"].append(joined_row[:80])
            break
        trimmed_rows.append(r)
    data_rows = trimmed_rows

    # 2. Drop blank-description numeric Totals rows (e.g. Anvi Row 6) & detect HSN-group-header upward shifts
    cleaned_rows: List[List[str]] = []
    for r in data_rows:
        d_txt = r[desc_idx].strip() if desc_idx < len(r) else ""
        sl_txt = r[sl_idx].strip() if (0 <= sl_idx < len(r)) else ""
        if not d_txt and not sl_txt:
            nums = [_parse_num(c) for c in r if _has_num(c)]
            if nums and (
                len(nums) >= 3
                or (summary_taxable > 0 and any(abs(v - summary_taxable) <= 1.5 for v in nums))
                or (invoice_total > 0 and any(abs(v - invoice_total) <= 1.5 for v in nums))
            ):
                report["droppedRows"].append("blank_totals:" + ",".join(f"{v:.2f}" for v in nums[:4]))
                continue
        if re.fullmatch(r"\s*(?:cgst|sgst|utgst|igst|round\s*[-]?\s*off|less\s*:\s*disc.*)\s*", d_txt, re.IGNORECASE):
            report["droppedRows"].append(d_txt)
            continue
        cleaned_rows.append(r)

    # 3. Repair upward tail-column shifts onto HSN group headers (e.g. `0 | HSN: 3306.10.20` stole Row 1's `2207.06`)
    if tail_start < width and gross_idx >= 0 and taxable_idx >= tail_start:
        for i, r in enumerate(cleaned_rows):
            d_txt = r[desc_idx].strip() if desc_idx < len(r) else ""
            if not _HSN_HDR_DESC_RE.match(d_txt):
                continue
            stolen_tx = _row_taxable(r)
            if stolen_tx <= 0:
                continue
            # Only include contiguous rows whose tail was ACTUALLY shifted up from the next row (stop on Free rows or already-matched rows)
            run_idxs: List[int] = []
            for j in range(i + 1, len(cleaned_rows)):
                rj = cleaned_rows[j]
                dj = rj[desc_idx].strip()
                if _HSN_HDR_DESC_RE.match(dj):
                    break
                r_mrp = _parse_num(rj[mrp_idx]) if mrp_idx >= 0 else 0.0
                r_rate = _parse_num(rj[rate_idx]) if rate_idx >= 0 else 0.0
                r_qty = sum(_parse_num(rj[qi]) for qi in qty_idxs if qi < len(rj))
                r_free = _parse_num(rj[free_idx]) if free_idx >= 0 else 0.0
                if r_rate == 0.0 and r_qty == 0.0 and (r_free > 0.0 or r_mrp == 0.0):
                    break
                gj = _row_gross_minus_disc(rj)
                if gj is None:
                    break
                cur_tx_j = _row_taxable(rj)
                if abs(cur_tx_j - gj) <= 1.0:
                    break
                run_idxs.append(j)
            if run_idxs:
                first_exp = _row_gross_minus_disc(cleaned_rows[run_idxs[0]])
                if first_exp is not None and abs(stolen_tx - first_exp) <= 1.0:
                    # Only shift rows whose source tail is from the preceding row; preserve subsequent already-matched rows
                    saved_tails = [list(cleaned_rows[i][tail_start:width])] + [
                        list(cleaned_rows[k][tail_start:width]) for k in run_idxs[:-1]
                    ]
                    for k_off, r_idx in enumerate(run_idxs):
                        cleaned_rows[r_idx][tail_start:width] = saved_tails[k_off]
                    for ti in range(tail_start, width):
                        cleaned_rows[i][ti] = ""
                    report["shiftRepaired"] = True

    # 4. Free-row check & per-row item arithmetic check
    for idx, r in enumerate(cleaned_rows):
        d_txt = r[desc_idx].strip() if desc_idx < len(r) else ""
        if _HSN_HDR_DESC_RE.match(d_txt):
            # Ensure HSN group headers never keep bogus numeric totals
            for ti in range(tail_start, width):
                r[ti] = ""
            report["hsnRows"].append({"rowIndex": idx, "text": d_txt})
            continue

        mrp_v = _parse_num(r[mrp_idx]) if mrp_idx >= 0 else 0.0
        rate_v = _parse_num(r[rate_idx]) if rate_idx >= 0 else 0.0
        free_v = _parse_num(r[free_idx]) if free_idx >= 0 else 0.0
        paid_qty = sum(_parse_num(r[qi]) for qi in qty_idxs if qi < len(r))
        tx_v = _row_taxable(r)
        net_v = _parse_num(r[net_idx]) if (0 <= net_idx < len(r)) else 0.0
        cg_v = sum(_parse_num(r[ci]) for ci in col_map["cgst_amt"] if ci < len(r))
        sg_v = sum(_parse_num(r[si]) for si in col_map["sgst_amt"] if si < len(r))
        gross_v = _parse_num(r[gross_idx]) if gross_idx >= 0 else 0.0

        # Check if Free row had FreeQty shifted right into Gross or GST% (e.g. 2.5 / 9) slide left into currency columns
        has_int_gross_free = (
            mrp_v == 0.0
            and rate_v == 0.0
            and paid_qty == 0.0
            and 0.0 < gross_v <= 500.0
            and abs(gross_v - round(gross_v)) < 1e-6
            and (tx_v in _HALF_RATE_SET or tx_v == 0.0)
            and net_v <= 10.0
        )
        is_free_shape = (
            bool(d_txt)
            and rate_v == 0.0
            and paid_qty == 0.0
            and (free_v > 0.0 or (mrp_v == 0.0 and gross_v == 0.0) or has_int_gross_free)
            and net_v <= 10.0
        )
        if is_free_shape and (tx_v in _HALF_RATE_SET or (tx_v > 0 and tx_v == cg_v == sg_v and tx_v <= 28.0) or gross_v == free_v or has_int_gross_free):
            recovered_free = free_v if free_v > 0.0 else (gross_v if has_int_gross_free else 0.0)
            if free_idx >= 0 and free_v == 0.0 and recovered_free > 0.0:
                r[free_idx] = f"{int(round(recovered_free))}"
            if gross_idx >= 0:
                r[gross_idx] = ""
            for di in disc_idxs:
                if di < len(r):
                    r[di] = ""
            if 0 <= taxable_idx < len(r):
                r[taxable_idx] = "0.00"
            for ci in col_map["cgst_amt"] + col_map["sgst_amt"] + col_map["igst_amt"] + col_map["tax_amt"]:
                if ci < len(r):
                    r[ci] = "0.00"
            if 0 <= net_idx < len(r):
                r[net_idx] = "0.00"
            report["freeRows"].append({"rowIndex": idx, "desc": d_txt, "freeQty": recovered_free})
            continue

        # Repair individual shifted item row if Gross - abs(Disc) is printed cleanly and contradicts wrong Taxable
        exp_tx = _row_gross_minus_disc(r)
        if exp_tx is not None and exp_tx > 0.0 and taxable_idx >= 0 and abs(exp_tx - tx_v) > 2.0:
            # Verify via spatial line tokens, full_page_ocr_text, OR tax percentage consistency
            line_tokens_ok = not spatial_lines
            d_words = [w for w in re.findall(r"[a-z0-9]{3,}", d_txt.lower()) if not w.isdigit()]
            for sln in spatial_lines:
                ln_txt = " ".join(b["text"] for b in sln).lower()
                if d_words and sum(1 for w in d_words[:3] if w in ln_txt) >= min(2, len(d_words)):
                    ln_nums = [_parse_num(b["text"]) for b in sln if _has_num(b["text"])]
                    if any(abs(n - exp_tx) <= 0.60 for n in ln_nums):
                        line_tokens_ok = True
                    break
            if not line_tokens_ok and full_page_ocr_text:
                if f"{exp_tx:.2f}" in full_page_ocr_text.replace(",", ""):
                    line_tokens_ok = True
            if line_tokens_ok:
                r[taxable_idx] = f"{exp_tx:.2f}"
                # Find active GST rate on row (CGST+SGST, IGST, or combined GST%)
                igst_pct_vals = [
                    _parse_num(r[pi])
                    for pi in col_map["igst_pct"]
                    if pi < len(r) and _parse_num(r[pi]) in _RATE_SET and _parse_num(r[pi]) > 0.0
                ]
                pct_vals = [
                    _parse_num(r[pi])
                    for pi in (col_map["cgst_pct"] + col_map["sgst_pct"])
                    if pi < len(r) and _parse_num(r[pi]) in _RATE_SET and _parse_num(r[pi]) > 0.0
                ]
                is_igst_row = bool(igst_pct_vals) or (
                    bool(col_map["igst_amt"])
                    and sum(_parse_num(r[ii]) for ii in col_map["igst_amt"] if ii < len(r)) > 0.0
                    and not pct_vals
                )
                gst_rt = igst_pct_vals[0] if igst_pct_vals else (pct_vals[0] * 2.0 if pct_vals else 0.0)
                if gst_rt == 0.0 and col_map["gst_pct"]:
                    for gi in col_map["gst_pct"]:
                        gv = _parse_num(r[gi]) if gi < len(r) else 0.0
                        if gv in _RATE_SET and gv > 0.0:
                            gst_rt = gv
                            break
                if gst_rt > 0:
                    if is_igst_row and col_map["igst_amt"]:
                        igst_tax = _round2(exp_tx * gst_rt / 100.0)
                        r[col_map["igst_amt"][0]] = f"{igst_tax:.2f}"
                        if 0 <= net_idx < len(r):
                            r[net_idx] = f"{_round2(exp_tx + igst_tax):.2f}"
                    elif col_map["cgst_amt"] and col_map["sgst_amt"]:
                        half_tax = _round2(exp_tx * gst_rt / 200.0)
                        r[col_map["cgst_amt"][0]] = f"{half_tax:.2f}"
                        r[col_map["sgst_amt"][0]] = f"{half_tax:.2f}"
                        if 0 <= net_idx < len(r):
                            r[net_idx] = f"{_round2(exp_tx + 2.0 * half_tax):.2f}"
                report["shiftRepaired"] = True

        report["itemRows"].append({"rowIndex": idx, "desc": d_txt})

    # Rebalance wide cells back to header width
    out_rows = [r[:width] + ([""] * max(0, width - len(r))) for r in cleaned_rows]
    return _render_clean_table(hdr_raw, out_rows), report


def verify_and_repair_table_html(
    table_text: str,
    *,
    full_page_ocr_text: str = "",
    word_boxes: Optional[List[Dict[str, Any]]] = None,
    orientation_deg: int = 0,
    summary_taxable: float = 0.0,
    invoice_total: float = 0.0,
) -> Tuple[str, Dict[str, Any]]:
    """Cross-check and repair every HTML <table> fragment from GLM-OCR against OCR & spatial evidence."""
    spatial_lines = _build_spatial_rows(word_boxes, orientation_deg=orientation_deg)
    agg_report: Dict[str, Any] = {
        "hsnRows": [],
        "freeRows": [],
        "itemRows": [],
        "droppedRows": [],
        "shiftRepaired": False,
    }

    def _repl(match: re.Match[str]) -> str:
        repaired_tbl, sub_rep = _verify_single_table(
            match.group(0),
            spatial_lines,
            summary_taxable=float(summary_taxable or 0.0),
            invoice_total=float(invoice_total or 0.0),
            full_page_ocr_text=str(full_page_ocr_text or ""),
        )
        agg_report["hsnRows"].extend(sub_rep["hsnRows"])
        agg_report["freeRows"].extend(sub_rep["freeRows"])
        agg_report["itemRows"].extend(sub_rep["itemRows"])
        agg_report["droppedRows"].extend(sub_rep["droppedRows"])
        agg_report["shiftRepaired"] = agg_report["shiftRepaired"] or sub_rep["shiftRepaired"]
        return repaired_tbl

    repaired_text = re.sub(r"<table\b[^>]*>.*?</table>", _repl, str(table_text or ""), flags=re.IGNORECASE | re.DOTALL)
    return repaired_text, agg_report
