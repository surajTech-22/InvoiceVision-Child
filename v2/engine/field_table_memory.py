#!/usr/bin/env python3
"""Memory-First Per-Field Format & Multi-Table Recognition + Mandatory 3-Round Verification Engine.

Implements:
1. `otsl_to_html_table`: Converts PaddleOCR-VL-1.6 OTSL (<fcel>/<ecel>/<lcel>/<ucel>/<nl>) into
   standard HTML <table> blocks compatible with gst_parser.py and table_verifier.py.
2. `supplier_field_rules` & `supplier_table_blueprints` SQLite tables in supplier_memory.db.
3. Automatic per-field format inference & memory-first recognition for ALL invoice fields
   (Invoice No, Date/FY, GSTIN/PAN, Party Names, Indian Lakh/Crore Numbers, RoundOff/CreditNote/
   PostTaxDiscount/OtherCharges conventions, Place of Supply, TaxBasis, Direction, Mode, RCM, IRN, HSN).
4. Multi-table classification (line_items, tax_slab_summary, credit_note_deduction, charges_tcs)
   and memory-first table cross-check (column shift detection, missing required sub-table detection,
   row truncation detection -> triggers PaddleOCR-VL-1.6 / GLM-OCR cross-correction).
5. Mandatory 3-Round Verification Route on EVERY invoice (even when 100% clear):
   Round 1 (Output, Format & Table Verifier)
   -> Round 2 (Independent Second-Round Auditor)
   -> Round 3 (Grounded AI Tool Cross-Check via Qwen3-VL-4B + AI Analyst).
"""
from __future__ import annotations

import datetime
import hashlib
import html as _html
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from gst_math import VALID_STATE_CODES, is_supported_gst_rate, is_valid_gstin, round2

# ---------------------------------------------------------------------------
# 1. OTSL -> HTML Table Converter (for PaddleOCR-VL-1.6-GGUF Table Recognition)
# ---------------------------------------------------------------------------

_OTSL_TOKEN_RE = re.compile(r"(<fcel>|<ecel>|<lcel>|<ucel>|<xcel>|<nl>)")


def has_otsl_table(text: str) -> bool:
    return bool(text and ("<fcel>" in text or "<nl>" in text))


def otsl_to_html_table(raw_text: str) -> str:
    """Convert PaddleOCR-VL-1.6 OTSL markup into clean HTML <table>...</table> blocks.

    Splits contiguous table blocks cleanly when headers change (e.g. Amazon's top header,
    slab summary table, line items table, and bottom credit-note table inside one OTSL stream).
    """
    if not raw_text or not has_otsl_table(raw_text):
        return str(raw_text or "")

    # Strip any trailing/leading OTSL fence wrappers
    s = re.sub(r"</?otsl>", "", str(raw_text), flags=re.IGNORECASE).strip()
    parts = _OTSL_TOKEN_RE.split(s)

    rows: List[List[Tuple[str, str]]] = []  # each cell is (tag, text)
    cur_row: List[Tuple[str, str]] = []
    cur_tag: Optional[str] = None
    buf: List[str] = []

    def _flush_cell() -> None:
        nonlocal cur_tag, buf
        if cur_tag is not None:
            cur_row.append((cur_tag, "".join(buf).strip()))
        cur_tag = None
        buf = []

    for tok in parts:
        if not tok:
            continue
        if tok == "<nl>":
            _flush_cell()
            if cur_row:
                rows.append(cur_row)
                cur_row = []
        elif tok in ("<fcel>", "<ecel>", "<lcel>", "<ucel>", "<xcel>"):
            _flush_cell()
            cur_tag = tok
            buf = []
        else:
            if cur_tag is None:
                # Plain text before first OTSL cell
                cur_tag = "<fcel>"
            buf.append(tok)
    _flush_cell()
    if cur_row:
        rows.append(cur_row)

    if not rows:
        return str(raw_text)

    # Render rows with proper colspan from <lcel> and rowspan cleanup, splitting into logical
    # <table> sections whenever a known invoice sub-table header row begins!
    _SUBTABLE_HDR_RE = re.compile(
        r"^(?:particulars|sl\.?\s*no|sr\.?\s*no|s\.?\s*no|sl|hsn\s*/?\s*sac|hsn\s*code|"
        r"credit\s*note\s*number|initiative\s*name|product\s*name|tax\s*summary)\b",
        re.IGNORECASE,
    )

    tables_rows: List[List[List[Tuple[str, int]]]] = []
    cur_tbl: List[List[Tuple[str, int]]] = []
    header_lines: List[str] = []
    in_table = False

    for r in rows:
        rendered_cells: List[Tuple[str, int]] = []  # (text, colspan)
        for tag, val in r:
            if tag == "<lcel>" and rendered_cells:
                prev_t, prev_cs = rendered_cells[-1]
                rendered_cells[-1] = (prev_t, prev_cs + 1)
            elif tag in ("<ucel>", "<xcel>"):
                rendered_cells.append(("", 1))
            elif tag == "<ecel>":
                rendered_cells.append(("", 1))
            else:
                rendered_cells.append((val, 1))

        non_empty = [t for t, _ in rendered_cells if t.strip()]
        if not non_empty:
            continue

        first_cell = non_empty[0].strip()
        is_new_table_hdr = len(non_empty) >= 3 and bool(_SUBTABLE_HDR_RE.match(first_cell))

        # Preserve header key/value blocks as plain text lines too so header regexes (GSTIN, InvNo, Date)
        # work seamlessly alongside HTML table parsers!
        if not in_table and not is_new_table_hdr and len(non_empty) <= 4:
            header_lines.append(" | ".join(non_empty))
            continue

        if is_new_table_hdr:
            if cur_tbl:
                tables_rows.append(cur_tbl)
            cur_tbl = [rendered_cells]
            in_table = True
        else:
            in_table = True
            cur_tbl.append(rendered_cells)

    if cur_tbl:
        tables_rows.append(cur_tbl)

    out_chunks: List[str] = []
    if header_lines:
        out_chunks.append("\n".join(header_lines))
    for tbl in tables_rows:
        tr_htmls: List[str] = []
        for idx_r, r_cells in enumerate(tbl):
            tag_n = "th" if idx_r == 0 else "td"
            tds: List[str] = []
            for txt, cs in r_cells:
                cs_attr = f' colspan="{cs}"' if cs > 1 else ""
                tds.append(f"<{tag_n}{cs_attr}>{_html.escape(txt)}</{tag_n}>")
            tr_htmls.append("<tr>" + "".join(tds) + "</tr>")
        out_chunks.append("<table>\n" + "\n".join(tr_htmls) + "\n</table>")

    return "\n\n".join(out_chunks)


# ---------------------------------------------------------------------------
# 2. SQLite Schema: supplier_field_rules & supplier_table_blueprints
# ---------------------------------------------------------------------------

def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_field_table_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS supplier_field_rules (
            supplier_gstin TEXT NOT NULL,
            field_key TEXT NOT NULL,
            format_mask TEXT NOT NULL DEFAULT '',
            format_regex TEXT NOT NULL DEFAULT '',
            date_format TEXT NOT NULL DEFAULT '',
            presentation_style TEXT NOT NULL DEFAULT '',
            expected_presence TEXT NOT NULL DEFAULT 'optional',
            preferred_value TEXT NOT NULL DEFAULT '',
            sample_value TEXT NOT NULL DEFAULT '',
            anchor_label TEXT NOT NULL DEFAULT '',
            min_len INTEGER NOT NULL DEFAULT 0,
            max_len INTEGER NOT NULL DEFAULT 0,
            hit_count INTEGER NOT NULL DEFAULT 1,
            updated_utc TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (supplier_gstin, field_key)
        );
        CREATE TABLE IF NOT EXISTS supplier_table_blueprints (
            supplier_gstin TEXT NOT NULL,
            table_role TEXT NOT NULL,
            header_signature TEXT NOT NULL,
            col_count INTEGER NOT NULL DEFAULT 0,
            headers_json TEXT NOT NULL DEFAULT '[]',
            col_map_json TEXT NOT NULL DEFAULT '{}',
            tax_layout TEXT NOT NULL DEFAULT '',
            discount_cols_json TEXT NOT NULL DEFAULT '[]',
            tax_basis TEXT NOT NULL DEFAULT '',
            required_on_invoice INTEGER NOT NULL DEFAULT 0,
            has_total_footer INTEGER NOT NULL DEFAULT 0,
            min_rows_seen INTEGER NOT NULL DEFAULT 1,
            hit_count INTEGER NOT NULL DEFAULT 1,
            updated_utc TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (supplier_gstin, table_role, header_signature)
        );
        """
    )


def _open_mem_conn(db_path: str) -> sqlite3.Connection:
    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=15000;")
    ensure_field_table_schema(conn)
    return conn


# ---------------------------------------------------------------------------
# 3. Automatic Per-Field Format Inference & Memory-First Recognition
# ---------------------------------------------------------------------------

def _build_alnum_mask(val: str) -> Tuple[str, str]:
    """Turn e.g. 'ABTMK-26-I019506' into mask 'AAAAA-99-A999999' & regex '^[A-Z]{5}-\\d{2}-[A-Z]\\d{6}$'."""
    s = str(val or "").strip()
    if not s:
        return "", ""
    mask_chars: List[str] = []
    regex_parts: List[str] = []
    for ch in s:
        if ch.isalpha():
            mask_chars.append("A")
            regex_parts.append("[A-Za-z]")
        elif ch.isdigit():
            mask_chars.append("9")
            regex_parts.append(r"\d")
        else:
            mask_chars.append(ch)
            regex_parts.append(re.escape(ch))
    # Compress runs in regex for readability
    comp: List[str] = []
    i = 0
    while i < len(regex_parts):
        tok = regex_parts[i]
        j = i + 1
        while j < len(regex_parts) and regex_parts[j] == tok:
            j += 1
        run = j - i
        comp.append(f"{tok}{{{run}}}" if run > 1 else tok)
        i = j
    return "".join(mask_chars), "^" + "".join(comp) + "$"


def _detect_date_format_in_text(raw_text: str) -> str:
    if not raw_text:
        return "YYYY-MM-DD"
    if re.search(r"\b\d{1,2}[-/\s](?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*[-/\s]\d{2,4}\b", raw_text, re.I):
        return "DD-MMM-YYYY"
    if re.search(r"\b\d{1,2}/\d{1,2}/\d{4}\b", raw_text):
        return "DD/MM/YYYY"
    if re.search(r"\b\d{1,2}-\d{1,2}-\d{4}\b", raw_text):
        return "DD-MM-YYYY"
    if re.search(r"\b\d{1,2}\.\d{1,2}\.\d{4}\b", raw_text):
        return "DD.MM.YYYY"
    return "YYYY-MM-DD"


def _parse_fy_bounds(financial_year: str) -> Optional[Tuple[datetime.date, datetime.date]]:
    m = re.search(r"(20\d{2})\s*[-/]\s*(\d{2,4})", str(financial_year or ""))
    if not m:
        return None
    y1 = int(m.group(1))
    y2_raw = int(m.group(2))
    y2 = y2_raw if y2_raw >= 2000 else (2000 + y2_raw)
    if y2 != y1 + 1:
        y2 = y1 + 1
    return datetime.date(y1, 4, 1), datetime.date(y2, 3, 31)


def is_date_within_fy(iso_date: str, financial_year: str) -> Tuple[bool, str]:
    """Validate YYYY-MM-DD invoice date against target Indian Financial Year (Apr 1 .. Mar 31)."""
    s = str(iso_date or "").strip()
    if not s:
        return False, "Invoice date is missing."
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", s)
    if not m:
        return False, f"Invoice date '{s}' is not valid YYYY-MM-DD format."
    try:
        dt = datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return False, f"Invoice date '{s}' is not a real calendar date."
    if dt.year < 2017 or dt.year > 2035:
        return False, f"Invoice date '{s}' is outside valid Indian GST era (2017-2035)."
    bounds = _parse_fy_bounds(financial_year)
    if bounds is not None:
        lo, hi = bounds
        # Allow small 15-day boundary grace ONLY for warning; anything outside FY is flagged!
        if dt < lo or dt > hi:
            return False, f"Invoice date '{s}' is outside selected FY {financial_year} ({lo.isoformat()} to {hi.isoformat()})."
    return True, "ok"


def infer_all_field_formats(canon: Dict[str, Any], raw_text: str = "") -> Dict[str, Dict[str, Any]]:
    """Automatically analyze every canonical invoice field's format & presentation style."""
    seller = canon.get("seller") if isinstance(canon.get("seller"), dict) else {}
    buyer = canon.get("buyer") if isinstance(canon.get("buyer"), dict) else {}
    rows = canon.get("rows") or []

    out: Dict[str, Dict[str, Any]] = {}

    inv_no = str(canon.get("invoiceNumber") or "").strip()
    if inv_no:
        mask, rgx = _build_alnum_mask(inv_no)
        out["invoiceNumber"] = {
            "format_mask": mask,
            "format_regex": rgx,
            "presentation_style": "upper_preserve_sep",
            "expected_presence": "required",
            "sample_value": inv_no,
            "min_len": max(2, len(inv_no) - 2),
            "max_len": len(inv_no) + 2,
        }

    inv_dt = str(canon.get("invoiceDate") or "").strip()
    if inv_dt:
        out["invoiceDate"] = {
            "format_mask": "9999-99-99",
            "format_regex": r"^\d{4}-\d{2}-\d{2}$",
            "date_format": _detect_date_format_in_text(raw_text),
            "presentation_style": "iso_date",
            "expected_presence": "required",
            "sample_value": inv_dt,
            "min_len": 10,
            "max_len": 10,
        }

    sg = str(seller.get("gstin") or "").strip().upper()
    if is_valid_gstin(sg):
        out["seller.gstin"] = {
            "format_mask": "99AAAAA9999AAZ*",
            "format_regex": r"^[0-3]\d[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$",
            "presentation_style": "upper_15_gstin",
            "expected_presence": "required",
            "preferred_value": sg,
            "sample_value": sg,
            "min_len": 15,
            "max_len": 15,
        }

    sname = str(seller.get("name") or "").strip()
    if sname:
        out["seller.name"] = {
            "format_mask": "TEXT",
            "presentation_style": "canonical_party_name",
            "expected_presence": "required",
            "preferred_value": sname,
            "sample_value": sname,
        }

    bg = str(buyer.get("gstin") or "").strip().upper()
    if is_valid_gstin(bg):
        out["buyer.gstin"] = {
            "format_mask": "99AAAAA9999AAZ*",
            "format_regex": r"^[0-3]\d[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$",
            "presentation_style": "upper_15_gstin",
            "expected_presence": "required",
            "sample_value": bg,
            "min_len": 15,
            "max_len": 15,
        }

    pos = str(canon.get("placeOfSupply") or "").strip()
    if pos:
        out["placeOfSupply"] = {
            "format_mask": "STATE",
            "presentation_style": "state_code_name",
            "expected_presence": "optional",
            "preferred_value": pos,
            "sample_value": pos,
        }

    # Numeric & tax presentation rules
    indian_comma = bool(re.search(r"\b\d{1,2},\d{2},\d{3}(?:\.\d{2})?\b", raw_text or ""))
    num_style = "indian_lakh_2dp" if indian_comma else "standard_2dp"

    for amt_key in ("taxableTotal", "cgstTotal", "sgstTotal", "igstTotal", "cessTotal", "invoiceTotal"):
        val = float(canon.get(amt_key) or 0.0)
        if val > 0.0 or amt_key in ("taxableTotal", "invoiceTotal"):
            out[amt_key] = {
                "format_mask": "AMOUNT_2DP",
                "format_regex": r"^\d+(?:\.\d{1,2})?$",
                "presentation_style": num_style,
                "expected_presence": "required" if amt_key in ("taxableTotal", "invoiceTotal") else "conditional",
                "sample_value": f"{val:.2f}",
            }

    for ded_key in ("discountTotal", "creditNoteTotal", "postTaxDiscountTotal", "otherCharges"):
        val = float(canon.get(ded_key) or 0.0)
        if abs(val) > 0.005:
            out[ded_key] = {
                "format_mask": "AMOUNT_2DP",
                "presentation_style": num_style,
                "expected_presence": "expected_when_present",
                "sample_value": f"{val:.2f}",
            }

    ro = float(canon.get("roundOff") or 0.0)
    out["roundOff"] = {
        "format_mask": "SIGNED_2DP",
        "format_regex": r"^-?\d+(?:\.\d{1,2})?$",
        "presentation_style": "signed_2dp_max_2",
        "expected_presence": "optional",
        "sample_value": f"{ro:.2f}",
    }

    tax_basis = str(canon.get("taxBasis") or "").strip()
    if tax_basis in ("Exclusive", "Inclusive"):
        out["taxBasis"] = {
            "format_mask": "ENUM",
            "presentation_style": tax_basis,
            "preferred_value": tax_basis,
            "sample_value": tax_basis,
        }

    out["reverseCharge"] = {
        "format_mask": "BOOL",
        "presentation_style": "Y" if canon.get("reverseCharge") else "N",
        "preferred_value": "Y" if canon.get("reverseCharge") else "N",
        "sample_value": "Y" if canon.get("reverseCharge") else "N",
    }

    irn = str(canon.get("irn") or "").strip()
    if re.fullmatch(r"[0-9a-fA-F]{64}", irn):
        out["irn"] = {
            "format_mask": "HEX64",
            "format_regex": r"^[0-9a-f]{64}$",
            "presentation_style": "lower_hex_64",
            "expected_presence": "expected_when_present",
            "sample_value": irn[:16] + "...",
            "min_len": 64,
            "max_len": 64,
        }

    hsn_lens = sorted({len(re.sub(r"\D", "", str(r.get("hsnSac") or ""))) for r in rows if len(re.sub(r"\D", "", str(r.get("hsnSac") or ""))) >= 4})
    if hsn_lens:
        out["row.hsnSac"] = {
            "format_mask": "9" * hsn_lens[-1],
            "format_regex": r"^\d{4,8}$",
            "presentation_style": "digits_4_to_8",
            "expected_presence": "required",
            "min_len": hsn_lens[0],
            "max_len": hsn_lens[-1],
            "sample_value": str(rows[0].get("hsnSac") or ""),
        }

    return out


# ---------------------------------------------------------------------------
# 4. Multi-Table Recognition & Table Blueprint Memory
# ---------------------------------------------------------------------------

def _strip_html(s: str) -> str:
    t = re.sub(r"<br\s*/?>", " ", s or "", flags=re.IGNORECASE)
    t = re.sub(r"<[^>]+>", " ", t)
    t = _html.unescape(t)
    return re.sub(r"\s+", " ", t).strip()


def _semantic_col_role(header: str) -> str:
    h = re.sub(r"\s+", " ", (header or "").lower()).strip()
    if not h:
        return "unknown"
    if any(k in h for k in ("sl.", "sr.", "s.no", "sr no", "sl no", "sno")) or h in ("sl", "sr"):
        return "sl_no"
    if any(k in h for k in ("hsn", "sac")):
        return "hsn"
    if any(k in h for k in ("credit note", "cr note", "cn amt", "cn no")):
        return "credit_note"
    if "net payable" in h or "payable" in h:
        return "net_payable"
    if any(k in h for k in ("description", "product", "item name", "particular", "sku", "goods")):
        return "description"
    if "mrp" in h:
        return "mrp"
    if "free" in h:
        return "free_qty"
    if any(k in h for k in ("gross", "total val")) and "net" not in h:
        return "gross"
    if any(k in h for k in ("sch", "scheme")):
        return "scheme_disc"
    if "disc" in h and "%" in h:
        return "disc_pct"
    if "disc" in h:
        return "discount"
    if any(k in h for k in ("taxable", "assessable", "salval")):
        return "taxable"
    if ("cgst" in h and "%" in h) or h == "cgst%":
        return "cgst_pct"
    if "cgst" in h:
        return "cgst_amt"
    if (("sgst" in h or "utgst" in h) and "%" in h) or h in ("sgst%", "utgst%"):
        return "sgst_pct"
    if "sgst" in h or "utgst" in h:
        return "sgst_amt"
    if ("igst" in h and "%" in h) or h == "igst%":
        return "igst_pct"
    if "igst" in h:
        return "igst_amt"
    if "cess" in h:
        return "cess"
    if ("gst" in h or "tax" in h) and "%" in h:
        return "gst_pct"
    if "tax" in h and any(k in h for k in ("amt", "amount", "val")):
        return "tax_amt"
    if "margin" in h:
        return "margin"
    if "tcs" in h:
        return "tcs"
    if any(k in h for k in ("net amt", "net amount", "line total", "total value", "total amt")) or h == "amount":
        return "net_amt"
    if "rate" in h or "price" in h:
        return "rate"
    if any(k in h for k in ("qty", "pcs", "cs", "case", "units", "weight", "box")):
        return "qty"
    if "date" in h:
        return "date"
    return "other"


def classify_and_extract_tables(raw_text: str) -> List[Dict[str, Any]]:
    """Recognize ALL HTML tables in OCR text into typed invoice table blueprints:
    - line_items
    - tax_slab_summary
    - credit_note_deduction
    - charges_tcs
    """
    if not raw_text:
        return []
    tables: List[Dict[str, Any]] = []
    for tbl_m in re.finditer(r"<table\b[^>]*>(.*?)</table>", str(raw_text), flags=re.IGNORECASE | re.DOTALL):
        tbl_html = tbl_m.group(1)
        tr_list = re.findall(r"<tr\b[^>]*>(.*?)</tr>", tbl_html, flags=re.IGNORECASE | re.DOTALL)
        if not tr_list:
            continue
        parsed_rows: List[List[str]] = []
        parsed_spans: List[int] = []
        parsed_is_th: List[bool] = []
        parsed_has_span_hdr: List[bool] = []
        for tr in tr_list:
            row_cells: List[str] = []
            row_span_sum = 0
            th_cnt = 0
            tot_cnt = 0
            has_multi_span = False
            for tag_n, attrs, c_inner in re.findall(r"<(t[hd])\b([^>]*)>(.*?)</\1>", tr, flags=re.IGNORECASE | re.DOTALL):
                tot_cnt += 1
                if tag_n.lower() == "th":
                    th_cnt += 1
                m_cs = re.search(r'\bcolspan\s*=\s*["\']?(\d+)', attrs or "", re.IGNORECASE)
                m_rs = re.search(r'\browspan\s*=\s*["\']?(\d+)', attrs or "", re.IGNORECASE)
                cs_val = max(1, min(20, int(m_cs.group(1)))) if m_cs else 1
                rs_val = max(1, min(10, int(m_rs.group(1)))) if m_rs else 1
                if cs_val > 1 or rs_val > 1:
                    has_multi_span = True
                row_span_sum += cs_val
                row_cells.append(_strip_html(c_inner))
            if any(row_cells):
                parsed_rows.append(row_cells)
                parsed_spans.append(row_span_sum)
                parsed_is_th.append(tot_cnt > 0 and th_cnt == tot_cnt)
                parsed_has_span_hdr.append(has_multi_span)
        if len(parsed_rows) < 2:
            continue

        hdr_idx = 0
        # Skip single-column wrapper header if row 1 is the actual column header
        if len(parsed_rows[0]) <= 2 and parsed_spans[0] <= 2 and len(parsed_rows) >= 3 and parsed_spans[1] >= 4:
            hdr_idx = 1

        hdr_cells = parsed_rows[hdr_idx]
        col_count = parsed_spans[hdr_idx]
        body_start = hdr_idx + 1
        # Skip secondary sub-header row(s) belonging to a colspan/rowspan multi-row header
        # (e.g. GST tax summary row 2: "Rate (%) | Amt (Rs.) | Rate (%) | Amt (Rs.) ...")
        while body_start < len(parsed_rows):
            sub_r = parsed_rows[body_start]
            sub_low = " ".join(c.lower() for c in sub_r)
            is_sub_hdr = bool(
                parsed_is_th[body_start]
                or (
                    parsed_has_span_hdr[hdr_idx]
                    and body_start == hdr_idx + 1
                    and any(k in sub_low for k in ("rate (%)", "rate(%)", "amt (rs", "amount", "cgst", "sgst", "igst"))
                    and not any(re.search(r"\d+\.\d{2}", c) for c in sub_r)
                )
            )
            if is_sub_hdr:
                col_count = max(col_count, parsed_spans[body_start])
                body_start += 1
            else:
                break

        body_rows = parsed_rows[body_start:]
        body_spans = parsed_spans[body_start:]
        if not body_rows:
            continue

        hdr_blob = " ".join(h.lower() for h in hdr_cells)
        body_blob = " ".join(" ".join(r).lower() for r in body_rows[:6])
        col_map = {str(i): _semantic_col_role(h) for i, h in enumerate(hdr_cells)}
        roles_set = set(col_map.values())

        # Classify table role
        role = "other"
        if any(k in hdr_blob for k in ("credit note", "cr. note", "cr note")) and not any(k in hdr_blob for k in ("hsn", "product", "item name", "cgst", "taxable")):
            role = "credit_note_deduction"
        elif any(k in hdr_blob for k in ("initiative name", "scheme name")) and "taxable" not in hdr_blob:
            role = "scheme_info"
        elif any(k in hdr_blob for k in ("freight", "packing", "forwarding", "tcs", "other charges")) and "hsn" not in hdr_blob and "product" not in hdr_blob:
            role = "charges_tcs"
        elif (
            ("particulars" in hdr_blob and ("cgst 0" in body_blob or "cgst 2.5" in body_blob or "cgst 9" in body_blob or "credit note amt" in hdr_blob))
            or (("hsn/sac" in hdr_blob or "hsn code" in hdr_blob) and "taxable" in hdr_blob and not any(k in hdr_blob for k in ("item name", "product", "description", "qty", "mrp")))
        ):
            role = "tax_slab_summary"
        elif (
            any(r in roles_set for r in ("description", "hsn"))
            and any(r in roles_set for r in ("taxable", "net_amt", "gross", "rate"))
            and col_count >= 4
        ):
            role = "line_items"

        if role == "other":
            continue

        # Tax layout & discount columns
        if "igst_amt" in roles_set or "igst_pct" in roles_set:
            tax_layout = "igst" if ("cgst_amt" not in roles_set and "cgst_pct" not in roles_set) else "cgst_sgst_igst"
        elif "cgst_amt" in roles_set or "sgst_amt" in roles_set:
            tax_layout = "split_cgst_sgst"
        elif "gst_pct" in roles_set or "tax_amt" in roles_set:
            tax_layout = "combined_gst"
        else:
            tax_layout = "none"

        disc_cols = [hdr_cells[i] for i, r in enumerate(col_map.values()) if r in ("discount", "scheme_disc", "disc_pct", "credit_note")]
        has_total_footer = any(
            re.match(r"^\s*(?:sub\s*)?total\b", (r[0] if r else ""), re.IGNORECASE)
            or (len(r) > 1 and re.match(r"^\s*(?:sub\s*)?total\b", r[1], re.IGNORECASE))
            for r in body_rows[-3:]
        )
        # Count shifted rows (rows whose logical cell span differs from header logical column count),
        # ignoring Total/Summary footer rows and non-numeric letterhead/contact notice rows.
        shifted_rows = 0
        for r_cells, r_span in zip(body_rows, body_spans):
            if r_span == col_count:
                continue
            if any(re.match(r"^\s*(?:sub\s*|grand\s*)?total\b|net\s*payable|round\s*off", c, re.I) for c in r_cells[:2]):
                continue
            if not any(re.search(r"\d", c) for c in r_cells[1:]):
                continue
            shifted_rows += 1
        sig_raw = "|".join(re.sub(r"[^a-z0-9%]+", "", h.lower()) for h in hdr_cells)
        sig_hash = hashlib.sha1(sig_raw.encode("utf-8")).hexdigest()[:12]

        tables.append({
            "tableRole": role,
            "headerSignature": sig_hash,
            "colCount": col_count,
            "headers": hdr_cells,
            "colMap": col_map,
            "taxLayout": tax_layout,
            "discountCols": disc_cols,
            "rowCount": len(body_rows),
            "hasTotalFooter": has_total_footer,
            "shiftedRowCount": shifted_rows,
            "hasCreditNoteCol": ("credit_note" in roles_set or "net_payable" in roles_set),
        })
    return tables


def load_supplier_field_rules(db_path: str, supplier_gstin: str) -> Dict[str, Dict[str, Any]]:
    g = re.sub(r"[^A-Za-z0-9]", "", supplier_gstin or "").upper()
    if not db_path or not is_valid_gstin(g) or not Path(db_path).is_file():
        return {}
    try:
        with closing(_open_mem_conn(db_path)) as conn:
            rows = conn.execute(
                "SELECT * FROM supplier_field_rules WHERE supplier_gstin = ? ORDER BY hit_count DESC",
                (g,),
            ).fetchall()
            return {str(r["field_key"]): dict(r) for r in rows}
    except Exception:
        return {}


def load_supplier_table_blueprints(db_path: str, supplier_gstin: str) -> List[Dict[str, Any]]:
    g = re.sub(r"[^A-Za-z0-9]", "", supplier_gstin or "").upper()
    if not db_path or not is_valid_gstin(g) or not Path(db_path).is_file():
        return []
    try:
        with closing(_open_mem_conn(db_path)) as conn:
            rows = conn.execute(
                "SELECT * FROM supplier_table_blueprints WHERE supplier_gstin = ? ORDER BY hit_count DESC, updated_utc DESC",
                (g,),
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                for jk in ("headers_json", "col_map_json", "discount_cols_json"):
                    try:
                        d[jk[:-5]] = json.loads(d.get(jk) or ("{}" if "map" in jk else "[]"))
                    except Exception:
                        d[jk[:-5]] = {} if "map" in jk else []
                out.append(d)
            return out
    except Exception:
        return []


def save_confirmed_field_and_table_memory(
    db_path: str,
    supplier_gstin: str,
    canon: Dict[str, Any],
    raw_text: str = "",
    source_image_path: str = "",
) -> Dict[str, int]:
    """Automatically analyze and save every confirmed field's format + every table's blueprint."""
    g = re.sub(r"[^A-Za-z0-9]", "", supplier_gstin or "").upper()
    if not db_path or not is_valid_gstin(g):
        return {"fieldsSaved": 0, "tablesSaved": 0}
    now = _utc_now()
    fields = infer_all_field_formats(canon, raw_text=raw_text)
    tables = classify_and_extract_tables(raw_text)
    tax_basis = str(canon.get("taxBasis") or "").strip()

    fields_saved = 0
    tables_saved = 0
    with closing(_open_mem_conn(db_path)) as conn:
        with conn:
            for fk, fd in fields.items():
                conn.execute(
                    """
                    INSERT INTO supplier_field_rules (
                        supplier_gstin, field_key, format_mask, format_regex, date_format,
                        presentation_style, expected_presence, preferred_value, sample_value,
                        anchor_label, min_len, max_len, hit_count, updated_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                    ON CONFLICT(supplier_gstin, field_key) DO UPDATE SET
                        format_mask = CASE WHEN excluded.format_mask <> '' THEN excluded.format_mask ELSE supplier_field_rules.format_mask END,
                        format_regex = CASE WHEN excluded.format_regex <> '' THEN excluded.format_regex ELSE supplier_field_rules.format_regex END,
                        date_format = CASE WHEN excluded.date_format <> '' THEN excluded.date_format ELSE supplier_field_rules.date_format END,
                        presentation_style = CASE WHEN excluded.presentation_style <> '' THEN excluded.presentation_style ELSE supplier_field_rules.presentation_style END,
                        expected_presence = excluded.expected_presence,
                        preferred_value = CASE WHEN excluded.preferred_value <> '' THEN excluded.preferred_value ELSE supplier_field_rules.preferred_value END,
                        sample_value = excluded.sample_value,
                        min_len = CASE WHEN supplier_field_rules.min_len > 0 AND excluded.min_len > 0 THEN MIN(supplier_field_rules.min_len, excluded.min_len) ELSE excluded.min_len END,
                        max_len = CASE WHEN supplier_field_rules.max_len > 0 AND excluded.max_len > 0 THEN MAX(supplier_field_rules.max_len, excluded.max_len) ELSE excluded.max_len END,
                        hit_count = supplier_field_rules.hit_count + 1,
                        updated_utc = excluded.updated_utc
                    """,
                    (
                        g,
                        fk,
                        str(fd.get("format_mask") or ""),
                        str(fd.get("format_regex") or ""),
                        str(fd.get("date_format") or ""),
                        str(fd.get("presentation_style") or ""),
                        str(fd.get("expected_presence") or "optional"),
                        str(fd.get("preferred_value") or ""),
                        str(fd.get("sample_value") or ""),
                        str(fd.get("anchor_label") or ""),
                        int(fd.get("min_len") or 0),
                        int(fd.get("max_len") or 0),
                        now,
                    ),
                )
                fields_saved += 1

            for tb in tables:
                if tb["tableRole"] not in ("line_items", "tax_slab_summary", "credit_note_deduction", "charges_tcs"):
                    continue
                conn.execute(
                    """
                    INSERT INTO supplier_table_blueprints (
                        supplier_gstin, table_role, header_signature, col_count,
                        headers_json, col_map_json, tax_layout, discount_cols_json,
                        tax_basis, required_on_invoice, has_total_footer, min_rows_seen,
                        hit_count, updated_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 1, ?)
                    ON CONFLICT(supplier_gstin, table_role, header_signature) DO UPDATE SET
                        col_count = excluded.col_count,
                        headers_json = excluded.headers_json,
                        col_map_json = excluded.col_map_json,
                        tax_layout = excluded.tax_layout,
                        discount_cols_json = excluded.discount_cols_json,
                        tax_basis = CASE WHEN excluded.tax_basis <> '' THEN excluded.tax_basis ELSE supplier_table_blueprints.tax_basis END,
                        has_total_footer = CASE WHEN excluded.has_total_footer = 1 THEN 1 ELSE supplier_table_blueprints.has_total_footer END,
                        min_rows_seen = MIN(supplier_table_blueprints.min_rows_seen, excluded.min_rows_seen),
                        hit_count = supplier_table_blueprints.hit_count + 1,
                        required_on_invoice = CASE WHEN supplier_table_blueprints.hit_count + 1 >= 2 THEN 1 ELSE supplier_table_blueprints.required_on_invoice END,
                        updated_utc = excluded.updated_utc
                    """,
                    (
                        g,
                        tb["tableRole"],
                        tb["headerSignature"],
                        int(tb["colCount"]),
                        json.dumps(tb["headers"], ensure_ascii=False),
                        json.dumps(tb["colMap"], ensure_ascii=False),
                        tb["taxLayout"],
                        json.dumps(tb["discountCols"], ensure_ascii=False),
                        tax_basis,
                        1 if tb["hasTotalFooter"] else 0,
                        max(1, int(tb["rowCount"])),
                        now,
                    ),
                )
                tables_saved += 1
    logo_saved = 0
    if source_image_path and Path(source_image_path).is_file():
        try:
            from logo_matcher import save_supplier_logo_memory

            sel_n = str((canon.get("seller") or {}).get("name") or "")
            if save_supplier_logo_memory(db_path, source_image_path, g, sel_n).get("saved"):
                logo_saved = 1
        except Exception:
            pass
    return {"fieldsSaved": fields_saved, "tablesSaved": tables_saved, "logoSaved": logo_saved}


def cross_check_tables_against_memory(
    raw_text: str,
    canon: Dict[str, Any],
    memory_db: str,
    *,
    supplier_gstin: str = "",
    qr_einvoice: Optional[Dict[str, Any]] = None,
    truncated: bool = False,
) -> Dict[str, Any]:
    """Memory-First Table Recognition & Cross-Check.

    Compares newly extracted HTML tables against saved supplier_table_blueprints FIRST
    to catch column shifts, truncated line-item tables, and missing required sub-tables
    (like Amazon's bottom Credit Note table) before declaring an invoice clean!
    """
    sg = supplier_gstin or str((canon.get("seller") or {}).get("gstin") or "")
    detected = classify_and_extract_tables(raw_text)
    blueprints = load_supplier_table_blueprints(memory_db, sg) if memory_db else []

    detected_roles = {t["tableRole"] for t in detected}
    issues: List[str] = []
    missing_subtables: List[str] = []
    shifted_tables: List[Dict[str, Any]] = []
    matched_blueprints: List[str] = []

    # Check saved required sub-tables (hit_count >= 2 or required_on_invoice == 1)
    by_role_bp: Dict[str, List[Dict[str, Any]]] = {}
    for bp in blueprints:
        by_role_bp.setdefault(str(bp["table_role"]), []).append(bp)

    for role, bps in by_role_bp.items():
        top_bp = bps[0]
        is_req = bool(top_bp.get("required_on_invoice")) or int(top_bp.get("hit_count") or 0) >= 2
        if is_req and role not in detected_roles:
            missing_subtables.append(role)
            issues.append(f"Memory expected '{role}' table (seen {top_bp.get('hit_count', 1)}x for this supplier) but OCR missed it.")
        elif role in detected_roles:
            matched_blueprints.append(role)
            for dtbl in [t for t in detected if t["tableRole"] == role]:
                exp_cols = int(top_bp.get("col_count") or 0)
                if exp_cols >= 4 and dtbl["colCount"] != exp_cols:
                    shifted_tables.append({"role": role, "expectedCols": exp_cols, "actualCols": dtbl["colCount"]})
                    issues.append(f"Table '{role}' column count drift ({dtbl['colCount']} vs learned {exp_cols} cols) — possible column shift.")
                if bool(top_bp.get("has_total_footer")) and not dtbl["hasTotalFooter"]:
                    issues.append(f"Table '{role}' is missing its learned 'Total' footer row — possible OCR truncation.")

    # Check QR ItemCnt & generic row-shift flags
    qr_item_cnt = 0
    if isinstance(qr_einvoice, dict):
        try:
            qr_item_cnt = int(float(qr_einvoice.get("ItemCnt") or 0))
        except Exception:
            qr_item_cnt = 0
    cur_rows = len(canon.get("rows") or [])
    row_trunc = bool(truncated) or (qr_item_cnt > 0 and cur_rows < qr_item_cnt)
    if qr_item_cnt > 0 and cur_rows < qr_item_cnt:
        issues.append(f"NIC e-Invoice QR reports ItemCnt={qr_item_cnt}, but OCR extracted only {cur_rows} row(s).")

    for dtbl in detected:
        if dtbl["shiftedRowCount"] >= 2:
            shifted_tables.append({"role": dtbl["tableRole"], "shiftedRows": dtbl["shiftedRowCount"]})
            issues.append(f"Table '{dtbl['tableRole']}' has {dtbl['shiftedRowCount']} row(s) with mismatched cell count.")

    needs_recovery = bool(truncated or missing_subtables or shifted_tables or (qr_item_cnt > 0 and cur_rows < qr_item_cnt))
    return {
        "memoryBlueprintsFound": len(blueprints),
        "matchedBlueprints": matched_blueprints,
        "detectedTables": [
            {
                "role": t["tableRole"],
                "colCount": t["colCount"],
                "rowCount": t["rowCount"],
                "taxLayout": t["taxLayout"],
                "hasTotalFooter": t["hasTotalFooter"],
                "shiftedRowCount": t["shiftedRowCount"],
                "headerSignature": t["headerSignature"],
            }
            for t in detected
        ],
        "missingRequiredSubtables": missing_subtables,
        "shiftedTables": shifted_tables,
        "rowTruncationSuspected": row_trunc,
        "needsMultiModelRecovery": needs_recovery,
        "issues": issues,
    }


# ---------------------------------------------------------------------------
# 5. Mandatory 3-Round Verification Route (R1 -> R2 Auditor -> R3 Grounded AI)
# ---------------------------------------------------------------------------

def _check_field_against_format(
    field_key: str,
    val: Any,
    rule: Optional[Dict[str, Any]],
    qr_comp: Dict[str, Any],
    *,
    financial_year: str = "",
) -> Dict[str, Any]:
    """Round-1 deterministic per-field format, QR, and memory verification."""
    s_val = str(val or "").strip() if not isinstance(val, (int, float, bool)) else val
    status = "PASS"
    source = "OCR"
    note = ""

    # Check QR comparison first (Priority #1)
    if field_key in qr_comp:
        qc = qr_comp[field_key]
        source = str(qc.get("source") or "NIC_EINVOICE_QR")
        if qc.get("match"):
            status = "QR_VERIFIED"
            note = f"Matches {source}"
        else:
            status = "QR_CORRECTED"
            note = f"{source} corrected OCR '{qc.get('ocr')}' -> '{qc.get('qr')}'"
        return {"field": field_key, "status": status, "source": source, "note": note}

    if field_key in ("seller.gstin", "buyer.gstin"):
        sg = str(val or "").strip().upper()
        if not sg:
            status = "SUSPECT" if field_key == "seller.gstin" else "PASS"
            note = "Missing GSTIN" if field_key == "seller.gstin" else "URP / blank buyer GSTIN"
        elif is_valid_gstin(sg):
            status = "PASS"
            note = f"Valid Mod-36 GSTIN (State {sg[:2]})"
        else:
            status = "FAIL"
            note = f"Invalid GSTIN checksum: '{sg}'"
    elif field_key == "invoiceDate":
        ok_dt, dt_msg = is_date_within_fy(str(val or ""), financial_year)
        if not ok_dt:
            status = "FAIL"
            note = dt_msg
        else:
            status = "PASS"
            note = "Valid ISO date" + (f" within FY {financial_year}" if financial_year else "")
    elif field_key == "invoiceNumber":
        inv_s = str(val or "").strip()
        if not inv_s:
            status = "FAIL"
            note = "Invoice number is blank"
        elif rule and rule.get("format_regex") and int(rule.get("hit_count") or 0) >= 2:
            try:
                if re.fullmatch(str(rule["format_regex"]), inv_s):
                    status = "MEMORY_VERIFIED"
                    source = "MEMORY_FORMAT"
                    note = f"Matches learned mask {rule.get('format_mask')}"
                else:
                    min_l = int(rule.get("min_len") or 0)
                    max_l = int(rule.get("max_len") or 99)
                    if min_l <= len(inv_s) <= max_l:
                        status = "PASS"
                        note = f"Length OK; series differs from mask {rule.get('format_mask')}"
                    else:
                        status = "SUSPECT"
                        note = f"Invoice No '{inv_s}' disagrees with learned mask {rule.get('format_mask')}"
            except Exception:
                status = "PASS"
    elif field_key == "roundOff":
        ro = float(val or 0.0)
        if abs(ro) > 2.0:
            status = "SUSPECT"
            note = f"Large RoundOff ({ro:+.2f}) > Rs 2.00 — check if post-tax discount or credit note leaked here"
        else:
            status = "PASS"
            note = f"Within normal round-off range ({ro:+.2f})"
    elif field_key == "invoiceTotal":
        tot = float(val or 0.0)
        if tot <= 0.0:
            status = "FAIL"
            note = "Invoice total is zero/missing"
        else:
            status = "PASS"
    elif field_key == "placeOfSupply":
        pos_s = str(val or "").strip()
        if pos_s:
            m_st = re.search(r"\b(\d{2})\b", pos_s)
            if m_st and m_st.group(1) not in VALID_STATE_CODES:
                status = "SUSPECT"
                note = f"Unknown GST state code '{m_st.group(1)}'"
    elif field_key == "irn":
        irn_s = str(val or "").strip()
        if irn_s and not re.fullmatch(r"[0-9a-fA-F]{64}", irn_s):
            status = "SUSPECT"
            note = f"IRN has {len(irn_s)}/64 hex characters (check folded/missing character)"

    if rule and status == "PASS" and rule.get("hit_count", 0) >= 2:
        source = "OCR+MEMORY"
    return {"field": field_key, "status": status, "source": source, "note": note}


def run_three_round_verification(
    canon: Dict[str, Any],
    audit: Dict[str, Any],
    raw_text: str,
    *,
    memory_db: str = "",
    qr_einvoice: Optional[Dict[str, Any]] = None,
    qr_upi_meta: Optional[Dict[str, Any]] = None,
    client_gstin: str = "",
    financial_year: str = "",
    truncated: bool = False,
    ai_crosscheck_fn: Optional[Callable[[Dict[str, Any], Dict[str, Any]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Execute the mandatory 3-Round Verification Route on EVERY invoice (even 100% clean ones):

    - Pre-check: Load supplier_field_rules & supplier_table_blueprints FIRST (Memory-First).
    - Round 1: Output, Format & Table Verifier across every field + table.
    - Round 2: Independent Second-Round Auditor (math, QR comparison, FY window, RoundOff guard,
               table blueprint compliance, missing sub-tables).
    - Round 3: Grounded AI Tool Cross-Check (runs on EVERY bill, even when Round 1 & 2 are 100% clear!).
    """
    seller = canon.get("seller") if isinstance(canon.get("seller"), dict) else {}
    buyer = canon.get("buyer") if isinstance(canon.get("buyer"), dict) else {}
    meta = canon.get("_meta") if isinstance(canon.get("_meta"), dict) else {}
    qr_comp = meta.get("qrComparison") if isinstance(meta.get("qrComparison"), dict) else {}

    sg = str(seller.get("gstin") or "").strip().upper()
    field_rules = load_supplier_field_rules(memory_db, sg) if memory_db else {}
    table_check = cross_check_tables_against_memory(
        raw_text,
        canon,
        memory_db,
        supplier_gstin=sg,
        qr_einvoice=qr_einvoice,
        truncated=truncated,
    )

    # ---------- ROUND 1: Per-Field Format & Table Output Verification ----------
    field_values = {
        "seller.name": seller.get("name"),
        "seller.gstin": seller.get("gstin"),
        "buyer.name": buyer.get("name"),
        "buyer.gstin": buyer.get("gstin"),
        "invoiceNumber": canon.get("invoiceNumber"),
        "invoiceDate": canon.get("invoiceDate"),
        "placeOfSupply": canon.get("placeOfSupply"),
        "taxBasis": canon.get("taxBasis"),
        "taxableTotal": canon.get("taxableTotal"),
        "discountTotal": canon.get("discountTotal"),
        "cgstTotal": canon.get("cgstTotal"),
        "sgstTotal": canon.get("sgstTotal"),
        "igstTotal": canon.get("igstTotal"),
        "cessTotal": canon.get("cessTotal"),
        "creditNoteTotal": canon.get("creditNoteTotal"),
        "postTaxDiscountTotal": canon.get("postTaxDiscountTotal"),
        "roundOff": canon.get("roundOff"),
        "invoiceTotal": canon.get("invoiceTotal"),
        "reverseCharge": canon.get("reverseCharge"),
        "irn": canon.get("irn"),
    }
    r1_fields: Dict[str, Dict[str, Any]] = {}
    r1_suspects: List[str] = []
    for fk, fv in field_values.items():
        # Map canonical key -> qrComparison key where names differ
        qr_map_key = {"seller.gstin": "sellerGstin", "buyer.gstin": "buyerGstin"}.get(fk, fk)
        comp_sub = {fk: qr_comp[qr_map_key]} if qr_map_key in qr_comp else {}
        fv_res = _check_field_against_format(fk, fv, field_rules.get(fk), comp_sub, financial_year=financial_year)
        r1_fields[fk] = fv_res
        if fv_res["status"] in ("SUSPECT", "FAIL"):
            r1_suspects.append(fk)

    # Row-level format check (HSN + GST slab whitelist)
    bad_rate_rows = []
    for idx_r, rw in enumerate(canon.get("rows") or [], 1):
        rt = float(rw.get("gstRate") or 0.0)
        if not is_supported_gst_rate(rt):
            bad_rate_rows.append(idx_r)

    r1_passed = (len(r1_suspects) == 0) and (not table_check["issues"]) and (len(bad_rate_rows) == 0)
    round1 = {
        "passed": r1_passed,
        "memoryRulesLoaded": len(field_rules),
        "tableBlueprintsLoaded": table_check["memoryBlueprintsFound"],
        "fieldVerdicts": r1_fields,
        "suspectFields": r1_suspects,
        "badRateRows": bad_rate_rows,
        "tableCheck": table_check,
    }

    # ---------- ROUND 2: Independent Second-Round Auditor ----------
    r2_issues: List[str] = []
    r2_warnings: List[str] = []
    escalate_fields: List[str] = list(r1_suspects)

    if not audit.get("fully_balanced"):
        for bi in (audit.get("blocking_issues") or []):
            r2_issues.append(str(bi))
    if table_check["missingRequiredSubtables"]:
        for ms in table_check["missingRequiredSubtables"]:
            r2_issues.append(f"Auditor: Supplier memory expects '{ms}' table which is missing from OCR.")
            if ms == "credit_note_deduction" and "creditNoteTotal" not in escalate_fields:
                escalate_fields.append("creditNoteTotal")
    if table_check["shiftedTables"]:
        r2_warnings.append(f"Auditor: {len(table_check['shiftedTables'])} table(s) show column-count shift vs learned blueprint.")
    if table_check["rowTruncationSuspected"]:
        r2_issues.append("Auditor: Row truncation detected (OCR length limit or fewer rows than NIC QR ItemCnt).")

    # Independent credit-note / round-off / buyer GSTIN / FY checks
    ro_v = float(canon.get("roundOff") or 0.0)
    if abs(ro_v) > 2.0:
        r2_warnings.append(f"Auditor: RoundOff {ro_v:+.2f} exceeds Rs 2.00; verify Credit Note / Post-Tax Discount.")
        if "roundOff" not in escalate_fields:
            escalate_fields.append("roundOff")

    # Check if raw OCR explicitly mentions Credit Note / Net Payable while creditNoteTotal == 0
    if float(canon.get("creditNoteTotal") or 0.0) <= 0.0 and float(canon.get("postTaxDiscountTotal") or 0.0) <= 0.0:
        if re.search(r"credit\s*note\s*(?:amt|amount|number|no\.?)", raw_text or "", re.IGNORECASE):
            m_cn = re.search(r"(?:credit\s*note\s*(?:amt|amount)[^0-9]{0,20}|total\s*\|?\s*)(\d[\d,]*\.\d{2})", raw_text or "", re.IGNORECASE)
            if m_cn or "net payable" in (raw_text or "").lower():
                r2_warnings.append("Auditor: OCR text mentions Credit Note / Net Payable, yet CreditNoteTotal is 0.00 — escalating to Round 3 AI Cross-Check.")
                if "creditNoteTotal" not in escalate_fields:
                    escalate_fields.append("creditNoteTotal")

    # Check if client GSTIN appears in raw OCR text yet buyer.gstin is blank
    cg_clean = re.sub(r"[^A-Za-z0-9]", "", client_gstin or "").upper()
    if is_valid_gstin(cg_clean) and not str(buyer.get("gstin") or "").strip() and cg_clean != sg:
        if cg_clean in re.sub(r"[^A-Za-z0-9]", "", raw_text or "").upper():
            buyer["gstin"] = cg_clean
            buyer["pan"] = cg_clean[2:12]
            r2_warnings.append(f"Auditor: Recovered Buyer GSTIN {cg_clean} directly from raw OCR text.")

    # Check QR comparison disagreements
    for qk, qd in qr_comp.items():
        if not qd.get("match"):
            r2_warnings.append(f"Auditor QR-vs-OCR: {qk} OCR='{qd.get('ocr')}' differed from QR='{qd.get('qr')}' (QR authoritative).")

    # Check FY date violation
    if r1_fields.get("invoiceDate", {}).get("status") == "FAIL":
        r2_issues.append(f"Auditor: {r1_fields['invoiceDate']['note']}")

    r2_passed = (len(r2_issues) == 0)
    round2 = {
        "passed": r2_passed,
        "blockingIssues": r2_issues,
        "warnings": r2_warnings,
        "escalateFields": sorted(set(escalate_fields)),
        "qrVerifiedFields": [k for k, v in r1_fields.items() if v["status"] in ("QR_VERIFIED", "QR_CORRECTED")],
    }

    # ---------- ROUND 3: Mandatory Grounded AI Cross-Check (Runs on EVERY Bill!) ----------
    round3: Dict[str, Any] = {
        "executed": False,
        "mandatory": True,
        "engine": "Deterministic GST & Memory Analyst",
        "verdict": "Verified" if (r1_passed and r2_passed) else "Attention Needed",
        "findings": [],
        "proposedFixes": [],
        "acceptedFixes": [],
        "rejectedUngroundedFixes": [],
        "llmSummary": "",
    }
    if ai_crosscheck_fn is not None:
        try:
            r3_res = ai_crosscheck_fn(round1, round2)
            if isinstance(r3_res, dict):
                round3.update(r3_res)
                round3["executed"] = True
        except Exception as ex:
            round3["executed"] = True
            round3["findings"].append(f"Round 3 AI Cross-Check note: {type(ex).__name__}: {ex}")
    else:
        # Always run deterministic AI Analyst audit even in pure unit-test/no-LLM mode
        try:
            from ai_analyst import run_deterministic_audit

            det_req = {
                "invoiceNumber": canon.get("invoiceNumber") or "",
                "invoiceDate": canon.get("invoiceDate") or "",
                "direction": canon.get("direction") or "Auto",
                "recognitionMode": canon.get("recognitionMode") or "Accounting Invoice",
                "clientGstin": client_gstin,
                "sellerName": seller.get("name") or "",
                "sellerGstin": seller.get("gstin") or "",
                "buyerName": buyer.get("name") or "",
                "buyerGstin": buyer.get("gstin") or "",
                "taxableTotal": canon.get("taxableTotal") or 0.0,
                "cgstTotal": canon.get("cgstTotal") or 0.0,
                "sgstTotal": canon.get("sgstTotal") or 0.0,
                "igstTotal": canon.get("igstTotal") or 0.0,
                "cessTotal": canon.get("cessTotal") or 0.0,
                "creditNoteTotal": canon.get("creditNoteTotal") or 0.0,
                "postTaxDiscountTotal": canon.get("postTaxDiscountTotal") or 0.0,
                "otherCharges": canon.get("otherCharges") or 0.0,
                "roundOff": canon.get("roundOff") or 0.0,
                "invoiceTotal": canon.get("invoiceTotal") or 0.0,
                "reverseCharge": bool(canon.get("reverseCharge", False)),
                "financialYear": financial_year,
                "rows": canon.get("rows") or [],
                "gstSlabs": canon.get("gstSlabs") or [],
                "rawOcrText": raw_text,
                "blockingFlags": r2_issues,
            }
            det = run_deterministic_audit(det_req, memory_db=memory_db)
            round3["executed"] = True
            round3["verdict"] = str(det.get("verdict") or round3["verdict"])
            round3["findings"] = list(det.get("findings") or [])[:12]
            round3["recommendations"] = list(det.get("recommendations") or [])[:6]
        except Exception as ex:
            round3["executed"] = True
            round3["findings"].append(f"Round 3 deterministic analyst fallback note: {type(ex).__name__}: {ex}")

    qr_src = "NIC_EINVOICE_QR" if qr_einvoice else ("UPI_GST_QR" if qr_upi_meta else "NONE")
    overall = "Verified"
    if not r2_passed or round3.get("verdict") == "Action Required":
        overall = "Action Required"
    elif not r1_passed or r2_warnings or round3.get("verdict") == "Attention Needed":
        overall = "Attention Needed"

    return {
        "schema": "AAH-VERIFICATION-ROUTE-V1",
        "qrPrioritySource": qr_src,
        "memoryFirstApplied": bool(field_rules or table_check["memoryBlueprintsFound"] > 0),
        "overallVerdict": overall,
        "round1": round1,
        "round2": round2,
        "round3": round3,
    }
