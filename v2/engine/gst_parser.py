from __future__ import annotations

import json
import os
import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple
from bs4 import BeautifulSoup
from gst_math import (
    ADDRESS_HINT_RE,
    BUSINESS_KEYWORD_RE,
    PARTY_NOISE_PREFIX_RE,
    audit_invoice_math,
    clean_party_name_candidate,
    enforce_post_extraction_ground_rules,
    is_supported_gst_rate,
    is_valid_gstin,
    repair_gstin,
    round2,
)

MONTHS = {
    "jan": "01", "feb": "02", "mar": "03", "apr": "04", "may": "05", "jun": "06",
    "jul": "07", "aug": "08", "sep": "09", "sept": "09", "oct": "10", "nov": "11", "dec": "12",
}


def _equal_local_tax_half(taxable: float, gst_rate: float, combined_tax: float = 0.0) -> float:
    """Compute equal per-side CGST/SGST without 1-paisa asymmetry."""
    if taxable > 0.0 and gst_rate > 0.0:
        by_rate = round2(taxable * gst_rate / 200.0)
        if combined_tax <= 0.0 or abs(2.0 * by_rate - combined_tax) <= 0.15:
            return by_rate
    return round2(combined_tax / 2.0) if combined_tax > 0.0 else 0.0


def _normalize_unicode_digits(s: str) -> str:
    if not s or s.isascii():
        return s
    out = []
    for ch in s:
        if not ch.isascii() and ch.isdigit():
            try:
                out.append(str(unicodedata.digit(ch)))
                continue
            except Exception:
                pass
        out.append(ch)
    return "".join(out)


def _fix_indian_or_euro_commas(text: str) -> str:
    """Safely strip Indian (1,20,000.00) and Western (120,000.00) thousands commas without
    corrupting 2-digit lakh groups into decimals, while still fixing isolated European decimal
    commas like '450,50' (single comma followed by exactly 2 digits at token end, no dot)."""
    if "," not in text:
        return text

    def _repl(m: re.Match[str]) -> str:
        tok = m.group(0)
        # Never treat comma as decimal if a dot is already present or there are multiple commas
        # (e.g. Indian 1,20,000 or 2,45,678.50 or 12,34,567.89).
        if "." in tok or tok.count(",") > 1:
            return tok.replace(",", "")
        # Single comma, no dot: treat as European decimal ONLY if exactly 2 digits follow (e.g. 450,50)
        if re.fullmatch(r"[-+]?\d+,\d{2}", tok):
            return tok.replace(",", ".")
        return tok.replace(",", "")

    return re.sub(r"[-+]?\d[\d,]*(?:\.\d+)?", _repl, text)


def clean_num(val: Any) -> float:
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = _normalize_unicode_digits(str(val).strip())
    if not s:
        return 0.0
    neg = False
    if "(-)" in s or s.startswith("-") or s.endswith("-"):
        neg = True
    s = s.replace("₹", "").replace("Rs.", "").replace("Rs", "").replace("INR", "").strip()
    s = re.sub(r"(\d)\s+\.(\d)", r"\1.\2", s)
    # Repair OCR space-decimals like "123 45" or "1,234 50" when the whole cell is one number
    if re.fullmatch(r"[-+]?\d[\d,]*\s+\d{2}", s):
        s = re.sub(r"\s+(\d{2})$", r".\1", s)
    s = _fix_indian_or_euro_commas(s)
    m = re.search(r"[-+]?\d+(?:\.\d+)?", s)
    if not m:
        return 0.0
    num = float(m.group(0))
    if neg and num > 0:
        num = -num
    return num


def parse_nums_in_cell(text: str) -> List[float]:
    if not text:
        return []
    text = _normalize_unicode_digits(text)
    s = re.sub(r"(\d)\s+\.(\d)", r"\1.\2", text)
    s = re.sub(r"(\d+\.\d)\s+(\d)\b", r"\1\2", s)
    s = _fix_indian_or_euro_commas(s)
    return [float(x) for x in re.findall(r"[-+]?\d+(?:\.\d+)?", s)]


_WORD_ONES = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17,
    "eighteen": 18, "nineteen": 19,
}
_WORD_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fourty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_WORD_SCALES = {"hundred": 100, "thousand": 1000, "lakh": 100000, "lakhs": 100000, "lac": 100000, "lacs": 100000, "crore": 10000000, "crores": 10000000}


def _words_to_int(phrase: str) -> Optional[int]:
    toks = re.findall(r"[a-z]+", (phrase or "").lower().replace("-", " "))
    if not toks:
        return None
    total = 0
    cur = 0
    seen = False
    prev_unit: Optional[int] = None
    for tok in toks:
        if tok in ("and", "rs", "rupee", "rupees", "inr", "only", "paise", "paisa"):
            prev_unit = None
            continue
        if tok in _WORD_ONES:
            v = _WORD_ONES[tok]
            if prev_unit is not None and 2 <= prev_unit <= 9 and 1 <= v <= 9:
                # Recover OCR "-ty" suffix drops like "Six Three" -> 63 instead of 6+3=9
                cur += prev_unit * 9 + v
                prev_unit = None
            else:
                cur += v
                prev_unit = v if 2 <= v <= 9 else None
            seen = True
        elif tok in _WORD_TENS:
            cur += _WORD_TENS[tok]
            prev_unit = None
            seen = True
        elif tok == "hundred":
            cur = (cur or 1) * 100
            prev_unit = None
            seen = True
        elif tok in _WORD_SCALES:
            total += (cur or 1) * _WORD_SCALES[tok]
            cur = 0
            prev_unit = None
            seen = True
        else:
            prev_unit = None
            # Unknown noise word breaks cleanly if we already parsed something
            if seen:
                continue
    return (total + cur) if seen else None


def extract_amount_in_words(plain_text: str) -> Optional[float]:
    """Extract grand total from printed Indian Amount-in-Words, skipping Tax-Amount-in-Words lines."""
    if not plain_text:
        return None
    lines = [_strip_md(re.sub(r"\|+", " ", ln)) for ln in plain_text.splitlines()]
    lines = [ln for ln in lines if ln]
    candidates: List[Tuple[int, float]] = []
    for idx, ln in enumerate(lines):
        low = ln.lower()
        prev_low = lines[idx - 1].lower() if idx > 0 else ""
        if "tax amount" in low or ("tax" in low and "in words" in low) or ("tax amount" in prev_low and "in words" in prev_low):
            continue
        phrase = ""
        priority = 0
        if re.search(r"\b(?:rupees|inr|rs\.?)\b", low) and re.search(r"\b(?:only|paise|paisa|hundred|thousand|lakh|lac|crore)\b", low):
            phrase = ln
            if "chargeable" in prev_low or "charged" in prev_low or "chargeable" in low or "charged" in low:
                priority = 2
            elif "rupees" in low or "inr" in low or "rs." in low:
                priority = 1
        elif re.search(r"(?:amount\s+(?:chargeable|charged|in\s+words)|total\s+amount\s+in\s+words)", low) and idx + 1 < len(lines):
            nxt = lines[idx + 1]
            if "tax amount" not in low:
                phrase = nxt
                priority = 2
        if not phrase:
            continue
        m_split = re.split(r"(?:(?:\band\b|&|,)\s+|\brupees?\b\s*(?=(?:[a-z\-]+\s+){1,2}(?:paise|paisa)\b))(?=(?:[a-z\-]+\s+){1,3}(?:paise|paisa)\b)", phrase, maxsplit=1, flags=re.IGNORECASE)
        if len(m_split) == 2:
            main_val = _words_to_int(m_split[0])
            paise_val = _words_to_int(m_split[1])
            if main_val is not None:
                p_num = float(paise_val) if (paise_val is not None and 0 <= paise_val < 100) else 0.0
                val = round2(main_val + p_num / 100.0)
                if val > 0:
                    candidates.append((priority, val))
                    continue
        m_paise = re.search(r"(.+?)(?:\band\b|&|\brupees?\b)\s+([a-z\-\s]+?)\s*(?:paise|paisa)\b", phrase, re.IGNORECASE)
        if m_paise:
            main_val = _words_to_int(m_paise.group(1))
            paise_val = _words_to_int(m_paise.group(2))
            if main_val is not None:
                p_num = float(paise_val) if (paise_val is not None and 0 <= paise_val < 100) else 0.0
                val = round2(main_val + p_num / 100.0)
                if val > 0:
                    candidates.append((priority, val))
                    continue
        main_val = _words_to_int(phrase)
        if main_val is not None and main_val > 0:
            candidates.append((priority, round2(float(main_val))))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def _subset_match_indices(values: List[float], target: float, tol: float = 1.00, available: Optional[List[int]] = None) -> Optional[List[int]]:
    """Find subset of indices whose values sum to target within tolerance."""
    pool = list(available) if available is not None else list(range(len(values)))
    if not pool or target <= 0.0:
        return None
    if len(pool) <= 20:
        best_subset: Optional[List[int]] = None
        best_diff = tol + 1.0

        def dfs(pos: int, cur_sum: float, chosen: List[int]) -> None:
            nonlocal best_subset, best_diff
            diff = abs(cur_sum - target)
            if chosen and diff <= tol and diff < best_diff:
                best_diff = diff
                best_subset = list(chosen)
                if diff <= 0.01:
                    return
            if pos >= len(pool) or cur_sum > target + tol or best_diff <= 0.01:
                return
            idx = pool[pos]
            v = values[idx]
            if cur_sum + v <= target + tol:
                chosen.append(idx)
                dfs(pos + 1, cur_sum + v, chosen)
                chosen.pop()
            dfs(pos + 1, cur_sum, chosen)

        dfs(0, 0.0, [])
        return best_subset
    # Greedy fallback for large invoices (>20 rows)
    pool_sorted = sorted(pool, key=lambda idx: values[idx], reverse=True)
    chosen: List[int] = []
    cur = 0.0
    for idx in pool_sorted:
        if cur + values[idx] <= target + tol:
            chosen.append(idx)
            cur += values[idx]
            if abs(cur - target) <= tol:
                return sorted(chosen)
    return None


def _partition_rows_to_inclusive_slabs(row_totals: List[float], rate_targets: Dict[float, float], tol: float = 1.00) -> Optional[Dict[int, float]]:
    """Partition row indices cleanly into {row_idx: gst_rate} so each slab matches its inclusive target."""
    if not row_totals or not rate_targets:
        return None
    rates_ordered = sorted(rate_targets.keys(), key=lambda r: (0 if r == 0.0 else 1, rate_targets[r]))
    if len(row_totals) <= 18 and len(rates_ordered) <= 5:
        assignment: Dict[int, float] = {}
        remaining = list(range(len(row_totals)))

        def solve(step: int, rem: List[int]) -> bool:
            if step == len(rates_ordered) - 1:
                last_rate = rates_ordered[step]
                s = sum(row_totals[i] for i in rem)
                if abs(s - rate_targets[last_rate]) <= tol:
                    for i in rem:
                        assignment[i] = last_rate
                    return True
                return False
            r_cur = rates_ordered[step]
            tgt = rate_targets[r_cur]
            cand = _subset_match_indices(row_totals, tgt, tol=tol, available=rem)
            if not cand:
                return False
            for i in cand:
                assignment[i] = r_cur
            next_rem = [i for i in rem if i not in cand]
            if solve(step + 1, next_rem):
                return True
            for i in cand:
                assignment.pop(i, None)
            return False

        if solve(0, remaining):
            return assignment
    return None


def normalize_date(raw: Optional[str]) -> str:
    if not raw:
        return ""
    s = raw.strip()
    m = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = re.search(r"(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})", s)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 100:
            y += 1900 if y >= 70 else 2000
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    m = re.search(r"(\d{1,2})[-\s/]([A-Za-z]{3,9})[-\s/](\d{2,4})", s)
    if m:
        d = int(m.group(1))
        mo = MONTHS.get(m.group(2).lower()[:4]) or MONTHS.get(m.group(2).lower()[:3])
        y = int(m.group(3))
        if y < 100:
            y += 1900 if y >= 70 else 2000
        if mo:
            return f"{y:04d}-{mo}-{d:02d}"
    return s


def find_gstins_in_text(text: str, extra_candidates: List[str] | None = None) -> List[str]:
    if not text:
        return []
    valid_extras = [re.sub(r"[^A-Za-z0-9]", "", x).upper() for x in (extra_candidates or []) if x and is_valid_gstin(x)]
    upper_text = text.upper()
    pan_hints = re.findall(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b", upper_text)
    compressed_gst_lines: List[str] = []
    slash_gst_lines: List[str] = []
    upper_lines = upper_text.splitlines()
    for li, ln in enumerate(upper_lines):
        if "PAN" in ln:
            comp_pan = re.sub(r"(?<=[A-Z0-9])\s+(?=[A-Z0-9])", "", ln)
            for p in re.findall(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b", comp_pan):
                if p not in pan_hints:
                    pan_hints.append(p)
        prev_has_gst = li > 0 and "GST" in upper_lines[li - 1]
        has_spaced_gst_shape = bool(re.search(r"\b[0-9OQD]{2}[A-Z]{2,5}\s+[A-Z0-9]{4,}[Z2S7][0-9A-Z]\b", ln))
        if "GST" in ln or prev_has_gst or has_spaced_gst_shape:
            comp_ln = re.sub(r"(?<=[A-Z0-9])\s+(?=[A-Z0-9])", "", ln)
            # Separate glued label prefixes like "GSTN29AAFCA9197E1Z9" or "GSTIN29..." so \b matches the 15-char GSTIN
            comp_ln = re.sub(r"GST(?:IN|N)?(?=[0-9OQD]{2}[A-Z])", "GSTIN ", comp_ln)
            compressed_gst_lines.append(comp_ln)
            slash_gst_lines.append(ln)
    for ex in valid_extras:
        if len(ex) == 15 and ex[2:12] not in pan_hints:
            pan_hints.append(ex[2:12])
    raw_cands = re.findall(r"\b[0-9OQD]{2}[A-Z0-9]{10}[0-9A-Z][Z2S7][0-9A-Z]\b", upper_text)
    if compressed_gst_lines:
        raw_cands.extend(re.findall(r"\b[0-9OQD]{2}[A-Z0-9]{10}[0-9A-Z][Z2S7][0-9A-Z]\b", "\n".join(compressed_gst_lines)))
    # Recover 15-char GSTINs with 1 OCR punctuation glyph (e.g. 29ABZPB5530/1ZE) when backed by PAN/extra hints
    if slash_gst_lines and (pan_hints or valid_extras):
        for s_tok in re.findall(r"\b[0-9OQD]{2}[A-Z0-9/\\|!]{10}[0-9A-Z/\\|!][Z2S7][0-9A-Z]\b", "\n".join(slash_gst_lines)):
            if "/" not in s_tok and "\\" not in s_tok and "|" not in s_tok and "!" not in s_tok:
                continue
            for p in pan_hints:
                cand_from_pan = f"{s_tok[:2]}{p}{s_tok[12:]}"
                if re.fullmatch(r"[0-9OQD]{2}[A-Z0-9]{13}", cand_from_pan) and sum(1 for a, b in zip(s_tok, cand_from_pan) if a == b) >= 13:
                    raw_cands.append(cand_from_pan)
                    break
    # Also catch 16-char OCR insertion artifacts near valid PAN hints (or near known client GSTIN PAN core)
    for c16 in re.findall(r"\b[0-9OQD]{2}[A-Z0-9]{14}\b", text.upper()):
        norm16 = re.sub(r"[^A-Z0-9]", "", c16)
        matched_c16_extra = False
        for ex in valid_extras:
            if norm16[:2] == ex[:2] and (ex[4:11] in norm16 or ex[5:12] in norm16):
                raw_cands.append(ex)
                matched_c16_extra = True
                break
        if matched_c16_extra:
            continue
        for drop_idx in range(2, 12):
            c15 = norm16[:drop_idx] + norm16[drop_idx + 1:]
            if any(sum(1 for a, b in zip(c15[2:12], p) if a == b) >= 8 for p in pan_hints):
                raw_cands.append(c15)
                break
    # Also catch 14-char OCR backslash/dropped-char GSTINs (e.g. _strip_md("29AA\\PD6045L2ZD") -> "29AAPD6045L2ZD" with PAN "AAKPD6045L")
    for c14 in re.findall(r"\b[0-9OQD]{2}[A-Z0-9]{12}\b", text.upper()):
        norm14 = re.sub(r"[^A-Z0-9]", "", c14)
        for p in pan_hints:
            if norm14[2:4] == p[:2] and p[3:] in norm14[2:11]:
                cand15 = f"{norm14[:2]}{p}{norm14[11:]}"
                if len(cand15) == 15:
                    raw_cands.append(cand15)
                    break
    valid_list: List[str] = []
    seen = set()
    for c in raw_cands:
        norm_c = re.sub(r"[^A-Za-z0-9]", "", c).upper()
        matched_extra = ""
        for ex in valid_extras:
            if len(norm_c) == 15 and sum(1 for a, b in zip(norm_c, ex) if a == b) >= 12:
                matched_extra = ex
                break
        if matched_extra:
            key = matched_extra
        else:
            fixed, ok, reason = repair_gstin(c, pan_hints=pan_hints)
            # Prefer entity digit '1' over OCR 'J'/'I' if valid check char matches printed last char
            if len(norm_c) == 15 and pan_hints and norm_c[12] in ("J", "I", "L", "T") and norm_c[13] in ("Z", "2", "7", "S"):
                for p in pan_hints:
                    if sum(1 for a, b in zip(norm_c[2:12], p) if a == b) >= 8:
                        cand_e1 = f"{norm_c[:2]}{p}1Z{norm_c[14]}"
                        f1, ok1, _ = repair_gstin(cand_e1, pan_hints=[p])
                        if ok1:
                            fixed, ok = f1, True
                            break
            if not ok and len(norm_c) == 15 and pan_hints:
                for p in pan_hints:
                    if sum(1 for a, b in zip(norm_c[2:12], p) if a == b) >= 8:
                        for ent in "123456789ABCDEF":
                            cand_ent = f"{norm_c[:2]}{p}{ent}Z{norm_c[14]}"
                            f2, ok2, _ = repair_gstin(cand_ent, pan_hints=[p])
                            if ok2:
                                fixed, ok = f2, True
                                break
                        if ok:
                            break
            if not ok and reason == "not_gstin_pattern":
                continue
            key = fixed if ok else c
        if key not in seen:
            seen.add(key)
            valid_list.append(key)
    return valid_list


def extract_json_object(text: str) -> Optional[Dict[str, Any]]:
    if not text:
        return None
    s = text.strip()
    s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*```$", "", s)
    start = s.find("{")
    end = s.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    candidate = s[start:end + 1]
    for attempt in (candidate, re.sub(r",\s*([}\]])", r"\1", candidate)):
        try:
            obj = json.loads(attempt)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return None


def _expand_br_stacked_row(raw_cells: List[str], has_th: bool) -> Optional[List[List[str]]]:
    """Expand a single <tr> whose cells stack K items separated by <br>/newlines."""
    if has_th or len(raw_cells) < 3:
        return None
    split_cells: List[List[str]] = [
        [" ".join(part.split()) for part in c.splitlines() if part.strip()]
        for c in raw_cells
    ]
    num_lengths: List[int] = []
    for lines in split_cells:
        if len(lines) >= 2 and sum(1 for ln in lines if re.search(r"\d", ln)) >= 2:
            num_lengths.append(len(lines))
    if len(num_lengths) < 2:
        return None
    k = max(set(num_lengths), key=num_lengths.count)
    if k < 2 or k > 60 or num_lengths.count(k) < 2:
        return None

    out_rows: List[List[str]] = []
    for idx in range(k):
        row_i: List[str] = []
        for c_idx, lines in enumerate(split_cells):
            if not lines:
                row_i.append("")
            elif len(lines) == k:
                row_i.append(lines[idx])
            elif len(lines) == 1:
                row_i.append(lines[0] if idx == 0 else "")
            elif len(lines) > k:
                # Extra lines in text/description columns -> keep paired slice and append leftovers on last row
                if idx < k - 1:
                    row_i.append(lines[idx])
                else:
                    row_i.append(" ".join(lines[idx:]))
            else:
                row_i.append(lines[idx] if idx < len(lines) else "")
        if any(row_i):
            out_rows.append(row_i)
    return out_rows if len(out_rows) >= 2 else None


def _html_tables_to_matrices(html_text: str) -> List[List[List[str]]]:
    # Pre-sanitize truncated LightOnOCR closing tags (e.g. "</td</table>" or "<td</td</table>")
    html_text = re.sub(r"<td\s*</t[dh]\s*</table>", "<td></td></tr></table>", html_text or "", flags=re.IGNORECASE)
    html_text = re.sub(r"</t[dh]\s*</table>", "</td></tr></table>", html_text, flags=re.IGNORECASE)
    soup = BeautifulSoup(html_text, "lxml")
    tables = []
    for tbl in soup.find_all("table"):
        rows_mat = []
        occupied: Dict[Tuple[int, int], str] = {}
        r_idx = 0
        for tr in tbl.find_all("tr"):
            cells: List[str] = []
            raw_cells: List[str] = []
            has_th = False
            tr_cells = tr.find_all(["th", "td"])
            has_rowspan_pending = any(ri == r_idx for (ri, _) in occupied)
            c_idx = 0
            for cell in tr_cells:
                while (r_idx, c_idx) in occupied:
                    cells.append(occupied.pop((r_idx, c_idx)))
                    raw_cells.append("")
                    c_idx += 1
                if cell.name == "th":
                    has_th = True
                raw_txt = cell.get_text("\n", strip=True)
                txt = " ".join(raw_txt.split())
                colspan = max(1, int(cell.get("colspan") or 1))
                rowspan = max(1, int(cell.get("rowspan") or 1))
                cells.append(txt)
                raw_cells.append(raw_txt)
                if rowspan > 1:
                    for dr in range(1, rowspan):
                        for dc in range(colspan):
                            occupied[(r_idx + dr, c_idx + dc)] = ""
                for _ in range(colspan - 1):
                    cells.append("")
                    raw_cells.append("")
                c_idx += colspan
            while (r_idx, c_idx) in occupied:
                cells.append(occupied.pop((r_idx, c_idx)))
                raw_cells.append("")
                c_idx += 1
            expanded = None if has_rowspan_pending else _expand_br_stacked_row(raw_cells, has_th)
            if expanded:
                rows_mat.extend(expanded)
                r_idx += len(expanded)
            elif any(cells):
                rows_mat.append(cells)
                r_idx += 1
            else:
                r_idx += 1
        if rows_mat:
            tables.append(rows_mat)
    return tables


def _markdown_tables_to_matrices(text: str) -> List[List[List[str]]]:
    tables = []
    cur = []
    pending_th_hdr: List[str] = []
    for line in text.splitlines():
        s = line.strip()
        if "<th>" in s.lower() and "|" not in s:
            m = re.search(r"<th>(.*?)</th>", s, re.IGNORECASE)
            if m:
                pending_th_hdr.append(m.group(1).strip())
            continue
        if "<th>" in s.lower() and "|" in s:
            part = re.sub(r"</?th>", " | ", s, flags=re.IGNORECASE)
            parts = [p.strip() for p in part.split("|") if p.strip()]
            pending_th_hdr.extend(parts)
            continue
        if s.startswith("|") and s.endswith("|") and s.count("|") >= 3:
            if re.match(r"^\|[\s:\-|]+\|$", s):
                if not cur and pending_th_hdr:
                    cur.append(list(pending_th_hdr))
                    pending_th_hdr.clear()
                continue
            parts = [" ".join(c.strip().split()) for c in s.strip("|").split("|")]
            cur.append(parts)
        else:
            if len(cur) >= 2:
                tables.append(cur)
            cur = []
            if s and "<" not in s:
                pending_th_hdr.clear()
    if len(cur) >= 2:
        tables.append(cur)
    return tables


def _otsl_tables_to_matrices(text: str) -> List[List[List[str]]]:
    if "<fcel>" not in text and "<nl>" not in text:
        return []
    tables: List[List[List[str]]] = []
    cur_rows: List[List[str]] = []
    for raw_line in text.split("<nl>"):
        if "<fcel>" not in raw_line and "<ecel>" not in raw_line:
            if len(cur_rows) >= 2:
                tables.append(cur_rows)
            cur_rows = []
            continue
        first_idx = min(
            [i for i in (raw_line.find("<fcel>"), raw_line.find("<ecel>"), raw_line.find("<lcel>"), raw_line.find("<ucel>"), raw_line.find("<xcel>")) if i != -1],
            default=-1,
        )
        if first_idx > 0:
            prose = raw_line[:first_idx].strip()
            if prose and len(cur_rows) >= 2:
                tables.append(cur_rows)
                cur_rows = []
            raw_line = raw_line[first_idx:]
        tokens = re.split(r"(<fcel>|<ecel>|<lcel>|<ucel>|<xcel>)", raw_line)
        cells: List[str] = []
        i = 1
        while i < len(tokens):
            tag = tokens[i]
            val = " ".join((tokens[i + 1] if i + 1 < len(tokens) else "").split())
            cells.append(val if tag == "<fcel>" else "")
            i += 2
        if any(cells):
            cur_rows.append(cells)
    if len(cur_rows) >= 2:
        tables.append(cur_rows)
    return tables


def _is_item_table_header(header_row: List[str]) -> bool:
    joined = " ".join(header_row).lower()
    non_empty_cells = [c.strip().lower() for c in header_row if (c or "").strip()]
    has_desc = any(k in joined for k in ("product", "item", "description", "particulars", "goods", "service"))
    has_hsn = "hsn" in joined or "sac" in joined or bool(re.search(r"(?:^|\s)hs[n\\/|]?(?:\s|$)", joined))
    has_qty_or_rate = any(k in joined for k in ("qty", "units", "pcs", "box", "rate", "quantity", "shipped", "taxable", "salval", "sal val", "amount"))
    has_real_item_cols = any(
        k in joined for k in ("qty", "quantity", "pcs", "units", "rate", "mrp", "price", "taxable", "salval", "sal val", "assessable", "uom")
    )
    is_tax_summary = (
        "cgst 2.5" in joined
        or ("taxable value" in joined and "central gst" in joined)
        or (
            any(k in joined for k in ("cable value", "axable value", "taxble value"))
            and any(k in joined for k in ("cgst", "sgst", "utgst", "total tax"))
            and not any(k in joined for k in ("qty", "quantity", "mrp", "sku", "pack", "product", "item"))
        )
        or (
            has_hsn
            and "taxable" in joined
            and not has_desc
            and not any(k in joined for k in ("rate", "mrp", "sku", "pack", "price"))
            and (
                not any(k in joined for k in ("qty", "quantity", "units", "pcs"))
                or any(k in joined for k in ("cgst", "sgst", "utgst", "igst"))
            )
        )
        or ("cgst %" in joined and "cgst amount" in joined and not has_real_item_cols)
        or ("class" in joined and "total gst" in joined)
        or (
            sum(1 for k in ("cgst", "sgst", "utgst", "igst", "cess", "total tax") if k in joined) >= 3
            and not has_desc
            and not any(k in joined for k in ("qty", "quantity", "mrp", "pcs", "sku", "pack", "unit", "goods", "item name", "particulars"))
        )
    )
    is_scheme_table = (
        "initiative name" in joined
        or "credit note number" in joined
        or (
            "item" in joined
            and "amount" in joined
            and not has_hsn
            and not has_real_item_cols
            and len(non_empty_cells) <= 3
        )
    )
    if is_scheme_table or is_tax_summary:
        return False
    return (has_hsn and (has_desc or has_qty_or_rate)) or (has_desc and has_qty_or_rate)


def _is_tax_summary_table(rows_mat: List[List[str]]) -> bool:
    joined_hdr_raw = " ".join(" ".join(r) for r in rows_mat[:2]).lower()
    joined_raw = " ".join(" ".join(r) for r in rows_mat[:3]).lower()
    joined_hdr = re.sub(r"\bno\.?\s*of\s*items?(?:\s+sold)?\b", " ", joined_hdr_raw)
    joined = re.sub(r"\bno\.?\s*of\s*items?(?:\s+sold)?\b", " ", joined_raw)
    if (
        ("taxable" in joined or "taxa." in joined)
        and ("cgst/ igst" in joined or "cgst/igst" in joined or "tot cgst" in joined or "cgst" in joined or "sgst" in joined)
        and not any(re.search(rf"\b{k}\b", joined) for k in ("product", "item", "qty", "quantity", "pcs", "hsn", "description", "rate", "mrp", "sku", "pack"))
    ):
        return True
    if ("hsn" in joined_hdr or "sac" in joined_hdr) and "taxable" in joined_hdr and not any(
        re.search(rf"\b{k}\b", joined_hdr) for k in ("product", "item", "description", "particulars", "goods", "service", "mrp", "sku", "pack", "price")
    ):
        has_qty_hdr = any(k in joined_hdr for k in ("qty", "quantity", "pcs", "units"))
        if ("rate" not in joined_hdr and (not has_qty_hdr or any(k in joined_hdr for k in ("cgst", "sgst", "igst", "utgst")))) or (
            not has_qty_hdr and any(k in joined_hdr for k in ("central gst", "state gst", "cgst", "sgst", "igst", "total tax"))
        ):
            return True
    if "hsn" in joined_hdr and ("central gst" in joined_hdr or "taxable value" in joined_hdr) and "rate" in joined_hdr and not any(k in joined_hdr for k in ("qty", "quantity", "sku", "mrp", "gross")):
        return True
    if "cgst %" in joined_hdr and "cgst amount" in joined_hdr and not any(k in joined_hdr for k in ("qty", "quantity", "rate", "mrp", "price", "taxable", "salval", "assessable", "pcs", "units")):
        return True
    if "particulars" in joined and (
        "cgst 2.5" in joined
        or "cgst 0." in joined
        or "cost 2" in joined
        or "cost 9" in joined
        or "cost 0" in joined
        or "scst " in joined
        or "net payable" in joined
        or ("taxable amt" in joined and "gross amt" in joined)
    ):
        return True
    if ("gst%" in joined and ("taxable rs" in joined or "sale val" in joined)) or ("class" in joined and "total gst" in joined and ("taxable" in joined or "sgst" in joined or "cgst" in joined)):
        return True
    if (
        ("taxable" in joined_hdr or "taxa." in joined_hdr or "cable value" in joined_hdr or "axable value" in joined_hdr or "taxble value" in joined_hdr)
        and any(k in joined_hdr for k in ("cgst", "sgst", "utgst", "igst", "total tax"))
        and not any(re.search(rf"\b{k}\b", joined_hdr) for k in ("product", "item", "description", "particulars", "goods", "service", "qty", "quantity", "pcs", "units", "mrp", "sku", "pack"))
    ):
        return True
    # Pre-printed letterhead logo (e.g. METRO) may cover 'HSN Code/SAC' & 'Taxable Value' on Page 2,
    # leaving 'CGST | SGST / UTGST | IGST | Cess | Total Tax Value' without item columns.
    if (
        sum(1 for k in ("cgst", "sgst", "utgst", "igst", "cess", "total tax") if k in joined_hdr) >= 3
        and not any(re.search(rf"\b{k}\b", joined_hdr) for k in ("product", "item", "description", "particulars", "goods", "service", "qty", "quantity", "pcs", "units", "mrp", "sku", "pack"))
    ):
        return True
    if rows_mat and max((len(r) for r in rows_mat), default=0) <= 3:
        all_txt = " ".join(" ".join(r) for r in rows_mat).lower()
        has_sub = any(k in all_txt for k in ("sub total", "subtotal", "taxable", "grand total", "net amt", "net payable"))
        has_tax_lbl = any(re.search(rf"\b{k}\b", all_txt) for k in ("cgst", "sgst", "utgst", "igst"))
        has_item_hdr = any(re.search(rf"\b{k}\b", joined_hdr) for k in ("product", "item", "description", "particulars", "goods", "qty", "quantity", "hsn", "sac", "mrp"))
        if has_sub and has_tax_lbl and not has_item_hdr:
            return True
    return False


def _try_parse_dual_stacked_itc_table(mat_norm: List[List[str]], data_start: int) -> Optional[List[Dict[str, Any]]]:
    hdr_joined = " ".join(c.lower() for c in mat_norm[0])
    hdr_two_rows = " ".join(c.lower() for r in mat_norm[:2] for c in r)
    h0 = [c.lower() for c in mat_norm[0]]

    # Vertical-stacked ITC table where right-hand column headers/values wrap across 5-8 continuation rows per item.
    is_vertical_stacked_itc = (
        len(h0) <= 9
        and "item name" in hdr_joined
        and ("uom taxable amt" in hdr_joined or "taxable amt" in hdr_joined)
        and "rate cgst amt" in hdr_joined
        and len(mat_norm) > 2
        and all(not c.strip() for c in mat_norm[1][:-1])
        and any(k in mat_norm[1][-1].lower() for k in ("sgst", "grossamt", "free", "disc"))
    )
    if is_vertical_stacked_itc:
        out_v: List[Dict[str, Any]] = []
        k = 1
        while k < len(mat_norm) and all(not c.strip() for c in mat_norm[k][:-1]) and not re.search(r"\d", mat_norm[k][-1]):
            k += 1
        i = k
        while i < len(mat_norm):
            r = mat_norm[i]
            if len(r) >= 7 and re.fullmatch(r"\d{1,3}\.?", r[0].strip()):
                cont: List[str] = []
                j = i + 1
                while j < len(mat_norm) and len(mat_norm[j]) >= 7 and all(not c.strip() for c in mat_norm[j][:5]):
                    cont.append(mat_norm[j][-1].strip())
                    j += 1
                desc_cell = r[1].strip()
                hsn_m = re.search(r"\b(\d{6,8})\b", desc_cell)
                hsn = hsn_m.group(1) if hsn_m else ""
                desc = re.sub(r"\|\s*\d+(?:\.\d+)?\s*[A-Za-z]+\b", "", desc_cell)
                desc = re.sub(r"\b\d{6,8}\b", "", desc).strip(" |")

                unit_cell = r[3].strip()
                u_nums = parse_nums_in_cell(unit_cell)
                taxable = round2(u_nums[-1]) if u_nums else 0.0
                unit = re.sub(r"\s+\d[\d,]*\.?\d*\s*$", "", unit_cell).strip()

                mrp_cg = parse_nums_in_cell(r[4])
                cg_pct = mrp_cg[-1] if len(mrp_cg) >= 2 else 0.0
                rt_cg = parse_nums_in_cell(r[5])
                rate_price = rt_cg[0] if rt_cg else 0.0
                cgst = round2(rt_cg[-1]) if len(rt_cg) >= 2 else 0.0

                q_nums = parse_nums_in_cell(r[6])
                qty = round2(q_nums[0]) if q_nums else 0.0
                cont_nums = [parse_nums_in_cell(c) for c in cont]
                lt = round2(cont_nums[-1][-1]) if (cont_nums and cont_nums[-1]) else 0.0
                tot_tax = round2(cont_nums[-2][-1]) if (len(cont_nums) >= 2 and cont_nums[-2]) else 0.0

                gst_rate = round2(cg_pct * 2.0) if is_supported_gst_rate(cg_pct * 2.0) else (
                    round2(tot_tax / taxable * 100.0) if (taxable > 0 and tot_tax > 0) else 0.0
                )
                if cgst == 0.0 and tot_tax > 0:
                    half = _equal_local_tax_half(taxable, gst_rate, tot_tax)
                    cgst = half
                    sgst = half
                elif len(cont_nums) >= 2 and cont_nums[0] and len(cont_nums[0]) == 2 and abs(cont_nums[0][1] - cgst) <= 0.15:
                    sgst = round2(cont_nums[0][1])
                else:
                    sgst = cgst

                gross_cand = q_nums[1] if len(q_nums) >= 2 else (
                    cont_nums[0][0] if (len(cont_nums) >= 6 and cont_nums[0] and cont_nums[0][0] > taxable * 0.9) else 0.0
                )
                disc = round2(max(0.0, gross_cand - taxable)) if gross_cand > taxable else 0.0
                if len(cont_nums) >= 5:
                    for cand_idx in range(len(cont_nums) - 2):
                        c_ns = cont_nums[cand_idx]
                        if c_ns and abs(c_ns[-1] - disc) <= 0.05 and c_ns[-1] > 0:
                            disc = round2(c_ns[-1])
                            break
                if lt == 0.0 and taxable > 0:
                    lt = round2(taxable + cgst + sgst)
                out_v.append({
                    "description": desc,
                    "hsnSac": hsn,
                    "quantity": round2(qty),
                    "unit": unit,
                    "rate": round2(rate_price),
                    "discount": round2(disc),
                    "taxable": round2(taxable),
                    "gstRate": round2(gst_rate),
                    "cgst": round2(cgst),
                    "sgst": round2(sgst),
                    "igst": 0.0,
                    "cess": 0.0,
                    "lineTotal": round2(lt),
                })
                i = j
            else:
                i += 1
        return out_v or None

    is_single_merged_hdr = "uom taxable amt" in hdr_joined or ("rate cgst amt" in hdr_joined and "grossamt" in hdr_joined)
    is_two_row_split_hdr = "grossamt" in hdr_two_rows and "tot.tax" in hdr_two_rows and "taxable amt" in hdr_two_rows and "cgst" in hdr_two_rows
    if not (is_single_merged_hdr or is_two_row_split_hdr):
        return None

    h1 = [c.lower() for c in mat_norm[1]] if is_two_row_split_hdr and len(mat_norm) > 1 else []
    desc_col = next((idx for idx, c in enumerate(h0) if "item name" in c), 1)
    uom_col = next((idx for idx, c in enumerate(h0) if "uom" in c), 2 if is_two_row_split_hdr else 3)
    rate_col = next((idx for idx, c in enumerate(h0) if "rate" in c), 4 if is_two_row_split_hdr else 5)
    qty_col = next((idx for idx, c in enumerate(h0) if c.strip() == "qty"), 5 if is_two_row_split_hdr else 6)
    gross_col = next((idx for idx, c in enumerate(h0) if "grossamt" in c), 6 if is_two_row_split_hdr else 7)
    disc_cols = [idx for idx, c in enumerate(h0) if "disc.amt" in c or "other disc" in c] or ([9, 10] if is_two_row_split_hdr else [10, 11])
    tax_col = next((idx for idx, c in enumerate(h0) if "tot.tax" in c), 11 if is_two_row_split_hdr else 12)
    amt_col = next((idx for idx, c in enumerate(h0) if "amount" in c), len(h0) - 1)

    r2_tx_col = next((idx for idx, c in enumerate(h1) if "taxable" in c), -1)
    r2_cgp_col = next((idx for idx, c in enumerate(h1) if "cgst" in c and "%" in c), -1)
    r2_cga_col = next((idx for idx, c in enumerate(h1) if "cgst" in c and "amt" in c), -1)
    r2_sgp_col = next((idx for idx, c in enumerate(h1) if "sgst" in c and "%" in c), -1)
    r2_sga_col = next((idx for idx, c in enumerate(h1) if "sgst" in c and "amt" in c), -1)

    out: List[Dict[str, Any]] = []
    i = data_start
    while i < len(mat_norm):
        r1 = mat_norm[i]
        r2 = mat_norm[i + 1] if i + 1 < len(mat_norm) else []
        r2_hsn = r2[1].strip() if len(r2) > 1 and re.fullmatch(r"\d{4,8}", r2[1].strip()) else ""
        is_paired = len(r1) >= 12 and len(r2) >= 8 and not r2[0].strip() and (not r2[1].strip() or bool(r2_hsn))
        r2_mid_has_nums = is_paired and any(re.search(r"\d", str(r2[ci] or "")) for ci in range(3, max(3, len(r2) - 1)))
        if not re.search(r"\b\d{4,8}\b", " ".join(r1)) and not r2_hsn and not clean_num(r1[-1] if r1 else 0):
            i += 1
            continue
        desc_cell = r1[desc_col].strip() if desc_col < len(r1) else ""
        hsn_m = re.search(r"\b(\d{6,8})\b", desc_cell)
        hsn = hsn_m.group(1) if hsn_m else r2_hsn
        desc = re.sub(r"\|\s*\d+(?:\.\d+)?\s*[A-Za-z]+\b", "", desc_cell)
        desc = re.sub(r"\b\d{6,8}\b", "", desc).strip(" |")
        unit_cell = r1[uom_col].strip() if uom_col < len(r1) else ""
        u_nums = parse_nums_in_cell(unit_cell)
        unit = re.sub(r"\s+\d[\d,]*\.?\d*\s*$", "", unit_cell).strip()
        rate_nums = parse_nums_in_cell(r1[rate_col]) if rate_col < len(r1) else []
        rate_price = rate_nums[0] if rate_nums else 0.0
        q_nums = parse_nums_in_cell(r1[qty_col]) if qty_col < len(r1) else []
        qty = q_nums[0] if q_nums else 0.0
        gross_nums = parse_nums_in_cell(r1[gross_col]) if gross_col < len(r1) else []
        gross = gross_nums[0] if gross_nums else 0.0
        disc_nums = [parse_nums_in_cell(r1[c]) for c in disc_cols if c < len(r1)]
        disc = round2(sum((ns[-1] if ns else 0.0) for ns in disc_nums))
        tot_tax = clean_num(r1[tax_col]) if tax_col < len(r1) else 0.0
        lt = clean_num(r1[amt_col]) if amt_col < len(r1) else 0.0
        explicit_zero_rate = False
        if is_paired and not is_two_row_split_hdr and not r2_mid_has_nums:
            # 2-line stacked ITC row where r1 packs columns and r2 holds only J<wt> in col 2 and lineTotal in last col
            taxable = round2(u_nums[-1]) if u_nums else (round2(gross - disc) if gross > 0 else 0.0)
            mrp_cg = parse_nums_in_cell(r1[uom_col + 1]) if (uom_col + 1) < len(r1) else []
            cg_pct = mrp_cg[-1] if len(mrp_cg) >= 2 else 0.0
            cgst = round2(rate_nums[-1]) if len(rate_nums) >= 2 else 0.0
            sg_pct = gross_nums[-1] if len(gross_nums) >= 2 else cg_pct
            free_sg_col = qty_col + 2 if (qty_col + 2) < len(r1) else 8
            sg_nums = parse_nums_in_cell(r1[free_sg_col]) if free_sg_col < len(r1) else []
            sgst = round2(sg_nums[-1]) if len(sg_nums) >= 2 else (round2(tot_tax - cgst) if tot_tax > cgst else cgst)
            gst_rate = round2(cg_pct + sg_pct)
            if gst_rate == 0.0 and tot_tax == 0.0 and len(mrp_cg) >= 2:
                explicit_zero_rate = True
            r2_lt = clean_num(r2[-1]) if r2 else 0.0
            if r2_lt > 0:
                lt = r2_lt
            elif lt == 0.0 and taxable > 0:
                lt = round2(taxable + tot_tax)
            i += 2
        elif is_paired:
            if is_two_row_split_hdr and r2_tx_col >= 0 and r2_cga_col >= 0 and r2_sga_col >= 0:
                taxable = clean_num(r2[r2_tx_col]) if r2_tx_col < len(r2) else 0.0
                cg_pct = clean_num(r2[r2_cgp_col]) if 0 <= r2_cgp_col < len(r2) else 0.0
                cgst = clean_num(r2[r2_cga_col]) if r2_cga_col < len(r2) else 0.0
                sg_pct = clean_num(r2[r2_sgp_col]) if 0 <= r2_sgp_col < len(r2) else 0.0
                sgst = clean_num(r2[r2_sga_col]) if r2_sga_col < len(r2) else 0.0
            else:
                taxable = clean_num(r2[3]) if len(r2) > 3 else 0.0
                cg_pct = clean_num(r2[4]) if len(r2) > 4 else 0.0
                cgst = clean_num(r2[5]) if len(r2) > 5 else 0.0
                sg_pct = clean_num(r2[7]) if len(r2) > 7 else 0.0
                sgst = clean_num(r2[8]) if len(r2) > 8 else 0.0
            gst_rate = round2(cg_pct + sg_pct)
            if gst_rate == 0.0 and cgst == 0.0 and sgst == 0.0 and tot_tax == 0.0:
                explicit_zero_rate = True
            i += 2
            # Consume optional 3rd weight/lineTotal continuation row: ['', '', 'J60.000000KG', '', ..., '3184.57']
            if i < len(mat_norm):
                r3 = mat_norm[i]
                if len(r3) >= 7 and not str(r3[0] or "").strip() and not str(r3[1] or "").strip():
                    r3_mid_nums = any(re.search(r"\d", str(r3[ci] or "")) for ci in range(3, max(3, len(r3) - 1)))
                    r3_lt = clean_num(r3[-1]) if r3 else 0.0
                    if not r3_mid_nums and r3_lt > 0:
                        lt = r3_lt
                        i += 1
        else:
            taxable = round2(gross - disc) if gross > 0 else round2(lt - tot_tax)
            gst_rate = round2((tot_tax / taxable) * 100.0) if (taxable > 0 and tot_tax > 0) else 0.0
            half = _equal_local_tax_half(taxable, gst_rate, tot_tax)
            cgst = half
            sgst = half
            i += 1
        if taxable == 0.0 and gross > 0:
            taxable = round2(gross - disc)
        out.append({
            "description": desc,
            "hsnSac": hsn,
            "quantity": round2(qty),
            "unit": unit,
            "rate": round2(rate_price),
            "discount": round2(disc),
            "taxable": round2(taxable),
            "gstRate": round2(gst_rate),
            "cgst": round2(cgst),
            "sgst": round2(sgst),
            "igst": 0.0,
            "cess": 0.0,
            "lineTotal": round2(lt),
            "ocrBaseAmount": round2(taxable or lt),
            "ocrRawGstRate": round2(gst_rate),
            "gstRateSource": "explicit_zero" if (explicit_zero_rate and gst_rate == 0.0) else ("ocr_column" if gst_rate > 0 else "default_zero"),
            "rowKind": "Item",
            "_explicit_zero_rate": explicit_zero_rate,
        })
    return out


def _try_parse_space_merged_amazon_table(mat_norm: List[List[str]]) -> Optional[Tuple[List[Dict[str, Any]], Dict[str, Any]]]:
    """Parse 2-to-4 column space-merged distributor tables (e.g. Amazon Distributors) where numeric columns share one cell."""
    if not mat_norm or len(mat_norm) < 2:
        return None
    h0 = [c.lower() for c in mat_norm[0]]
    if len(h0) > 5:
        return None
    rest_hdr = " ".join(h0[1:])
    if not ("pcode" in h0[0] and "item" in h0[0] and "hsn" in rest_hdr and "taxable" in rest_hdr and "gst" in rest_hdr):
        return None

    out: List[Dict[str, Any]] = []
    fh: Dict[str, Any] = {}
    for r in mat_norm[1:]:
        if len(r) < 2:
            continue
        c0 = (r[0] or "").strip()
        if c0.lower().startswith("total"):
            tail_nums = parse_nums_in_cell(" ".join(r[1:]))
            if tail_nums:
                fh["table_total_last"] = round2(tail_nums[-1])
            continue
        if not re.match(r"^\d{1,3}\s+[A-Z0-9]{4,}", c0):
            continue
        desc = re.sub(r"^\d{1,3}\s+[A-Z0-9]{4,14}\s+", "", c0).strip()
        lt = clean_num(r[-1]) if (len(r) >= 3 and re.search(r"\d", r[-1] or "")) else 0.0
        mid = " ".join(r[1:-1] if len(r) >= 3 else r[1:])
        hsn_m = re.match(r"^\s*(\d{6,8})\b", mid)
        hsn = hsn_m.group(1) if hsn_m else ""
        tail = mid[hsn_m.end():] if hsn_m else mid
        nums = parse_nums_in_cell(tail)
        if len(nums) < 3:
            continue

        chosen_idx = -1
        for idx in range(len(nums) - 1, max(0, len(nums) - 6) - 1, -1):
            rt = nums[idx]
            if not is_supported_gst_rate(rt) or idx == 0:
                continue
            tx_c = nums[idx - 1]
            if tx_c <= 0.0:
                continue
            if lt > 0.0 and abs(tx_c * (1.0 + rt / 100.0) - lt) <= max(1.0, lt * 0.015):
                chosen_idx = idx
                break
            if idx + 1 < len(nums) and abs((tx_c * rt / 200.0) - nums[idx + 1]) <= max(0.50, tx_c * 0.005):
                chosen_idx = idx
                break
        if chosen_idx == -1:
            for idx in range(len(nums) - 1, max(0, len(nums) - 5) - 1, -1):
                if is_supported_gst_rate(nums[idx]) and idx > 0 and nums[idx - 1] > 0:
                    chosen_idx = idx
                    break
        if chosen_idx == -1:
            continue

        gst_rate = round2(nums[chosen_idx])
        taxable = round2(nums[chosen_idx - 1])
        disc_a = nums[chosen_idx - 2] if chosen_idx >= 2 else 0.0
        disc_sch = nums[chosen_idx - 4] if (chosen_idx >= 4 and 0.0 <= nums[chosen_idx - 3] <= 25.0) else 0.0
        disc = round2(max(0.0, disc_a) + max(0.0, disc_sch))
        combined_hint = round2(lt - taxable) if lt > taxable else 0.0
        half = _equal_local_tax_half(taxable, gst_rate, combined_hint)
        if lt <= 0.0:
            lt = round2(taxable + 2.0 * half)
        out.append({
            "description": desc,
            "hsnSac": hsn,
            "quantity": 0.0,
            "unit": "",
            "rate": 0.0,
            "discount": disc,
            "taxable": taxable,
            "gstRate": gst_rate,
            "cgst": half,
            "sgst": half,
            "igst": 0.0,
            "cess": 0.0,
            "lineTotal": round2(lt),
        })
    return (out, fh) if out else None


def _try_parse_shifted_distributor_table(
    mat_norm: List[List[str]],
    data_start: int,
) -> Optional[Tuple[List[Dict[str, Any]], Dict[str, Any]]]:
    """Self-verifying parser for distributor item tables (e.g. Amazon Distributors / P&G) when LightOnOCR
    merges header cells ('UPC MRP', 'UPC/MRP/ Cst', 'UPC MRP/ Ch.Pcs', 'CGST/ CGST Amt') or drops/shifts a cell
    on individual rows. Anchors each row strictly by GST math: gross - sch - disc == taxable AND taxable * rate/200 == cgst == sgst."""
    if not mat_norm or data_start >= len(mat_norm):
        return None
    hdr_joined = " ".join(str(c or "").lower() for c in mat_norm[0])
    has_merged_upc = bool(re.search(r"\b(?:upc|l/p|u/p)\s*[/ ]?\s*mrp\b", hdr_joined))
    has_pcode = bool(re.search(r"\bp\s*code\b", hdr_joined))
    has_sch_gross = ("gross" in hdr_joined) and ("sch" in hdr_joined) and ("taxable" in hdr_joined)
    if not (has_merged_upc or (has_pcode and has_sch_gross)):
        return None
    # Only engage when header actually has a merged column, OCR tax-header typo (cst/scst/cgst/ cgst), or mismatched row lengths
    data_rows = [r for r in mat_norm[data_start:] if any(re.search(r"\d", str(c or "")) for c in r)]
    if not data_rows:
        return None
    hdr_len = len(mat_norm[0])
    has_len_mismatch = any(len(r) != hdr_len for r in data_rows[:6])
    has_merged_tax = bool(re.search(r"cgst\s*/\s*cgst|\bcst\b|\bscst\b|\bcs\s*pcs\b", hdr_joined))
    if not (has_merged_upc or has_len_mismatch or has_merged_tax):
        return None

    parsed_rows: List[Dict[str, Any]] = []
    fh: Dict[str, Any] = {}
    sd_count = sum(1 for dr in data_rows for c in dr if re.fullmatch(r"\s*\d{1,7}\s\d{2}\s*", str(c or "")))
    use_sd = sd_count >= 2

    def _norm_sd(val: str) -> str:
        s2 = str(val or "").strip()
        if use_sd:
            s2 = re.sub(r"^([-+]?\d{1,7})\s(\d{2})$", r"\1.\2", s2)
        return s2

    for r in data_rows:
        r_low = " ".join(str(c or "").lower() for c in r[:4])
        if any(k in r_low for k in ("total", "sub total", "subtotal", "grand total")):
            continue
        # Find HSN (6-8 digits) in columns 1..5 (including merged desc+HSN or blank HSN cell after PCode)
        hsn_idx = -1
        hsn = ""
        desc = ""
        for ci in range(1, min(6, len(r))):
            c_clean = re.sub(r"[^0-9]", "", str(r[ci] or ""))
            if 6 <= len(c_clean) <= 8 and str(r[ci] or "").strip().isdigit():
                # Distinguish HSN (usually col 3) from PCode (usually col 1 before description)
                if ci >= 2 and any(re.search(r"[A-Za-z]{2,}", str(r[j] or "")) for j in range(1, ci)):
                    hsn_idx = ci
                    hsn = c_clean
                    break
        if hsn_idx == -1 and len(r) > 4 and str(r[1] or "").strip().isdigit() and re.search(r"[A-Za-z]{3,}", str(r[2] or "")) and not str(r[3] or "").strip():
            raw_desc2 = str(r[2] or "").strip()
            m_eh = re.search(r"^(.*[A-Za-z].*?)\s+(\d{6,8})\s*$", raw_desc2)
            if m_eh:
                desc = m_eh.group(1).strip()
                hsn = m_eh.group(2)
            else:
                desc = raw_desc2
            hsn_idx = 3
        if hsn_idx == -1:
            continue
        if not desc:
            desc_parts = [str(r[j] or "").strip() for j in range(1, hsn_idx) if re.search(r"[A-Za-z]{2,}", str(r[j] or ""))]
            desc = " ".join(desc_parts).strip()
        if not desc:
            continue
        tail_nums: List[float] = []
        for c in r[hsn_idx + 1:]:
            s = _norm_sd(str(c or ""))
            if s and re.search(r"\d", s):
                tail_nums.append(clean_num(s))
        if len(tail_nums) < 4:
            continue

        # Search right-to-left for exact GST-balanced (taxable, gst_rate, cgst, sgst, line_total) anchor
        best_match: Optional[Tuple[int, float, float, float, float, float, float]] = None
        # Tuple: (taxable_idx, taxable, gst_rate, cgst, sgst, line_total, score)
        n_len = len(tail_nums)
        for ti in range(max(0, n_len - 7), n_len - 1):
            tx = tail_nums[ti]
            if tx <= 0.0:
                continue
            # Pattern A: [..., taxable, gst_rate, cgst, (sgst?), (tcs?), (net?)]
            if ti + 2 < n_len and is_supported_gst_rate(tail_nums[ti + 1]) and tail_nums[ti + 1] > 0.0:
                rt = round2(tail_nums[ti + 1])
                exp_half = round2(tx * rt / 200.0)
                c1 = tail_nums[ti + 2]
                if abs(c1 - exp_half) <= max(0.25, tx * 0.004):
                    c2 = tail_nums[ti + 3] if (ti + 3 < n_len and abs(tail_nums[ti + 3] - exp_half) <= max(0.25, tx * 0.004)) else c1
                    lt_cand = 0.0
                    for li in range(ti + 3, n_len):
                        if abs(tail_nums[li] - (tx + c1 + c2)) <= max(1.0, tx * 0.01):
                            lt_cand = tail_nums[li]
                            break
                    if lt_cand <= 0.0:
                        lt_cand = round2(tx + c1 + c2)
                    score = 10.0 + (2.0 if abs(c1 - c2) <= 0.05 else 0.0)
                    # Bonus if gross - sch - disc == tx immediately before ti
                    if ti >= 4 and abs((tail_nums[ti - 4] - tail_nums[ti - 3] - tail_nums[ti - 1]) - tx) <= max(0.50, tx * 0.005):
                        score += 5.0
                    if best_match is None or score > best_match[6]:
                        best_match = (ti, tx, rt, round2(c1), round2(c2), round2(lt_cand), score)
            # Pattern B: GST% column omitted -> [..., taxable, cgst, sgst, (net?)] OR single clipped CGST at end
            if ti + 2 < n_len and tail_nums[ti + 1] > 0.0 and abs(tail_nums[ti + 1] - tail_nums[ti + 2]) <= 0.05:
                c1 = tail_nums[ti + 1]
                c2 = tail_nums[ti + 2]
                inferred_rt = ((c1 + c2) / tx) * 100.0
                for std in (5.0, 12.0, 18.0, 28.0, 3.0):
                    if abs(inferred_rt - std) <= 0.4:
                        lt_cand = tail_nums[ti + 3] if (ti + 3 < n_len and abs(tail_nums[ti + 3] - (tx + c1 + c2)) <= max(1.0, tx * 0.01)) else round2(tx + c1 + c2)
                        score = 9.0
                        if ti >= 4 and abs((tail_nums[ti - 4] - tail_nums[ti - 3] - tail_nums[ti - 1]) - tx) <= max(0.50, tx * 0.005):
                            score += 5.0
                        if best_match is None or score > best_match[6]:
                            best_match = (ti, tx, std, round2(c1), round2(c2), round2(lt_cand), score)
                        break
            elif (
                ti == n_len - 2
                and ti >= 4
                and tail_nums[ti + 1] > 0.0
                and abs((tail_nums[ti - 4] - tail_nums[ti - 3] - tail_nums[ti - 1]) - tx) <= max(0.50, tx * 0.005)
            ):
                c1 = tail_nums[ti + 1]
                inferred_rt = (2.0 * c1 / tx) * 100.0
                for std in (5.0, 12.0, 18.0, 28.0, 3.0):
                    if abs(inferred_rt - std) <= 0.4:
                        score = 13.0
                        if best_match is None or score > best_match[6]:
                            best_match = (ti, tx, std, round2(c1), round2(c1), round2(tx + 2.0 * c1), score)
                        break
            # Pattern C: right-clipped table ending immediately at GST % [..., gross, sch, disc_pct, disc_amt, taxable, gst_rate]
            if (
                ti == n_len - 2
                and ti >= 4
                and tail_nums[ti + 1] in (0.0, 3.0, 5.0, 12.0, 18.0, 28.0)
                and 0.0 <= tail_nums[ti - 2] <= 35.0
                and abs((tail_nums[ti - 4] - tail_nums[ti - 3] - tail_nums[ti - 1]) - tx) <= max(0.50, tx * 0.006)
            ):
                rt = round2(tail_nums[ti + 1])
                half = round2(tx * rt / 200.0) if rt > 0.0 else 0.0
                lt_cand = round2(tx + 2.0 * half)
                score = 12.0
                if best_match is None or score > best_match[6]:
                    best_match = (ti, tx, rt, half, half, lt_cand, score)
            # Pattern D: 0%-GST exempt row in full distributor table [..., gross, sch, disc_pct, disc_amt, taxable, 0.0, 0.0, 0.0, (0.0?), net==taxable]
            if (
                ti >= 4
                and ti + 2 < n_len
                and abs(tail_nums[ti + 1]) < 0.01
                and abs(tail_nums[ti + 2]) < 0.01
                and 0.0 <= tail_nums[ti - 2] <= 35.0
                and abs((tail_nums[ti - 4] - tail_nums[ti - 3] - tail_nums[ti - 1]) - tx) <= max(0.50, tx * 0.006)
                and any(abs(tail_nums[li] - tx) <= max(0.50, tx * 0.006) for li in range(ti + 2, n_len))
            ):
                score = 14.0
                if best_match is None or score > best_match[6]:
                    best_match = (ti, tx, 0.0, 0.0, 0.0, round2(tx), score)

        if best_match is None:
            continue
        ti, tx, rt, cg, sg, lt, _sc = best_match
        disc = 0.0
        rate_v = 0.0
        qty_v = 0.0
        # Recover pre-tax discounts (SCH Amt + Disc Amt) when gross - sch - disc == taxable
        if ti >= 4 and abs((tail_nums[ti - 4] - tail_nums[ti - 3] - tail_nums[ti - 1]) - tx) <= max(0.50, tx * 0.005):
            disc = round2(max(0.0, tail_nums[ti - 3]) + max(0.0, tail_nums[ti - 1]))
            if ti >= 5 and tail_nums[ti - 5] > 0.0:
                rate_v = round2(tail_nums[ti - 5])
                if rate_v > 0.0:
                    qty_est = tail_nums[ti - 4] / rate_v
                    if abs(qty_est - round(qty_est)) <= 0.05 and qty_est >= 1.0:
                        qty_v = round2(round(qty_est))
        elif ti >= 2 and tail_nums[ti - 2] > tx and abs((tail_nums[ti - 2] - tail_nums[ti - 1]) - tx) <= max(0.50, tx * 0.005):
            disc = round2(max(0.0, tail_nums[ti - 1]))

        parsed_rows.append({
            "description": desc,
            "hsnSac": hsn,
            "quantity": qty_v,
            "unit": "",
            "rate": rate_v,
            "discount": disc,
            "taxable": round2(tx),
            "gstRate": round2(rt),
            "cgst": round2(cg),
            "sgst": round2(sg),
            "igst": 0.0,
            "cess": 0.0,
            "lineTotal": round2(lt),
        })

    # Accept shifted distributor parse only if it recovered >= 50% of candidate item rows cleanly
    cand_item_rows = [
        dr for dr in data_rows
        if len(dr) >= 8
        and sum(1 for c in dr[-6:] if re.search(r"\d", str(c or ""))) >= 4
        and not any(k in " ".join(str(c or "").lower() for c in dr[:4]) for k in ("total", "sub total", "subtotal", "grand total"))
    ] or data_rows
    if len(parsed_rows) >= max(1, (len(cand_item_rows) + 1) // 2):
        return parsed_rows, fh
    return None


def _parse_item_rows_from_matrix(
    mat: List[List[str]],
    learned_rules: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    if len(mat) < 2:
        return [], {}
    hdr_idx = 0
    for i in range(min(3, len(mat))):
        if _is_item_table_header(mat[i]):
            hdr_idx = i
            break

    def _strip_leading_blanks(row: List[str]) -> List[str]:
        k = 0
        while k < len(row) and not row[k].strip():
            k += 1
        return row[k:]

    mat_norm = [list(r) for r in mat[hdr_idx:]]
    hdr_idx = 0
    lead_hdr = len(mat_norm[hdr_idx]) - len(_strip_leading_blanks(mat_norm[hdr_idx]))
    if lead_hdr > 0:
        mat_norm[hdr_idx] = mat_norm[hdr_idx][lead_hdr:]
        if hdr_idx + 1 < len(mat_norm) and len(mat_norm[hdr_idx + 1]) > lead_hdr and all(not x.strip() for x in mat_norm[hdr_idx + 1][:lead_hdr]):
            mat_norm[hdr_idx + 1] = mat_norm[hdr_idx + 1][lead_hdr:]

    hdr1 = [c.lower() for c in mat_norm[hdr_idx]]
    hdr2 = [c.lower() for c in mat_norm[hdr_idx + 1]] if (hdr_idx + 1 < len(mat_norm) and not any(re.search(r"\b\d{4,8}\b", c) for c in mat_norm[hdr_idx + 1])) else []
    data_start = hdr_idx + (2 if hdr2 else 1)

    # Split merged 2-in-1 headers (e.g. Sree Vinayaka "Pc Free" when data rows have len(hdr1)+1 cells)
    if not hdr2 and data_start < len(mat_norm):
        data_lens = [len(dr) for dr in mat_norm[data_start:data_start + 5] if any(re.search(r"\d", str(c or "")) for c in dr)]
        if data_lens and max(set(data_lens), key=data_lens.count) == len(hdr1) + 1:
            split_pairs = {
                "pc free": ("pc", "free"),
                "qty free": ("qty", "free"),
                "cs pc": ("cs", "pc"),
                "rate gross amt": ("rate", "gross amt"),
                "sch% sch amt": ("sch%", "sch amt"),
            }
            expanded_h1: List[str] = []
            did_split = False
            for hc in hdr1:
                hc_norm = re.sub(r"\s+", " ", hc.strip().lower())
                if not did_split and hc_norm in split_pairs:
                    expanded_h1.extend(split_pairs[hc_norm])
                    did_split = True
                else:
                    expanded_h1.append(hc)
            if did_split and len(expanded_h1) == len(hdr1) + 1:
                hdr1 = expanded_h1
                mat_norm[hdr_idx] = list(hdr1)

    hdr1_filled = list(hdr1)
    for c in range(1, len(hdr1_filled)):
        if not hdr1_filled[c].strip() and hdr1_filled[c - 1].strip() in ("cgst", "sgst", "s/utgst", "sgst/utgst", "igst", "quantity", "qty", "rate"):
            hdr1_filled[c] = hdr1_filled[c - 1]

    col_map: Dict[str, List[int]] = {}
    hdr_cols = max(len(hdr1_filled), len(hdr2))
    ncols = max(len(r) for r in mat_norm)
    split_total_rs_by_row_id: Dict[int, Tuple[float, int]] = {}
    rs_ps_pairs: List[Tuple[int, int]] = []
    for c in range(ncols - 1):
        h1_c = (hdr1_filled[c] if c < len(hdr1_filled) else "").strip()
        h1_n = (hdr1_filled[c + 1] if c + 1 < len(hdr1_filled) else "").strip()
        h2_c = (hdr2[c] if c < len(hdr2) else "").strip()
        h2_n = (hdr2[c + 1] if c + 1 < len(hdr2) else "").strip()
        is_pair = (
            (bool(re.search(r"\brs\.?(?=$|\s)", h1_c)) and bool(re.search(r"(?:^|\s)(?:ps\.?|paise)(?=$|\s)", h1_c)) and not h1_n and not h2_n)
            or (bool(re.fullmatch(r"rs\.?", h2_c)) and bool(re.fullmatch(r"ps\.?|paise", h2_n)))
            or (bool(re.search(r"\brs\.?(?=$|\s)", h1_c)) and bool(re.fullmatch(r"ps\.?|paise", h1_n)))
        )
        if is_pair:
            rs_ps_pairs.append((c, c + 1))
    if rs_ps_pairs:
        for row_pos, r in enumerate(mat_norm[data_start:]):
            for rs_c, ps_c in rs_ps_pairs:
                if ps_c < len(r):
                    rs_raw = _normalize_unicode_digits(r[rs_c].strip())
                    ps_raw = _normalize_unicode_digits(r[ps_c].strip())
                    m_rs = re.fullmatch(r"(?:₹|Rs\.?|INR)?\s*([0-9][0-9,]*)", rs_raw, re.IGNORECASE)
                    m_ps = re.fullmatch(r"([0-9]{1,2})", ps_raw)
                    if m_rs and m_ps:
                        rs_num_str = m_rs.group(1)
                        ps_num_str = m_ps.group(1)
                        r[rs_c] = f"{rs_num_str}.{ps_num_str.zfill(2)}"
                        r[ps_c] = ""
                        split_total_rs_by_row_id[row_pos] = (float(rs_num_str.replace(",", "")), int(ps_num_str))
                    elif rs_raw and rs_raw != r[rs_c]:
                        r[rs_c] = rs_raw
    stacked_itc_rows = _try_parse_dual_stacked_itc_table(mat_norm, data_start)
    if stacked_itc_rows is not None:
        return stacked_itc_rows, {}
    amazon_parsed = _try_parse_space_merged_amazon_table(mat_norm)
    if amazon_parsed is not None:
        return amazon_parsed
    shifted_dist_parsed = _try_parse_shifted_distributor_table(mat_norm, data_start)
    if shifted_dist_parsed is not None:
        return shifted_dist_parsed
    learned_aliases = {
        str(k).strip().lower(): str(v).strip()
        for k, v in ((learned_rules or {}).get("columnAliases") or {}).items()
        if str(k).strip() and str(v).strip()
    }
    _norm_aliases: Dict[str, str] = {}
    _sig_aliases: Dict[str, str] = {}
    _role_pct_only = {"disc_pct", "gstrate", "half_gstrate"}
    try:
        from ai_self_learning import canonical_agent_name, canonical_label_signature, label_has_percent_semantics, normalize_region_label

        for ak, av in learned_aliases.items():
            an = normalize_region_label(ak)
            asig = canonical_label_signature(ak)
            if an and an not in _norm_aliases:
                _norm_aliases[an] = av
            if asig and asig not in _sig_aliases:
                _sig_aliases[asig] = av
        _role_to_col_map = {
            "disc": "disc",
            "discount": "disc",
            "pre_tax_discount": "disc",
            "disc_pct": "disc_pct",
            "taxable": "taxable",
            "gstrate": "gstrate",
            "hsn": "hsn",
            "qty": "qty",
            "rate": "rate",
            "cgst": "cgst",
            "sgst": "sgst",
            "igst": "igst",
            "total": "total",
        }
        for lbl_rec in ((learned_rules or {}).get("learnedRegionLabels") or []):
            if not isinstance(lbl_rec, dict):
                continue
            l_txt = str(lbl_rec.get("labelText") or "").strip()
            f_role = _role_to_col_map.get(str(lbl_rec.get("fieldRole") or "").strip().lower(), "")
            if not f_role and canonical_agent_name(str(lbl_rec.get("agentName") or "")) == "discount_charges":
                if not label_has_percent_semantics(l_txt) and not any(
                    k in normalize_region_label(l_txt) for k in ("roundoff", "rounding", "creditnote", "crnote")
                ):
                    f_role = "disc"
            if not l_txt or not f_role:
                continue
            ln = normalize_region_label(l_txt)
            lsig = canonical_label_signature(l_txt)
            if ln and ln not in _norm_aliases:
                _norm_aliases[ln] = f_role
            if lsig and lsig not in _sig_aliases:
                _sig_aliases[lsig] = f_role
    except Exception:
        def normalize_region_label(x: str) -> str:
            return re.sub(r"[^a-z0-9]+", "", str(x or "").lower())

        def canonical_label_signature(x: str) -> str:
            return ""

        def label_has_percent_semantics(x: str) -> bool:
            return "%" in str(x or "")

    all_hdr_tokens = {((hdr1_filled[c] if c < len(hdr1_filled) else "") + " " + (hdr2[c] if c < len(hdr2) else "")).strip() for c in range(ncols)}
    has_explicit_taxval_cols = any(k in tok for tok in all_hdr_tokens for k in ("cgstval", "cgst val", "sgstval", "sgst val", "igstval", "igst val"))
    for c in range(ncols):
        t1 = hdr1_filled[c] if c < len(hdr1_filled) else ""
        t2 = hdr2[c] if c < len(hdr2) else ""
        t = (t1 + " " + t2).strip()
        _learned_col: Optional[str] = None
        if t in learned_aliases:
            _learned_col = learned_aliases[t]
        elif t1 in learned_aliases:
            _learned_col = learned_aliases[t1]
        else:
            tn = normalize_region_label(t)
            tsig = canonical_label_signature(t)
            if tn and tn in _norm_aliases:
                _learned_col = _norm_aliases[tn]
            elif tsig and tsig in _sig_aliases:
                cand_col = _sig_aliases[tsig]
                if not (label_has_percent_semantics(t) and cand_col not in _role_pct_only):
                    _learned_col = cand_col
        if _learned_col and label_has_percent_semantics(t) and _learned_col not in _role_pct_only:
            _learned_col = None
        if _learned_col:
            col_map.setdefault(_learned_col, []).append(c)
        elif "hsn" in t or "sac" in t or bool(re.fullmatch(r"hs[n\\/|]?", t.strip())):
            col_map.setdefault("hsn", []).append(c)
        elif any(k in t for k in ("product", "description", "particulars", "item", "goods", "service")):
            col_map.setdefault("desc", []).append(c)
        elif "alt" in t and ("qty" in t or "quantity" in t or "unit" in t):
            col_map.setdefault("alt_qty", []).append(c)
        elif "free" in t and any(k in t for k in ("qty", "pcs", "pc", "ea", "ip", "free")):
            col_map.setdefault("free_qty", []).append(c)
        elif "total unit" in t or ("qty" in t and "free" not in t) or "quantity" in t or "billed" in t:
            col_map.setdefault("qty", []).append(c)
        elif t in ("unit", "uom", "per"):
            col_map.setdefault("unit", []).append(c)
        elif "taxable" in t or "assessable" in t or "salval" in t or "sal val" in t:
            col_map.setdefault("taxable", []).append(c)
        elif (re.match(r"^(?:gst|tax)\b", t) or re.search(r"\b(?:gst|tax)\s*(?:%|rate)\b", t)) and not any(k in t for k in ("cgst", "sgst", "utgst", "igst", "c/i", "s/ut", "amt", "amount", "desc")):
            col_map.setdefault("gstrate", []).append(c)
        elif any(re.search(rf"\b{re.escape(k)}\b", t) for k in ("tax amt", "tax amount", "gst amt", "gst amount", "tot.tax", "tot tax", "total tax")) and not any(k in t for k in ("cgst", "sgst", "utgst", "igst", "c/i", "s/ut", "taxable", "after")):
            col_map.setdefault("tax_amt", []).append(c)
        elif ("bef.tax" in t or "bef tax" in t or "base rate" in t) and "gst" not in t:
            col_map.setdefault("pref_rate", []).append(c)
        elif "rate" in t and ("incl" in t or "inclusive" in t):
            col_map.setdefault("incl_rate", []).append(c)
        elif ("rate" in t or re.fullmatch(r"r\.?\s*p\.?\s*u\.?", t)) and "gst" not in t and "cgst" not in t and "sgst" not in t and "igst" not in t and "with tax" not in t and not any(k in t for k in ("pcsrate", "pcs rate", "piece rate", "brate", "b.rate")):
            col_map.setdefault("rate", []).append(c)
        elif ("price" in t or "pcsrate" in t or "pcs rate" in t or "brate" in t) and not any(k in t for k in ("mrp", "s price", "s.price", "sale price", "selling price", "gst", "net price")):
            col_map.setdefault("alt_price", []).append(c)
        elif "net price" in t or "net rate" in t:
            col_map.setdefault("net_price", []).append(c)
        elif "cgstval" in t or "cgst val" in t:
            col_map.setdefault("cgst", []).append(c)
        elif "sgstval" in t or "sgst val" in t:
            col_map.setdefault("sgst", []).append(c)
        elif "igstval" in t or "igst val" in t:
            col_map.setdefault("igst", []).append(c)
        elif has_explicit_taxval_cols and t.strip() in ("cgst", "sgst", "utgst"):
            col_map.setdefault("half_gstrate", []).append(c)
        elif has_explicit_taxval_cols and t.strip() == "igst":
            col_map.setdefault("gstrate", []).append(c)
        elif ("cgst" in t or "sgst" in t or "utgst" in t or re.search(r"(?:c\s*/\s*i|s\s*/\s*ut)\s*gst", t)) and ("%" in t or "rate" in t) and "amt" not in t and "amount" not in t:
            col_map.setdefault("half_gstrate", []).append(c)
        elif ("cgst" in t or "igst/ cgst" in t or re.search(r"c\s*/\s*i\s*gst|\bcgt\b|\bcst\b|\bcost\b", t)) and "rate" not in t2 and "%" not in t:
            col_map.setdefault("cgst", []).append(c)
        elif ("sgst" in t or "utgst" in t or re.search(r"s\s*/\s*ut\s*gst|\bsgt\b|\bscst\b", t)) and "rate" not in t2 and "%" not in t:
            col_map.setdefault("sgst", []).append(c)
        elif "igst" in t and "rate" not in t2 and "%" not in t:
            col_map.setdefault("igst", []).append(c)
        elif "gross amt" in t or "gross amount" in t or "gross value" in t:
            col_map.setdefault("gross", []).append(c)
        elif ("disc" in t or "scheme" in t or "dis" == t.strip()) and ("%" in t or "pct" in t):
            col_map.setdefault("disc_pct", []).append(c)
        elif "disc" in t or "sch amt" in t or "scheme" in t or t.strip() in ("dis", "dis.", "psch", "ssch", "cd"):
            col_map.setdefault("disc", []).append(c)
        elif (
            "net amt" in t
            or "net amount" in t
            or "net value" in t
            or "total value" in t
            or "amount" in t
            or ("total amt" in t and not any(k in t for k in ("tax", "gst", "gross", "disc", "sch")))
            or re.sub(r"\s*\((?:inr|rs\.?|₹)\)\s*", " ", t).strip() in ("total", "total amt", "total amount", "line total", "net total", "bill amt", "value")
            or (bool(re.search(r"\bvalue\b", t)) and not any(k in t for k in ("taxable", "assessable", "gross", "disc", "mrp", "gst", "cgst", "sgst", "igst", "cess")))
        ):
            col_map.setdefault("total", []).append(c)

    if "pref_rate" in col_map:
        col_map["rate"] = col_map["pref_rate"] + col_map.get("rate", [])
    if "rate" not in col_map and "alt_price" in col_map:
        col_map["rate"] = col_map["alt_price"]
    if "net_price" in col_map:
        col_map["rate"] = col_map.get("rate", []) + col_map["net_price"]
    if "rate" not in col_map and "incl_rate" in col_map:
        col_map["rate"] = col_map["incl_rate"]

    if "qty" not in col_map:
        pcs_cols = [c for c in range(len(hdr1_filled)) if "pcs" in hdr1_filled[c] and "sch" not in hdr1_filled[c] and "rate" not in hdr1_filled[c]]
        slash_qty_cols = [
            c for c in range(len(hdr1_filled))
            if re.search(r"\b(?:case|cases|cs|box|boxes|ctn|carton|pack|pk|pkg)\s*/\s*(?:pcs|pc|piece|pieces|unit|units|nos|no|ea|each|btl|pkt)\b", hdr1_filled[c])
            and "sch" not in hdr1_filled[c]
            and c not in pcs_cols
        ]
        box_cols = [c for c in range(len(hdr1_filled)) if hdr1_filled[c].strip() in ("box", "boxes", "cs", "case", "cases", "ea", "each", "nos") and c not in pcs_cols and c not in slash_qty_cols]
        if pcs_cols or slash_qty_cols or box_cols:
            col_map["qty"] = pcs_cols + slash_qty_cols + box_cols
        elif "alt_qty" in col_map:
            col_map["qty"] = col_map["alt_qty"]
    for c in range(ncols):
        h_uob = ((hdr1_filled[c] if c < len(hdr1_filled) else "") + " " + (hdr2[c] if c < len(hdr2) else "")).strip().lower()
        if re.fullmatch(r"u\.?\s*o\.?\s*b\.?|u\s*/\s*b|units?\s*/\s*box|pcs?\s*/\s*box|pack(?:\s*size)?", h_uob):
            col_map.setdefault("uob", []).append(c)
        if h_uob.strip() in ("box", "boxes", "cs", "case", "cases"):
            col_map.setdefault("box_qty", []).append(c)
        elif "pcs" in h_uob and "sch" not in h_uob and "rate" not in h_uob and "free" not in h_uob:
            col_map.setdefault("pcs_qty", []).append(c)

    # OCR sometimes truncates "Taxable Amt" -> "Tax Amt" right before GST%/CGST/SGST columns
    if "taxable" not in col_map and "tax_amt" in col_map and (col_map.get("cgst") or col_map.get("sgst") or col_map.get("igst")):
        tax_amt_c = col_map["tax_amt"][0]
        tax_component_cols = col_map.get("gstrate", []) + col_map.get("cgst", []) + col_map.get("sgst", []) + col_map.get("igst", [])
        if tax_component_cols and tax_amt_c < min(tax_component_cols):
            col_map["taxable"] = col_map.pop("tax_amt")

    rows: List[Dict[str, Any]] = []
    footer_hints: Dict[str, Any] = {}
    if any(idx < len(hdr1_filled) and "incl" in hdr1_filled[idx] for idx in col_map.get("total", [])):
        footer_hints["_table_is_incl"] = True
        footer_hints["_explicit_table_is_incl"] = True

    # Self-discover unmapped per-row Pre-Tax discount/scheme columns (and companion % columns)
    # purely from row-level GST arithmetic — no supplier or header-name hardcoding!
    # Discovered header -> role mappings are emitted in footer_hints["_discoveredColumnAliases"]
    # so ai_self_learning persists them automatically into supplier_memory.db.
    _mapped_cols_set = {ci for cols in col_map.values() for ci in cols}
    _unmapped_cols = [c for c in range(ncols) if c not in _mapped_cols_set]
    if _unmapped_cols and (col_map.get("gross") or col_map.get("taxable")) and (col_map.get("total") or (col_map.get("gross") and col_map.get("taxable"))):
        _ignore_hdr_toks = ("mrp", "hsn", "sac", "batch", "sl", "sr", "sno", "free", "exp", "date", "code", "case", "pcs", "box", "unit", "uom", "qty")
        _probe_rows: List[List[str]] = []
        for _pr in mat_norm[data_start:]:
            _ptxt = " ".join(_pr).strip().lower()
            if not _ptxt or re.match(r"^(?:sub\s*total|subtotal|total|grand\s*total|tax\s*summary|hsn\s*summary)\b", _ptxt):
                continue
            if len(_pr) == ncols:
                _probe_rows.append(_pr)
        if _probe_rows:
            def _probe_val(row_cells: List[str], key_name: str) -> float:
                for ci in col_map.get(key_name, []):
                    if ci < len(row_cells) and re.search(r"\d", row_cells[ci]):
                        ns = parse_nums_in_cell(row_cells[ci])
                        if ns:
                            return ns[-1]
                return 0.0

            def _probe_gst_rate(row_cells: List[str]) -> float:
                for ci in col_map.get("gstrate", []):
                    if ci < len(row_cells) and re.search(r"\d", row_cells[ci]):
                        ns = parse_nums_in_cell(row_cells[ci])
                        if ns and 0.0 <= ns[-1] <= 40.0:
                            return ns[-1]
                h_vals = []
                for ci in col_map.get("half_gstrate", []):
                    if ci < len(row_cells) and re.search(r"\d", row_cells[ci]):
                        ns = parse_nums_in_cell(row_cells[ci])
                        if ns and 0.0 <= ns[-1] <= 20.0:
                            h_vals.append(ns[-1])
                if len(h_vals) >= 2:
                    return round2(h_vals[0] + h_vals[1])
                if len(h_vals) == 1:
                    return round2(h_vals[0] * 2.0)
                return 0.0

            _discovered_aliases: Dict[str, str] = {}
            _proven_disc_cols: List[int] = []
            for _uc in _unmapped_cols:
                _uhdr = ((hdr1_filled[_uc] if _uc < len(hdr1_filled) else "") + " " + (hdr2[_uc] if _uc < len(hdr2) else "")).strip()
                _uhdr_low = _uhdr.lower()
                if not _uhdr_low or "%" in _uhdr_low or "pct" in _uhdr_low:
                    continue
                if any(re.search(rf"\b{tok}\b", re.sub(r"[^a-z0-9]+", " ", _uhdr_low)) for tok in _ignore_hdr_toks):
                    continue
                _tested = 0
                _matched = 0
                _err_without = 0.0
                _err_with = 0.0
                for _pr in _probe_rows:
                    if _uc >= len(_pr) or "%" in _pr[_uc] or not re.search(r"\d", _pr[_uc]):
                        continue
                    _cnums = parse_nums_in_cell(_pr[_uc])
                    if not _cnums:
                        continue
                    _cv = abs(_cnums[-1])
                    _gv = _probe_val(_pr, "gross")
                    _tv = _probe_val(_pr, "taxable")
                    _ltv = _probe_val(_pr, "total")
                    _exd = sum(abs(parse_nums_in_cell(_pr[di])[-1]) for di in col_map.get("disc", []) if di < len(_pr) and parse_nums_in_cell(_pr[di]))
                    if _gv <= 0.0 or _cv <= 0.0 or _cv >= _gv * 0.75:
                        continue
                    if _ltv > 0.0:
                        _grv = _probe_gst_rate(_pr)
                        if _grv <= 0.0:
                            continue
                        _e0 = abs(round2((_gv - _exd) * (1.0 + _grv / 100.0)) - _ltv)
                        _e1 = abs(round2((_gv - _exd - _cv) * (1.0 + _grv / 100.0)) - _ltv)
                        _tested += 1
                        _err_without += _e0
                        _err_with += _e1
                        if _e1 <= 0.12 and _e1 + 0.05 < _e0:
                            _matched += 1
                    elif _tv > 0.0:
                        _e0 = abs(round2(_gv - _exd) - _tv)
                        _e1 = abs(round2(_gv - _exd - _cv) - _tv)
                        _tested += 1
                        _err_without += _e0
                        _err_with += _e1
                        if _e1 <= 0.08 and _e1 + 0.05 < _e0:
                            _matched += 1
                # Require multi-row mathematical consensus (>=2 distinct verified rows) so a single
                # uncorroborated row with an unknown header still flows through confirmation-gated learning.
                _min_hits = max(2, int(round(_tested * 0.6)))
                if len(_probe_rows) >= 2 and _tested >= 2 and _matched >= _min_hits and _err_with < _err_without * 0.25:
                    col_map.setdefault("disc", []).append(_uc)
                    _proven_disc_cols.append(_uc)
                    _discovered_aliases[_uhdr_low] = "disc"

            # Discover companion discount-% columns proven by round2(gross * pct / 100) ~= proven_disc
            if _proven_disc_cols:
                for _uc in _unmapped_cols:
                    if _uc in _proven_disc_cols:
                        continue
                    _uhdr = ((hdr1_filled[_uc] if _uc < len(hdr1_filled) else "") + " " + (hdr2[_uc] if _uc < len(hdr2) else "")).strip()
                    _uhdr_low = _uhdr.lower()
                    if not _uhdr_low or not ("%" in _uhdr_low or "pct" in _uhdr_low):
                        continue
                    _p_tested = 0
                    _p_matched = 0
                    for _pr in _probe_rows:
                        if _uc >= len(_pr) or not re.search(r"\d", _pr[_uc]):
                            continue
                        _pnums = parse_nums_in_cell(_pr[_uc])
                        _gv = _probe_val(_pr, "gross")
                        _dv = sum(abs(parse_nums_in_cell(_pr[di])[-1]) for di in _proven_disc_cols if di < len(_pr) and parse_nums_in_cell(_pr[di]))
                        if not _pnums or _gv <= 0.0 or _dv <= 0.0:
                            continue
                        _pv = _pnums[-1]
                        if 0.0 < _pv <= 50.0:
                            _p_tested += 1
                            if abs(round2(_gv * _pv / 100.0) - _dv) <= 0.08:
                                _p_matched += 1
                    if _p_tested >= 1 and _p_matched * 10 >= _p_tested * 6:
                        col_map.setdefault("disc_pct", []).append(_uc)
                        _discovered_aliases[_uhdr_low] = "disc_pct"

            if _discovered_aliases:
                footer_hints["_discoveredColumnAliases"] = _discovered_aliases
    current_hsn = ""
    in_adjustments_section = False
    saw_footer_tax_row = False

    for r_pos, r in enumerate(mat_norm[data_start:]):
        row_text = " ".join(r).strip()
        low = row_text.lower()
        if not row_text:
            continue
        if re.fullmatch(r"[\-\s]*adjustments?[\-\s]*", low):
            in_adjustments_section = True
            continue
        has_hsn_col_val = any(
            idx < len(r) and bool(re.search(r"(?<!\.)\b\d{4,8}\b(?![.,]\d)", r[idx]))
            for idx in col_map.get("hsn", [])
        )
        # Skip repeated mid-table item header rows (e.g. inline <tr><th>Sl</th><th>HSN/SAC</th>...</tr> on page splice)
        if not has_hsn_col_val and _is_item_table_header(r):
            continue
        if re.search(r"\b(?:c/f|b/f|carry\s*forward|carried\s*forward|brought\s*forward|continued|contd\.?|sub\s*-?\s*total|page\s*\d+\s*of\s*\d+)\b", low):
            if not has_hsn_col_val:
                continue
        non_num_cells = [
            c.strip()
            for c in r
            if c.strip()
            and not re.fullmatch(r"[\d,().+\-%₹RsINR\s]+", c.strip())
            and not re.fullmatch(r"(?:rs\.?|rupees|inr)?[\s.\u2026_\-:,]+", c.strip(), re.IGNORECASE)
        ]
        # Stop scanning items once ANVI-style "Scheme Discount Details:" footer block begins inside the same table
        if re.match(r"^scheme\s+discount\s+details\s*:?$", low):
            break
        # Handle 2-line / <br>-merged Bairava footer cells (e.g. ['Rs. ...', 'SGST 12.99'] or ['', 'SUB TOTAL 519.50'])
        if len(rows) > 0 and not has_hsn_col_val:
            footer_cell_hits = False
            for fc in r:
                fc_s = re.sub(r"\s+", " ", str(fc or "")).strip()
                m_fc = re.fullmatch(
                    r"(sub\s*total|subtotal|s[\s\-]?gst(?:\s*/\s*utgst)?|c[\s\-]?gst|i[\s\-]?gst|round\s*[-]?\s*off|grand\s*total)\s*[:\-]?\s*(-?[0-9,]+\.\d{1,2})",
                    fc_s,
                    re.IGNORECASE,
                )
                if m_fc:
                    fl, fv = m_fc.group(1).lower(), clean_num(m_fc.group(2))
                    if "sub" in fl:
                        footer_hints["subtotal"] = fv
                    elif "sgst" in fl or "utgst" in fl:
                        footer_hints["sgstTotal"] = round2(footer_hints.get("sgstTotal", 0.0) + fv)
                        saw_footer_tax_row = True
                    elif "cgst" in fl:
                        footer_hints["cgstTotal"] = round2(footer_hints.get("cgstTotal", 0.0) + fv)
                        saw_footer_tax_row = True
                    elif "igst" in fl:
                        footer_hints["igstTotal"] = round2(footer_hints.get("igstTotal", 0.0) + fv)
                        saw_footer_tax_row = True
                    elif "round" in fl:
                        footer_hints["roundOff"] = fv
                    elif "grand" in fl:
                        footer_hints["table_total_last"] = fv
                    footer_cell_hits = True
            if footer_cell_hits:
                continue
        label_joined = re.sub(r"[*_~]+", "", " ".join(non_num_cells)).lower().strip()
        label_joined = re.sub(r"\s+", " ", label_joined)
        label_core = re.sub(r"^(?:less|add)\s*[:\-]\s*", "", re.sub(r"(?:\(\s*[-+]?\s*\d*(?:\.\d+)?\s*%?\s*\)|[:\-0-9.%₹Rs\s])+$", "", label_joined)).strip()
        # Filter out leading "Rs. Five Hundred... only" words cell on the same footer row (Bairava)
        footer_non_words = [
            nc for nc in non_num_cells
            if not re.match(r"^(?:rs\.?|rupees|inr)\s+[a-z\s\-]+(?:only|paise)\b", nc, re.IGNORECASE)
        ]
        footer_label_joined = re.sub(r"[*_~]+", "", " ".join(footer_non_words)).lower().strip()
        footer_label_joined = re.sub(r"\s+", " ", footer_label_joined)
        footer_label_core = re.sub(r"^(?:less|add)\s*[:\-]\s*", "", re.sub(r"(?:\(\s*[-+]?\s*\d*(?:\.\d+)?\s*%?\s*\)|[:\-0-9.%₹Rs\s])+$", "", footer_label_joined)).strip()
        low_clean = re.sub(r"[*_~]+", "", low)

        # Merged "Output CGST Output SGST" cell in a single row (e.g. Hariisarvothama '1,142.86 1,142.86')
        if (("cgst" in low_clean and "sgst" in low_clean) or ("output cgst" in low_clean and "output sgst" in low_clean)) and not has_hsn_col_val:
            row_all_nums = []
            for c_val in r:
                if not re.search(r"(?:c[\s\-]?gst|s[\s\-]?gst)\s*@", re.sub(r"[*_~]+", "", str(c_val or "")), re.IGNORECASE):
                    row_all_nums.extend(parse_nums_in_cell(str(c_val or "")))
            if len(row_all_nums) >= 2:
                footer_hints["cgstTotal"] = round2(footer_hints.get("cgstTotal", 0.0) + row_all_nums[-2])
                footer_hints["sgstTotal"] = round2(footer_hints.get("sgstTotal", 0.0) + row_all_nums[-1])
                saw_footer_tax_row = True
                continue

        if "output cgst" in low_clean or bool(re.fullmatch(r"(?:(?:output|input)\s+)?c[\s\-]?gst(?:\s+(?:output|input))?(?:\s*tax)?(?:\s*@.*|\s+\d+(?:\.\d+)?\s*%)?", footer_label_core)):
            nums = [clean_num(c) for c in r if re.search(r"\d", c) and not re.search(r"(?:c[\s\-]?gst|s[\s\-]?gst|utgst|i[\s\-]?gst)\b.*%", re.sub(r"[*_~]+", "", c), re.IGNORECASE)]
            if nums:
                footer_hints["cgstTotal"] = footer_hints.get("cgstTotal", 0.0) + nums[-1]
                saw_footer_tax_row = True
                m_lr = re.search(r"(?:@\s*|\b)(\d+(?:\.\d+)?)\s*%", footer_label_joined)
                if m_lr and nums[-1] > 0:
                    footer_hints.setdefault("_ledger_rates", []).append(("CGST", float(m_lr.group(1)), nums[-1]))
            continue
        if "output sgst" in low_clean or bool(re.fullmatch(r"(?:(?:output|input)\s+)?s[\s\-]?gst(?:\s*/\s*utgst)?(?:\s+(?:output|input))?(?:\s*tax)?(?:\s*@.*|\s+\d+(?:\.\d+)?\s*%)?", footer_label_core)):
            nums = [clean_num(c) for c in r if re.search(r"\d", c) and not re.search(r"(?:c[\s\-]?gst|s[\s\-]?gst|utgst|i[\s\-]?gst)\b.*%", re.sub(r"[*_~]+", "", c), re.IGNORECASE)]
            if nums:
                footer_hints["sgstTotal"] = footer_hints.get("sgstTotal", 0.0) + nums[-1]
                saw_footer_tax_row = True
                m_lr = re.search(r"(?:@\s*|\b)(\d+(?:\.\d+)?)\s*%", footer_label_joined)
                if m_lr and nums[-1] > 0:
                    footer_hints.setdefault("_ledger_rates", []).append(("SGST", float(m_lr.group(1)), nums[-1]))
            continue
        if "output igst" in low_clean or bool(re.fullmatch(r"(?:(?:output|input)\s+)?i[\s\-]?gst(?:\s+(?:output|input))?(?:\s*tax)?(?:\s*@.*|\s+\d+(?:\.\d+)?\s*%)?", footer_label_core)):
            nums = [clean_num(c) for c in r if re.search(r"\d", c) and not re.search(r"(?:c[\s\-]?gst|s[\s\-]?gst|utgst|i[\s\-]?gst)\b.*%", re.sub(r"[*_~]+", "", c), re.IGNORECASE)]
            if nums:
                footer_hints["igstTotal"] = footer_hints.get("igstTotal", 0.0) + nums[-1]
                saw_footer_tax_row = True
                m_lr = re.search(r"(?:@\s*|\b)(\d+(?:\.\d+)?)\s*%", footer_label_joined)
                if m_lr and nums[-1] > 0:
                    footer_hints.setdefault("_ledger_rates", []).append(("IGST", float(m_lr.group(1)), nums[-1]))
            continue
        if ("round off" in low or "round-off" in low) and not re.search(r"\b\d{6,8}\b", row_text):
            nums = [clean_num(c) for c in r if re.search(r"\d", c)]
            if nums:
                val = nums[-1]
                if "(-)" in row_text or "less" in low:
                    val = -abs(val)
                footer_hints["roundOff"] = val
            continue
        if footer_label_core in ("sub total", "subtotal") and len(rows) > 0 and not has_hsn_col_val:
            sub_nums = [clean_num(c) for c in r if re.search(r"\d", c)]
            if sub_nums and sub_nums[-1] > 0:
                footer_hints["subtotal"] = sub_nums[-1]
            continue
        is_words_footer_row = (
            not has_hsn_col_val
            and bool(re.search(r"\b(?:rupees|rs\.?|inr)\b", low_clean))
            and bool(re.search(r"\b(?:thousand|hundred|lakh|lac|crore|paise|paisa|only)\b", low_clean))
        )
        is_tax_slab_summary_row = (
            not has_hsn_col_val
            and bool(re.match(r"^(?:c[\s\-]?gst|cost|s[\s\-]?gst|scst|i[\s\-]?gst|utgst)\s*\d", label_joined))
        )
        is_letterhead_noise_row = (
            not has_hsn_col_val
            and bool(
                re.search(
                    r"\b(?:cash\s+and\s+carry\s+india|principal\s+place\s+of\s+business|registered\s+office|regd\.?\s*office|formerly\s+known\s+as|customer\s+support|electronic\s+document\s+issued)\b",
                    low_clean,
                    re.IGNORECASE,
                )
            )
        )
        if is_tax_slab_summary_row or is_letterhead_noise_row:
            continue
        is_summary_label_row = bool(
            is_words_footer_row
            or re.fullmatch(
                r"(?:taxable\s*(?:value|val|amt|amount)|net\s*(?:amt|amount|payable)|(?:gross|collectable|receivable|bill)\s*(?:amt|amount)|"
                r"total\s*(?:amount|amt|value)|sub\s*total|subtotal|grand\s*total|ut\s*/\s*sgst|cgst|sgst|igst|cess|"
                r"(?:(?:bill|cash|trade|spl|special|scheme|sch|other)\s*)?disc(?:ount)?(?:\s+allowed)?(?:\s*[:%0-9.\-]*))(?:\s*[:\-])?",
                label_core,
            )
            or re.match(r"^(?:taxable\s*(?:value|amt|amount)|bill\s*discount|discount\s*allowed|collectable\s*amount|receivable\s*amt|net\s*amount)\b", label_core)
        )
        if (
            not has_hsn_col_val
            and (
                is_words_footer_row
                or low.startswith("total")
                or bool(re.search(r"\btotals?\b|\bbill\s*summary\b", low))
                or re.match(r"^no\.?\s*of\s*items", low)
                or (is_summary_label_row and len(rows) > 0)
            )
        ):
            tot_col_nums = [
                clean_num(r[idx])
                for idx in col_map.get("total", [])
                if idx < len(r) and re.search(r"\d", r[idx])
            ]
            all_row_nums = [clean_num(c) for c in r if re.search(r"\d", c)]
            # v2.10.28: When a summary/Collectable Amount row is overwide (e.g. <td colspan="7">Collectable Amount</td>
            # pushing Total Amt past col_map["total"]), the true grand total is the rightmost numeric cell.
            if len(r) > hdr_cols and all_row_nums and all_row_nums[-1] > 0:
                last_num = all_row_nums[-1]
            else:
                last_num = tot_col_nums[-1] if tot_col_nums else ((all_row_nums or [0.0])[-1])
            if ("disc" in label_core) and (last_num != 0.0):
                if saw_footer_tax_row:
                    footer_hints["postTaxDiscount"] = round2(footer_hints.get("postTaxDiscount", 0.0) + abs(last_num))
                else:
                    footer_hints["preTaxDiscount"] = round2(footer_hints.get("preTaxDiscount", 0.0) + abs(last_num))
            elif re.search(r"collectable|receivable|net\s*(?:payable|amt|amount)|grand\s*total|^total", label_joined or low) and last_num > 0:
                footer_hints["table_total_last"] = last_num
                if r_pos in split_total_rs_by_row_id and 0 < split_total_rs_by_row_id[r_pos][1] <= 9:
                    footer_hints["_table_total_rs_int"] = split_total_rs_by_row_id[r_pos][0]
                # Capture printed total pre-tax discount column in the Collectable/Total footer row if present
                if footer_hints.get("preTaxDiscount", 0.0) == 0.0 and col_map.get("disc"):
                    _col_off = max(0, len(r) - hdr_cols)
                    _fd_sum = 0.0
                    for _di in col_map.get("disc", []):
                        _fi = _di + _col_off if (_col_off > 0 and (_di + _col_off) < len(r)) else _di
                        if _fi < len(r) and re.search(r"\d", r[_fi]) and "/" not in r[_fi]:
                            _fv = clean_num(r[_fi])
                            if 0.0 < _fv < last_num * 0.60:
                                _fd_sum = round2(_fd_sum + _fv)
                    if _fd_sum > 0.0:
                        footer_hints["preTaxDiscount"] = _fd_sum
            elif not is_summary_label_row and last_num > 0:
                footer_hints["table_total_last"] = last_num
                if r_pos in split_total_rs_by_row_id and 0 < split_total_rs_by_row_id[r_pos][1] <= 9:
                    footer_hints["_table_total_rs_int"] = split_total_rs_by_row_id[r_pos][0]
            continue
        if not non_num_cells and len(rows) > 0:
            nums = [clean_num(c) for c in r if re.search(r"\d", c)]
            running_tot = round2(sum(x["lineTotal"] for x in rows))
            running_tx = round2(sum(x["taxable"] for x in rows))
            looks_like_totals_row = bool(nums) and (
                abs(nums[-1] - running_tot) <= 1.50
                or abs(nums[-1] - running_tx) <= 1.50
                or (len(nums) >= 3 and nums[-1] > max(running_tot * 0.45, 50.0) and abs(nums[-1] - sum(r_x["rate"] for r_x in rows)) > 1.0)
            )
            if looks_like_totals_row:
                footer_hints["subtotal"] = nums[-1]
                continue
        if (
            len(rows) > 0
            and col_map.get("desc")
            and all(not str(r[di] or "").strip() for di in col_map["desc"] if di < len(r))
            and not has_hsn_col_val
            and len([c for c in r if re.search(r"\d", c)]) >= 3
        ):
            nums_bd = [clean_num(c) for c in r if re.search(r"\d", c)]
            if nums_bd:
                footer_hints["subtotal"] = nums_bd[-1]
            continue

        hsn = ""
        for idx in col_map.get("hsn", []):
            if idx < len(r):
                raw_h = r[idx].strip()
                # Rejoin space/dot-formatted 4/6/8-digit HSNs (e.g. "15131 100", "1513.1 1.00", "11041 200")
                if re.fullmatch(r"[\d.\s\-/]+", raw_h) and not re.fullmatch(r"\d{4,6}\.0{1,2}", raw_h):
                    h_joined = re.sub(r"[^0-9]", "", raw_h)
                    if len(h_joined) in (4, 6, 8):
                        hsn = h_joined
                        break
                h_cell = re.sub(r"\.0+\b", "", raw_h)
                m = re.search(r"\b(\d{4,8})\b", h_cell)
                if m:
                    hsn = m.group(1)
                    break
        if not hsn:
            m = re.search(r"\b(\d{6,8})\b", row_text)
            if m:
                hsn = m.group(1)

        desc = ""
        for idx in col_map.get("desc", []):
            if idx < len(r) and r[idx].strip():
                desc = r[idx].strip()
                break
        if not desc and len(r) >= 2:
            cands = [c.strip() for c in r if re.search(r"[A-Za-z]{3,}", c)]
            if cands:
                desc = max(cands, key=len)
        if desc:
            desc = re.sub(r"\s*\bE\.?\s*&\s*O\.?\s*E\.?\s*$", "", desc, flags=re.IGNORECASE).strip()

        overwide = max(0, len(r) - hdr_cols)
        if overwide > 0 and hdr_cols >= 6 and r[-1].strip():
            # Collapse stray blank <td> cells inserted in the numeric tax/total tail (e.g. SK Agencies CGST% 2.5 | '' | 139.5 | 2.5 | 139.5 | 5857.74)
            tail_anchor_cands = col_map.get("taxable") or col_map.get("cgst") or col_map.get("gstrate") or col_map.get("half_gstrate") or []
            tail_start = min(tail_anchor_cands) if tail_anchor_cands else (hdr_cols // 2)
            empty_tail_idxs = [ci for ci in range(tail_start + 1, len(r) - 1) if not str(r[ci] or "").strip()]
            if len(empty_tail_idxs) >= overwide:
                drop_set = set(empty_tail_idxs[:overwide])
                r_compact = [cell for ci, cell in enumerate(r) if ci not in drop_set]
                if len(r_compact) == hdr_cols:
                    tx_cands = [clean_num(r_compact[i]) for i in col_map.get("taxable", []) if i < len(r_compact) and re.search(r"\d", r_compact[i])]
                    tot_cands = [clean_num(r_compact[i]) for i in col_map.get("total", []) if i < len(r_compact) and re.search(r"\d", r_compact[i])]
                    tail_num = tot_cands[-1] if tot_cands else clean_num(r_compact[-1])
                    base_tx = tx_cands[-1] if tx_cands else 0.0
                    if tail_num > 0 and (base_tx <= 0.0 or tail_num >= base_tx * 0.99):
                        r = r_compact
                        overwide = 0

        use_right_shift = False
        unlabelled_taxable_col: Optional[int] = None
        if overwide > 0 and hdr_cols >= 6 and r[-1].strip():
            tot_cols = col_map.get("total", [])
            gr_cols = col_map.get("gstrate", [])
            has_pct_shift = any(
                idx < len(r) and "%" not in r[idx] and (idx + overwide) < len(r) and "%" in r[idx + overwide]
                for idx in gr_cols
            )
            has_tot_shift = bool(tot_cols) and any(
                idx < len(r) and (not r[idx].strip() or clean_num(r[idx]) <= 100.0 or clean_num(r[-1]) > clean_num(r[idx]) * 1.5) and (idx + overwide) == len(r) - 1
                for idx in tot_cols
            )
            use_right_shift = has_pct_shift or has_tot_shift or bool((learned_rules or {}).get("rightAlignOverwideRows"))
        shift_pivot = max(col_map.get("qty") or col_map.get("desc") or col_map.get("hsn") or [hdr_cols // 2])
        # v2.10.28: When header omitted Taxable Amt (overwide == 1, no 'taxable' header, GST% shifted right by 1),
        # pivot right BEFORE GST% ONLY when r[gr_ci] mathematically reconciles with shifted NetAmt - Tax (not BRATE!).
        if overwide == 1 and use_right_shift and not col_map.get("taxable") and col_map.get("gstrate"):
            gr_ci = min(col_map["gstrate"])
            if (gr_ci + 1) < len(r):
                v_at_gr = clean_num(r[gr_ci])
                v_next_gr = clean_num(r[gr_ci + 1])
                if v_at_gr > 0.0 and not is_supported_gst_rate(v_at_gr) and is_supported_gst_rate(v_next_gr):
                    _sh_cg = clean_num(r[col_map["cgst"][0] + 1]) if (col_map.get("cgst") and col_map["cgst"][0] + 1 < len(r)) else 0.0
                    _sh_sg = clean_num(r[col_map["sgst"][0] + 1]) if (col_map.get("sgst") and col_map["sgst"][0] + 1 < len(r)) else 0.0
                    _sh_ig = clean_num(r[col_map["igst"][0] + 1]) if (col_map.get("igst") and col_map["igst"][0] + 1 < len(r)) else 0.0
                    _sh_tot = clean_num(r[col_map["total"][-1] + 1]) if (col_map.get("total") and col_map["total"][-1] + 1 < len(r)) else clean_num(r[-1])
                    _sh_tax = round2(_sh_cg + _sh_sg + _sh_ig)
                    _exp_tax = round2(v_at_gr * v_next_gr / 100.0)
                    _tot_ok = _sh_tot > 0.0 and abs((v_at_gr + (_sh_tax if _sh_tax > 0 else _exp_tax)) - _sh_tot) <= max(2.0, _sh_tot * 0.02)
                    _tax_ok = _sh_tax == 0.0 or abs(_sh_tax - _exp_tax) <= max(1.0, _exp_tax * 0.05)
                    if _tot_ok and _tax_ok:
                        shift_pivot = gr_ci - 1
                        unlabelled_taxable_col = gr_ci

        eff_r = list(r)
        while len(eff_r) > 1 and not str(eff_r[-1] or "").strip():
            eff_r.pop()
        raw_underwide = max(0, hdr_cols - len(r))
        pad_underwide = max(0, hdr_cols - len(eff_r))
        total_col_set = set(col_map.get("total") or [])
        max_tot_ci = max(total_col_set) if total_col_set else -1
        padded_blank_tot = (
            raw_underwide == 0
            and 1 <= pad_underwide <= 2
            and max_tot_ci >= pad_underwide
            and max_tot_ci < len(r)
            and not str(r[max_tot_ci] or "").strip()
            and re.search(r"\d", str(r[max_tot_ci - pad_underwide] or "")) is not None
        )
        underwide = pad_underwide if (raw_underwide == 0 and padded_blank_tot) else raw_underwide
        use_left_shift = False
        underwide_tax_delta = 0
        underwide_tot_delta = 0
        underwide_anchor_col = 0
        use_samewidth_right_shift = False
        samewidth_anchor_col = 0
        samewidth_extra_disc = 0.0
        taxable_cols_all = col_map.get("taxable") or []
        min_taxable_col = min(taxable_cols_all) if taxable_cols_all else (hdr_cols - 4)
        rate_cols_all = col_map.get("rate") or []
        min_rate_col = min(rate_cols_all) if rate_cols_all else min_taxable_col

        def _probe_shifted_row(anc: int, delta_tx: int, delta_tot: int) -> Tuple[float, float, float, float, float, float, float]:
            def _p_num(col_keys: Tuple[str, ...], dt_tx: int, dt_tot: int) -> float:
                for ck in col_keys:
                    for ci in col_map.get(ck, []):
                        eff_d = dt_tot if ci in total_col_set else (dt_tx if ci >= anc else 0)
                        eff_i = ci + eff_d
                        if 0 <= eff_i < len(r) and "%" not in r[eff_i] and re.search(r"\d", r[eff_i]):
                            nums_p = parse_nums_in_cell(r[eff_i])
                            if nums_p:
                                return nums_p[-1]
                return 0.0

            def _p_rate(dt_tx: int) -> float:
                for ci in col_map.get("gstrate", []):
                    eff_i = (ci + dt_tx) if ci >= anc else ci
                    if 0 <= eff_i < len(r) and re.search(r"\d", r[eff_i]):
                        nums_p = parse_nums_in_cell(r[eff_i])
                        if nums_p and is_supported_gst_rate(nums_p[0]):
                            return nums_p[0]
                return 0.0

            return (
                _p_num(("taxable",), delta_tx, delta_tot),
                _p_rate(delta_tx),
                _p_num(("cgst",), delta_tx, delta_tot),
                _p_num(("sgst",), delta_tx, delta_tot),
                _p_num(("igst",), delta_tx, delta_tot),
                _p_num(("total",), delta_tx, delta_tot),
                _p_num(("gross",), 0, 0),
            )

        if 1 <= underwide <= 2 and hdr_cols >= 6 and eff_r and eff_r[-1].strip() and taxable_cols_all and total_col_set:
            shift_anchors = [min_taxable_col]
            if min_rate_col < min_taxable_col:
                shift_anchors.append(min_rate_col)

            for s_anchor in shift_anchors:
                u_tx, _, u_cg, u_sg, u_ig, u_lt, _ = _probe_shifted_row(s_anchor, 0, 0)
                u_tax = round2(u_cg + u_sg + u_ig)
                u_fault = (
                    (u_lt <= 0)
                    or abs(u_cg - u_sg) > 0.10
                    or (u_tx > 0 and u_tax > u_tx * 0.42)
                    or (u_tx > 0 and u_lt > 0 and abs((u_tx + u_tax) - u_lt) > max(1.50, u_tx * 0.02))
                )

                delta_candidates = [(-underwide, -underwide)]
                if underwide == 2:
                    delta_candidates.append((-1, -2))

                if u_fault:
                    for cand_tx_d, cand_tot_d in delta_candidates:
                        s_tx, s_gr, s_cg, s_sg, s_ig, s_lt, _ = _probe_shifted_row(s_anchor, cand_tx_d, cand_tot_d)
                        s_tax = round2(s_cg + s_sg + s_ig)
                        s_split_ok = (s_ig > 0 and s_cg == 0 and s_sg == 0) or (s_cg == 0 and s_sg == 0) or abs(s_cg - s_sg) <= 0.05
                        s_rate_ok = (s_gr == 0 and s_tax == 0) or (s_gr > 0 and abs(s_tax - s_tx * s_gr / 100.0) <= max(0.75, s_tx * 0.015))
                        s_lt_ok = s_lt > 0 and abs((s_tx + s_tax) - s_lt) <= max(1.50, s_tx * 0.02)
                        if s_tx > 0 and s_split_ok and s_rate_ok and s_lt_ok:
                            use_left_shift = True
                            underwide_tax_delta = cand_tx_d
                            underwide_tot_delta = cand_tot_d
                            underwide_anchor_col = s_anchor
                            break
                if use_left_shift:
                    break

        if overwide == 0 and underwide == 0 and hdr_cols >= 6 and taxable_cols_all and total_col_set and max_tot_ci == len(r) - 1:
            u_tx, _, u_cg, u_sg, u_ig, u_lt, s_grs = _probe_shifted_row(min_taxable_col, 0, 0)
            u_tax = round2(u_cg + u_sg + u_ig)
            u_fault = (
                (u_lt <= 0)
                or abs(u_cg - u_sg) > 0.10
                or (u_tx > 0 and u_tax > u_tx * 0.42)
                or (u_tx > 0 and u_lt > 0 and abs((u_tx + u_tax) - u_lt) > max(1.50, u_tx * 0.02))
            )
            if u_fault:
                s_tx, s_gr, s_cg, s_sg, s_ig, s_lt, _ = _probe_shifted_row(min_taxable_col, 1, 1)
                s_tax = round2(s_cg + s_sg + s_ig)
                s_split_ok = (s_ig > 0 and s_cg == 0 and s_sg == 0) or abs(s_cg - s_sg) <= 0.05
                s_rate_ok = s_gr > 0 and abs(s_tax - s_tx * s_gr / 100.0) <= max(0.75, s_tx * 0.015)
                s_lt_ok = s_lt > 0 and abs((s_tx + s_tax) - s_lt) <= max(1.50, s_tx * 0.02)
                dropped_tot_edge = (s_lt == 0.0 and (max_tot_ci + 1) >= len(r) and (u_tx == 0.0 or s_grs > s_tx or s_tx > u_tx))
                if s_tx > 0 and s_tax > 0 and s_split_ok and s_rate_ok and (s_lt_ok or dropped_tot_edge):
                    use_samewidth_right_shift = True
                    samewidth_anchor_col = min_taxable_col
                    samewidth_extra_disc = u_tx if u_tx > 0 else 0.0

        def _row_idx(idx: int) -> int:
            if use_samewidth_right_shift and idx >= samewidth_anchor_col:
                return idx + 1
            if use_right_shift and idx > shift_pivot and (idx + overwide) < len(r):
                return idx + overwide
            if use_left_shift and idx >= underwide_anchor_col:
                d = underwide_tot_delta if idx in total_col_set else underwide_tax_delta
                if (idx + d) >= 0:
                    return idx + d
            return idx

        def _skip_underwide_disc(idx: int) -> bool:
            return use_left_shift and (underwide_anchor_col + underwide_tax_delta) <= idx < underwide_anchor_col

        def pick_num(key: str) -> float:
            indices = [_row_idx(i) for i in col_map.get(key, [])]
            if key in ("taxable", "cgst", "sgst", "igst", "total", "tax_amt", "gross", "disc"):
                for idx in indices:
                    if idx < len(r) and "%" not in r[idx] and re.search(r"\d", r[idx]):
                        m_sp = re.fullmatch(r"\s*(?:₹|Rs\.?|INR)?\s*([0-9]{1,3}(?:,[0-9]{2,3})*|\d{3,})\s+(\d{2})\s*", r[idx].strip(), re.IGNORECASE)
                        if m_sp and "." not in r[idx]:
                            big = m_sp.group(1).replace(",", "")
                            return float(f"{big}.{m_sp.group(2)}")
                        nums = parse_nums_in_cell(r[idx])
                        if nums:
                            return nums[-1]
            for idx in indices:
                if idx < len(r) and re.search(r"\d", r[idx]):
                    nums = parse_nums_in_cell(r[idx])
                    if nums:
                        return nums[-1]
            return 0.0

        def pick_first_num(key: str) -> Tuple[float, str]:
            first_zero = None
            for raw_idx in col_map.get(key, []):
                idx = _row_idx(raw_idx)
                if idx < len(r) and re.search(r"\d", r[idx]):
                    raw_cell = str(r[idx] or "").strip()
                    # General slash-compound quantity cell (e.g. Case/Pcs "0/6", Box/Nos "0/12", Cs/Ea "1/0")
                    if key == "qty":
                        m_slash = re.fullmatch(r"(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)", raw_cell)
                        if m_slash:
                            q_left = float(m_slash.group(1))
                            q_right = float(m_slash.group(2))
                            u_left, u_right = "", ""
                            hdr_raw = ((hdr1_filled[raw_idx] if raw_idx < len(hdr1_filled) else "") + " " + (hdr2[raw_idx] if raw_idx < len(hdr2) else "")).strip()
                            m_hu = re.search(r"([A-Za-z]{2,8})\s*/\s*([A-Za-z]{2,8})", hdr_raw)
                            if m_hu:
                                u_left = m_hu.group(1).strip().upper()
                                u_right = m_hu.group(2).strip().upper()
                            if q_left == 0.0 and q_right > 0.0:
                                return q_right, u_right or "PCS"
                            if q_left > 0.0 and q_right == 0.0:
                                return q_left, u_left or "CASE"
                            if q_left > 0.0 and q_right > 0.0:
                                _rt_probe = pick_num("rate")
                                _gr_probe = pick_num("gross")
                                if _rt_probe > 0.0 and _gr_probe > 0.0:
                                    _e_l = abs(round2(q_left * _rt_probe) - _gr_probe)
                                    _e_r = abs(round2(q_right * _rt_probe) - _gr_probe)
                                    if _e_r < _e_l:
                                        return q_right, u_right or "PCS"
                                    if _e_l <= 0.50:
                                        return q_left, u_left or "CASE"
                                    _q_infer = round(_gr_probe / _rt_probe, 2)
                                    if abs(_q_infer - round(_q_infer)) <= 0.02 and _q_infer > 0:
                                        return float(round(_q_infer)), u_right or u_left or "PCS"
                                return q_left, u_left or "CASE"
                    nums = parse_nums_in_cell(raw_cell)
                    m_u = re.search(r"\d\s*([A-Za-z]{1,6})\b", raw_cell)
                    sub_u = ""
                    if not m_u and key == "qty" and raw_idx < len(hdr2):
                        h_tok = hdr2[raw_idx].strip()
                        if re.fullmatch(r"[a-z]{1,6}", h_tok) and h_tok not in ("qty", "na"):
                            sub_u = h_tok.capitalize() if len(h_tok) > 2 else h_tok.upper()
                    if nums:
                        val = nums[0]
                        u_txt = m_u.group(1).strip() if m_u else sub_u
                        if key == "qty" and len(col_map.get(key, [])) > 1 and val == 0.0:
                            if first_zero is None:
                                first_zero = (val, u_txt)
                            continue
                        if key == "qty" and not u_txt and raw_idx < len(hdr1_filled):
                            h_u = hdr1_filled[raw_idx].strip().upper()
                            if h_u in ("BOX", "PCS", "CS", "EA", "EACH", "NOS"):
                                u_txt = h_u
                        return val, u_txt
            return first_zero if first_zero is not None else (0.0, "")

        qty, qty_unit = pick_first_num("qty")
        free_qty, free_unit = pick_first_num("free_qty")
        unit = ""
        for raw_idx in col_map.get("unit", []):
            idx = _row_idx(raw_idx)
            if idx < len(r) and r[idx].strip():
                unit = r[idx].strip()
                break
        if not unit:
            unit = qty_unit or free_unit
        rate_price = pick_num("rate")
        gross = pick_num("gross")
        disc_parts = []
        disc_pct_vals = []
        for raw_d_idx in col_map.get("disc", []):
            if _skip_underwide_disc(raw_d_idx):
                continue
            d_idx = _row_idx(raw_d_idx)
            if d_idx < len(r) and re.search(r"\d", r[d_idx]):
                cell_d = r[d_idx].strip()
                nums = parse_nums_in_cell(cell_d)
                if not nums:
                    continue
                # v2.10.28: Handle combined "% + Amount" discount cells like "3.00% 6.86" (Reckitt/Siddaganga Sch Amt)
                m_dp = re.search(r"\(?\s*(\d+(?:\.\d+)?)\s*%\s*\)?", cell_d)
                if m_dp:
                    disc_pct_vals.append(clean_num(m_dp.group(1)))
                    stripped_d = cell_d[:m_dp.start()] + " " + cell_d[m_dp.end():]
                    extra_d_nums = parse_nums_in_cell(stripped_d)
                    if extra_d_nums:
                        disc_parts.append(extra_d_nums[-1])
                else:
                    disc_parts.append(nums[-1])
        for raw_dp_idx in col_map.get("disc_pct", []):
            if _skip_underwide_disc(raw_dp_idx):
                continue
            dp_idx = _row_idx(raw_dp_idx)
            if dp_idx < len(r) and re.search(r"\d", r[dp_idx]):
                nums = parse_nums_in_cell(r[dp_idx])
                if nums:
                    disc_pct_vals.append(nums[-1])
        disc = round2(sum(disc_parts))
        taxable = pick_num("taxable")
        if taxable == 0.0 and unlabelled_taxable_col is not None and unlabelled_taxable_col < len(r):
            taxable = clean_num(r[unlabelled_taxable_col])
        if use_samewidth_right_shift and samewidth_extra_disc > 0 and gross > 0 and abs((gross - disc - samewidth_extra_disc) - taxable) <= 0.50:
            disc = round2(disc + samewidth_extra_disc)
        if disc < 0 and gross > 0:
            if taxable == 0.0 or abs((gross - abs(disc)) - taxable) <= 0.50:
                disc = abs(disc)
        if taxable == 0.0 and gross > 0:
            taxable = round2(gross - disc)
        gst_rate = 0.0
        combined_tax_from_rate_cell = 0.0
        saw_unsupported_raw_rate = False
        for raw_gr_idx in col_map.get("gstrate", []):
            gr_idx = _row_idx(raw_gr_idx)
            if gr_idx < len(r) and re.search(r"\d", r[gr_idx]):
                gr_cell = r[gr_idx]
                m_pct = re.search(r"(\d+(?:\.\d+)?)\s*%", gr_cell)
                if m_pct:
                    pct_val = clean_num(m_pct.group(1))
                    if is_supported_gst_rate(pct_val):
                        gst_rate = pct_val
                    # Catch combined GST cells like "₹ 17.86 (5%)" where the amount precedes (pct%)
                    stripped_pct = gr_cell[:m_pct.start()] + " " + gr_cell[m_pct.end():]
                    extra_nums = parse_nums_in_cell(stripped_pct)
                    if extra_nums:
                        combined_tax_from_rate_cell = extra_nums[-1]
                else:
                    nums_gr = parse_nums_in_cell(gr_cell)
                    if nums_gr:
                        cand_gr = nums_gr[0]
                        if is_supported_gst_rate(cand_gr):
                            gst_rate = cand_gr
                        else:
                            saw_unsupported_raw_rate = True
                if gst_rate > 0 or "%" in gr_cell:
                    break
        # Repair 1-column right shift (e.g. Nakul BRATE '809.52' lands in GST% while '5.0%' lands in DIS%)
        # ONLY when the table actually has a combined GST% column (not separate CGST%/SGST% half_gstrate columns,
        # otherwise Pharma Disc% like 6% gets falsely stolen as GST% before half_gstrate 2.5%+2.5%=5% runs!).
        if (gst_rate == 0.0 or saw_unsupported_raw_rate) and col_map.get("gstrate") and "half_gstrate" not in col_map and col_map.get("disc_pct"):
            for raw_dp_idx in col_map.get("disc_pct", []):
                dp_idx = _row_idx(raw_dp_idx)
                if dp_idx < len(r):
                    m_dp_pct = re.search(r"(\d+(?:\.\d+)?)\s*%", r[dp_idx])
                    if m_dp_pct:
                        cand_pct = clean_num(m_dp_pct.group(1))
                        if cand_pct > 0 and is_supported_gst_rate(cand_pct):
                            gst_rate = cand_pct
                            disc_pct_vals = []
                            break
        if gst_rate > 40.0 and not is_supported_gst_rate(gst_rate):
            gst_rate = 0.0
        if gst_rate == 0.0 and "half_gstrate" in col_map:
            hr, _ = pick_first_num("half_gstrate")
            if hr in (0, 0.125, 0.5, 0.75, 1.5, 2.5, 3, 3.75, 6, 9, 14, 20):
                gst_rate = round2(hr * 2.0)
        def _pick_tax_amt_and_rate(key: str) -> Tuple[float, float]:
            """Extract tax amount + optional inline rate from cells like '₹ 18.10 (2.5%)' or '9.00% 24.71'."""
            for raw_idx in col_map.get(key, []):
                idx = _row_idx(raw_idx)
                if idx < len(r) and re.search(r"\d", r[idx]):
                    cell = r[idx].strip()
                    m_pct = re.search(r"\(?\s*(\d+(?:\.\d+)?)\s*%\s*\)?", cell)
                    pct_v = clean_num(m_pct.group(1)) if m_pct else 0.0
                    stripped = (cell[:m_pct.start()] + " " + cell[m_pct.end():]) if m_pct else cell
                    m_sp = re.fullmatch(r"\s*(?:₹|Rs\.?|INR)?\s*([0-9]{1,3}(?:,[0-9]{2,3})*|\d{3,})\s+(\d{2})\s*", stripped.strip(), re.IGNORECASE)
                    if m_sp and "." not in stripped:
                        big = m_sp.group(1).replace(",", "")
                        return float(f"{big}.{m_sp.group(2)}"), pct_v
                    nums = parse_nums_in_cell(stripped)
                    if nums:
                        return nums[-1], pct_v
                    nums_raw = parse_nums_in_cell(cell)
                    if nums_raw and not m_pct:
                        return nums_raw[-1], 0.0
            return 0.0, 0.0

        cgst, cg_inline_pct = _pick_tax_amt_and_rate("cgst")
        sgst, sg_inline_pct = _pick_tax_amt_and_rate("sgst")
        igst, ig_inline_pct = _pick_tax_amt_and_rate("igst")
        if gst_rate == 0.0:
            if ig_inline_pct > 0 and is_supported_gst_rate(ig_inline_pct):
                gst_rate = ig_inline_pct
            elif (cg_inline_pct > 0 or sg_inline_pct > 0):
                comb_inline = round2(cg_inline_pct + sg_inline_pct if (cg_inline_pct > 0 and sg_inline_pct > 0) else 2.0 * (cg_inline_pct or sg_inline_pct))
                if is_supported_gst_rate(comb_inline):
                    gst_rate = comb_inline
        combined_tax_col = pick_num("tax_amt")
        if combined_tax_col == 0.0 and combined_tax_from_rate_cell > 0.0:
            combined_tax_col = combined_tax_from_rate_cell
        tax_from_combined = False
        if cgst == 0.0 and sgst == 0.0 and igst == 0.0 and combined_tax_col > 0:
            half = _equal_local_tax_half(taxable, gst_rate, combined_tax_col)
            cgst = half
            sgst = half
            tax_from_combined = True
        line_total = pick_num("total")
        if "uob" in col_map and "box_qty" in col_map and rate_price > 0.0:
            uob_v = pick_num("uob")
            box_v = pick_num("box_qty")
            pcs_v = pick_num("pcs_qty")
            if uob_v > 1.0 and (box_v > 0.0 or pcs_v > 0.0):
                expanded_qty = round2(box_v * uob_v + pcs_v)
                tgt_lt = line_total if line_total > 0.0 else taxable
                if expanded_qty > qty and tgt_lt > 0.0:
                    mult_cands = [1.0, 1.05, 1.12, 1.18, 1.28]
                    if gst_rate > 0.0:
                        mult_cands.append(1.0 + gst_rate / 100.0)
                    elif cgst > 0.0 and abs(cgst - sgst) <= 0.01 and round2(cgst + sgst) in (3, 5, 12, 18, 28, 40):
                        mult_cands.append(1.0 + (cgst + sgst) / 100.0)
                    exp_base = round2(expanded_qty * rate_price - disc)
                    cur_base = round2(qty * rate_price - disc)
                    best_exp_err = min(abs(round2(exp_base * m) - tgt_lt) for m in mult_cands)
                    best_cur_err = min(abs(round2(cur_base * m) - tgt_lt) for m in mult_cands) if cur_base > 0 else tgt_lt
                    if best_exp_err <= max(2.0, tgt_lt * 0.015) and best_cur_err > max(5.0, tgt_lt * 0.15):
                        qty = expanded_qty
                        if not unit or unit.upper() in ("BOX", "BOXES", "CASE", "CS"):
                            unit = "PCS"
        net_unit_price = pick_num("net_price")
        # Recover total when "<int> case <suffix>" or leading-digit drop corrupts total (e.g. "100 case 500.00" vs 150*50=7500.00, "₹ 799.52" vs 2*2399.76=4799.52)
        tot_cols_meta = [_row_idx(i) for i in col_map.get("total", [])]
        raw_tot_cell = r[tot_cols_meta[0]] if (tot_cols_meta and tot_cols_meta[0] < len(r)) else ""
        is_incl_col = any(idx < len(hdr1_filled) and "incl" in hdr1_filled[idx] for idx in col_map.get("total", []))
        if qty > 0 and line_total > 0:
            lt_sfx = f"{line_total:.2f}"
            has_case_noise = bool(re.search(r"\b\d+\s*case\b", raw_tot_cell, re.IGNORECASE))
            unit_candidates = [net_unit_price, (round2(rate_price - disc) if rate_price > disc > 0 else 0.0), rate_price]
            for unit_cand in unit_candidates:
                if unit_cand <= 0:
                    continue
                qr_prod = round2(qty * unit_cand)
                qr_str = f"{qr_prod:.2f}"
                if qr_prod > line_total + 1.0 and (
                    (has_case_noise and qr_str.endswith(lt_sfx))
                    or (is_incl_col and qr_str.endswith(lt_sfx) and len(lt_sfx) >= 5)
                    or (has_case_noise and is_incl_col and qr_prod > line_total * 2.0)
                ):
                    line_total = qr_prod
                    break
        if disc == 0.0 and disc_pct_vals and qty > 0 and rate_price > 0:
            dpct = disc_pct_vals[0]
            if 0.0 < dpct < 100.0:
                cand_disc = round2(qty * rate_price * dpct / 100.0)
                target_tx = taxable if taxable > 0 else line_total
                if target_tx > 0 and abs((qty * rate_price - cand_disc) - target_tx) <= max(1.50, target_tx * 0.01):
                    disc = cand_disc

        # Handle Tally <br>-merged trailing discount/tax/round-off ledger lines inside the last item row
        tot_indices = [_row_idx(i) for i in col_map.get("total", [])]
        if tot_indices and tot_indices[0] < len(r):
            raw_tot_nums = parse_nums_in_cell(r[tot_indices[0]])
            _ledger_tok_re = (
                r"(?:(?:less\s*[:\-]?\s*)?(?:discount(?:\s+allowed)?|trade\s+disc(?:ount)?|cash\s+disc(?:ount)?)"
                r"|(?:(?:output|input)\s+)?(?:c[\s\-]?gst|s[\s\-]?gst|i[\s\-]?gst)"
                r"|round\s*[-]?\s*off)"
            )
            m_ledgers = re.search(
                rf"(?:\s+{_ledger_tok_re}){{1,5}}\s*$",
                desc,
                re.IGNORECASE,
            )
            if m_ledgers and len(raw_tot_nums) >= 2:
                toks = re.findall(_ledger_tok_re, m_ledgers.group(0), re.IGNORECASE)
                if len(raw_tot_nums) >= 1 + len(toks):
                    taxable = raw_tot_nums[0]
                    line_total = 0.0
                    ledger_vals = raw_tot_nums[-len(toks):]
                    for tok, num in zip(toks, ledger_vals):
                        tl = re.sub(r"[\s\-:]+", "", tok.lower())
                        if "disc" in tl:
                            footer_hints["preTaxDiscount"] = round2(footer_hints.get("preTaxDiscount", 0.0) + abs(num))
                        elif "cgst" in tl:
                            footer_hints["cgstTotal"] = round2(footer_hints.get("cgstTotal", 0.0) + num)
                        elif "sgst" in tl:
                            footer_hints["sgstTotal"] = round2(footer_hints.get("sgstTotal", 0.0) + num)
                        elif "igst" in tl:
                            footer_hints["igstTotal"] = round2(footer_hints.get("igstTotal", 0.0) + num)
                        elif "round" in tl:
                            footer_hints["roundOff"] = num
                    desc = desc[:m_ledgers.start()].strip()

        if re.match(r"^hsn(?:/sac)?\s*[:\-]?\s*[\d.\s]{4,14}$", desc, re.IGNORECASE):
            # Skip ANVI-style HSN group summary rows (Sr.No == "0" + "HSN: 3306.10.20") even when group subtotal amounts are populated
            h_digits = re.sub(r"[^0-9]", "", desc)
            if 4 <= len(h_digits) <= 8:
                current_hsn = h_digits
            continue
        if not hsn and current_hsn:
            hsn = current_hsn

        explicit_zero_rate = False
        if gst_rate == 0.0:
            for raw_gr_idx in col_map.get("gstrate", []):
                gr_idx = _row_idx(raw_gr_idx)
                if gr_idx < len(r):
                    _gr_s = str(r[gr_idx] or "")
                    if re.fullmatch(r"\s*0+(?:\.0+)?\s*%?\s*", _gr_s) or (
                        re.search(r"(?:^|[\s(])0+(?:\.0+)?\s*%(?:[\s)]|$)", _gr_s)
                        and combined_tax_from_rate_cell == 0.0
                    ):
                        explicit_zero_rate = True
                        break
            if not explicit_zero_rate and "half_gstrate" in col_map:
                saw_hz = False
                for raw_hz_idx in col_map.get("half_gstrate", []):
                    hz_idx = _row_idx(raw_hz_idx)
                    if hz_idx < len(r) and re.fullmatch(r"\s*0+(?:\.0+)?\s*%?\s*", str(r[hz_idx] or "")):
                        saw_hz = True
                if saw_hz and cgst == 0.0 and sgst == 0.0 and igst == 0.0:
                    explicit_zero_rate = True

        if gst_rate == 0.0:
            for idx in col_map.get("cgst", []):
                if idx < len(r):
                    nums = parse_nums_in_cell(r[idx])
                    if ("%" in r[idx] or len(nums) >= 2) and nums and nums[0] in (0, 1.5, 2.5, 6, 9, 14):
                        gst_rate = nums[0] * 2.0
                        if len(nums) >= 2 and cgst == nums[0]:
                            cgst = nums[-1]
                        break

        # Guard Anvi/free promo row where half GST% (2.5/6/9) leaked into taxable/cgst/sgst on an unbilled Free Qty row
        if (
            free_qty > 0.0
            and qty == 0.0
            and rate_price == 0.0
            and (gross == 0.0 or gross == free_qty)
            and (
                (cgst == 0.0 and sgst == 0.0 and igst == 0.0 and taxable in (0.0, 1.5, 2.5, 6.0, 9.0, 14.0) and line_total in (0.0, taxable))
                or (taxable in (1.5, 2.5, 6.0, 9.0, 14.0) and cgst in (0.0, taxable) and sgst in (0.0, taxable) and igst == 0.0 and line_total <= 10.0)
            )
        ):
            if gst_rate == 0.0 and taxable in (1.5, 2.5, 6.0, 9.0, 14.0):
                gst_rate = taxable * 2.0
            taxable = 0.0
            disc = 0.0
            cgst = 0.0
            sgst = 0.0
            igst = 0.0
            line_total = 0.0

        has_explicit_sl_no = any(
            si < len(r) and re.fullmatch(r"\s*[1-9]\d{0,2}\s*", str(r[si] or ""))
            for si in (0, 1)
        )
        is_adj_or_rebate = (
            (in_adjustments_section and (taxable <= 0.0 and (cgst + sgst + igst) <= 0.0))
            or bool(re.search(r"\b(?:ushop\s+rebate|sales\s+based\s+payout|credit\s+adj(?:ustment)?)\b", low))
        ) and taxable == 0.0 and cgst == 0.0 and sgst == 0.0 and igst == 0.0 and qty == 0.0 and free_qty == 0.0
        if is_adj_or_rebate:
            continue
        is_free_promo_row = (
            bool(desc.strip())
            and not re.match(r"^(?:hsn|sac|total|sub\s*total|grand\s*total|net\s*amt|rupees|amount)\b", desc.strip(), re.IGNORECASE)
            and taxable == 0.0
            and line_total == 0.0
            and (cgst + sgst + igst) == 0.0
            and (
                free_qty > 0.0
                or (has_explicit_sl_no and rate_price == 0.0 and gross == 0.0)
            )
        )
        if is_free_promo_row:
            rows.append({
                "description": desc,
                "hsnSac": hsn,
                "quantity": round2(qty if qty > 0 else free_qty),
                "unit": unit,
                "rate": 0.0,
                "discount": 0.0,
                "taxable": 0.0,
                "gstRate": round2(gst_rate),
                "cgst": 0.0,
                "sgst": 0.0,
                "igst": 0.0,
                "cess": 0.0,
                "lineTotal": 0.0,
                "ocrBaseAmount": 0.0,
                "ocrRawGstRate": round2(gst_rate),
                "gstRateSource": "ocr_column" if (gst_rate > 0 or explicit_zero_rate) else "default_zero",
                "rowKind": "FreeZeroValue",
                "_raw_amt_only": 0.0,
                "_tax_from_combined": False,
                "_explicit_zero_rate": explicit_zero_rate,
            })
            continue

        # Recover pen-obscured / blank Total cell on priced HSN rows (e.g. Metro handwritten 'No Stock not Exit' over 280.80)
        # ONLY when the raw total cell contains ZERO digits (never alters explicit '0.00' free/promo rows!).
        if line_total == 0.0 and taxable == 0.0 and qty > 0 and hsn and len(hsn) >= 4:
            _raw_tot_s = " ".join(str(r[_row_idx(ci)] or "") for ci in col_map.get("total", []) if _row_idx(ci) < len(r)).strip()
            if not re.search(r"\d", _raw_tot_s):
                _u_p = net_unit_price if net_unit_price > 0 else (round2(rate_price - disc) if rate_price > disc > 0 else rate_price)
                if _u_p > 0:
                    line_total = round2(qty * _u_p)

        if taxable == 0.0 and line_total == 0.0 and (cgst + sgst + igst) == 0.0:
            continue
        if not desc.strip() and qty == 0.0 and rate_price == 0.0 and not hsn and re.search(r"\b(?:total|amount|rupees|words|payable)\b", low):
            continue

        raw_amt_only = 0.0
        if taxable == 0.0 and line_total > 0 and (cgst + sgst + igst) > 0:
            cand_qty_tx = round2(qty * rate_price - disc) if (qty > 0 and rate_price > 0) else 0.0
            if cand_qty_tx > 0 and abs(cand_qty_tx + cgst + sgst + igst - line_total) <= 0.25:
                taxable = cand_qty_tx
            else:
                taxable = round2(line_total - (cgst + sgst + igst))
        elif taxable == 0.0 and line_total > 0 and gst_rate > 0:
            raw_amt_only = line_total
            taxable = round2(line_total / (1.0 + gst_rate / 100.0))
            tax_amt = round2(line_total - taxable)
            if cgst == 0.0 and sgst == 0.0 and igst == 0.0:
                cgst = round2(tax_amt / 2.0)
                sgst = round2(tax_amt - cgst)
        elif taxable == 0.0 and line_total > 0 and gst_rate == 0.0 and (cgst + sgst + igst) == 0.0:
            # 0%-GST / NIL-tax / Bill of Supply amount-only line: Amount == Taxable
            taxable = round2(line_total)

        if taxable > 0 and gst_rate > 0 and cgst == 0.0 and sgst == 0.0 and igst == 0.0:
            tax_amt = round2(taxable * gst_rate / 100.0)
            cgst = round2(tax_amt / 2.0)
            sgst = round2(tax_amt - cgst)
        if line_total == 0.0 and taxable > 0:
            line_total = round2(taxable + cgst + sgst + igst)
        if gst_rate == 0.0 and taxable > 0 and (cgst + sgst + igst) > 0:
            est_rate = ((cgst + sgst + igst) / taxable) * 100.0
            for std in (0.1, 0.25, 1.0, 1.5, 3.0, 5.0, 6.0, 7.5, 12.0, 18.0, 28.0, 40.0):
                tol_r = 0.08 if std < 2.0 else 0.6
                if abs(est_rate - std) <= tol_r:
                    gst_rate = float(std)
                    break

        # Repair 1-digit OCR slip on row taxable (e.g. f6d6492c '1534.94' vs '1534.54') against netTotal - tax & GST%
        if taxable > 0 and line_total > 0 and gst_rate > 0 and (cgst + sgst + igst) > 0:
            row_tax_only = round2(cgst + sgst + igst)
            if abs((taxable + row_tax_only) - line_total) > 0.05:
                cand_tx = round2(line_total - row_tax_only)
                if cand_tx > 0 and abs((cand_tx * gst_rate / 100.0) - row_tax_only) <= 0.05:
                    s_old_t = f"{taxable:.2f}"
                    s_new_t = f"{cand_tx:.2f}"
                    if len(s_old_t) == len(s_new_t) and sum(a != b for a, b in zip(s_old_t, s_new_t)) == 1:
                        taxable = cand_tx

        # Case/Box vs per-piece rate (e.g. Inv Qty = 1 CS, Rate = 0.86/pc, Gross Amount = 831.16, Disc = 165.40 -> Taxable = 665.76)
        if qty > 0 and gross > 0 and abs((gross - disc) - taxable) <= 0.25 and rate_price > 0 and abs((qty * rate_price) - gross) > max(1.0, gross * 0.02):
            rate_price = round2(gross / qty)

        # Per-unit discount (e.g. METRO Bill of Supply: Qty = 3, Price = 1820, Discount = 593.04/unit -> Taxable = 3680.88)
        if qty > 1 and disc > 0 and rate_price > 0 and taxable > 0 and abs((qty * rate_price - disc) - taxable) > max(1.5, taxable * 0.01):
            if abs((qty * (rate_price - disc)) - taxable) <= max(1.0, taxable * 0.005):
                disc = round2(disc * qty)

        if line_total < 0 and taxable <= 0 and qty <= 0 and rate_price <= 0:
            continue

        rows.append({
            "description": desc,
            "hsnSac": hsn,
            "quantity": round2(qty),
            "unit": unit,
            "rate": round2(rate_price),
            "discount": round2(disc),
            "taxable": round2(taxable),
            "gstRate": round2(gst_rate),
            "cgst": round2(cgst),
            "sgst": round2(sgst),
            "igst": round2(igst),
            "cess": 0.0,
            "lineTotal": round2(line_total),
            "ocrBaseAmount": round2(raw_amt_only if raw_amt_only > 0 else (taxable or line_total)),
            "ocrRawGstRate": round2(gst_rate),
            "gstRateSource": "explicit_zero" if (explicit_zero_rate and gst_rate == 0.0) else ("ocr_column" if gst_rate > 0 else "default_zero"),
            "rowKind": "Item",
            "_raw_amt_only": raw_amt_only,
            "_tax_from_combined": tax_from_combined,
            "_explicit_zero_rate": explicit_zero_rate,
        })

    # Detect MARG ERP half-rate SGST/CGST columns (e.g. 2.50 / 9.00 in SGST/CGST columns on tax-inclusive items)
    if rows and "taxable" not in col_map and "cgst" in col_map and "sgst" in col_map:
        half_rate_hits = 0
        rate_eligible = 0
        for rw in rows:
            cg_v, sg_v, lt_v = rw["cgst"], rw["sgst"], rw["lineTotal"]
            if (cg_v > 0 or sg_v > 0) and lt_v > 0:
                rate_eligible += 1
                comb = round2(cg_v + sg_v)
                if abs(cg_v - sg_v) <= 0.01 and any(abs(comb - s) <= 0.05 for s in (0, 3, 5, 12, 18, 28, 40)):
                    q_v, r_v, d_v = rw["quantity"], rw["rate"], rw["discount"]
                    if q_v > 0 and r_v > 0:
                        incl_est = round2((q_v * r_v - d_v) * (1.0 + comb / 100.0))
                        excl_diff = abs(((q_v * r_v - d_v) + cg_v + sg_v) - lt_v)
                        if abs(incl_est - lt_v) <= max(2.0, lt_v * 0.015) and excl_diff > 2.0:
                            half_rate_hits += 1
        if rate_eligible > 0 and half_rate_hits * 2 >= rate_eligible:
            for rw in rows:
                comb = round2(rw["cgst"] + rw["sgst"])
                lt_v = rw["lineTotal"]
                if lt_v > 0 and comb > 0:
                    rw["gstRate"] = comb
                    tx_v = round2(lt_v / (1.0 + comb / 100.0))
                    half = _equal_local_tax_half(tx_v, comb, round2(lt_v - tx_v))
                    if abs((tx_v + 2.0 * half) - lt_v) <= 0.02:
                        tx_v = round2(lt_v - 2.0 * half)
                    rw["taxable"] = tx_v
                    rw["cgst"] = half
                    rw["sgst"] = half
                elif lt_v == 0.0 and comb > 0 and abs(rw["cgst"] - rw["sgst"]) <= 0.01:
                    rw["gstRate"] = comb
                    rw["taxable"] = 0.0
                    rw["cgst"] = 0.0
                    rw["sgst"] = 0.0
                    rw["igst"] = 0.0
                    rw["rowKind"] = "FreeZeroValue"

    # Drop Nandi/HUL combo parent header row "(With Free Product)" when immediately followed by the billed line with equal taxable
    if len(rows) >= 2:
        filtered_combo: List[Dict[str, Any]] = []
        skip_next_check = False
        for i, rw in enumerate(rows):
            desc_low = str(rw.get("description") or "").lower()
            is_free_banner = (
                "(with free" in desc_low
                and rw.get("rate", 0.0) == 0.0
                and rw.get("cgst", 0.0) == 0.0
                and rw.get("sgst", 0.0) == 0.0
            )
            is_combo_hdr = (
                i + 1 < len(rows)
                and rw.get("taxable", 0.0) > 0.0
                and rows[i + 1].get("taxable", 0.0) > 0.0
                and abs(rw["taxable"] - rows[i + 1]["taxable"]) <= 0.50
                and rows[i + 1].get("gstRate", 0.0) > 0.0
                and (
                    is_free_banner
                    or (
                        (not rw.get("hsnSac") or not rows[i + 1].get("hsnSac") or rw["hsnSac"] == rows[i + 1]["hsnSac"])
                        and (
                            "(with free" in desc_low
                            or (rw.get("gstRate", 0.0) == 0.0 and rw.get("cgst", 0.0) == 0.0 and rw.get("sgst", 0.0) == 0.0 and rw.get("rate", 0.0) == 0.0)
                        )
                    )
                )
            )
            if is_combo_hdr:
                continue
            filtered_combo.append(rw)
        rows = filtered_combo

    return rows, footer_hints


_PARTY_NOISE_PREFIX_RE = PARTY_NOISE_PREFIX_RE
_ADDRESS_HINT_RE = ADDRESS_HINT_RE


def _strip_md(s: str) -> str:
    s = re.sub(r"[*#`\\]+", "", s or "")
    return re.sub(r"\s+", " ", s).strip()


_BUSINESS_KEYWORD_RE = BUSINESS_KEYWORD_RE


def _clean_party_name(s: str) -> str:
    return clean_party_name_candidate(s)


def extract_party_address_and_pan(
    lines: List[str],
    party_name: str,
    party_gstin: str,
    role: str = "seller",
) -> Tuple[str, str, str]:
    """Extract clean address, 10-char PAN, and 6-digit pincode for Seller or Buyer."""
    clean_lines = [_strip_md(re.sub(r"\|+", " ", ln)) for ln in lines[:85]]
    clean_lines = [ln for ln in clean_lines if ln]
    pan_re = re.compile(r"\b([A-Z]{5}[0-9]{4}[A-Z])\b")
    pin_re = re.compile(r"\b([1-9]\d{5})\b")

    pan = party_gstin[2:12] if len(party_gstin) == 15 else ""
    addr_lines: List[str] = []

    stop_re = re.compile(
        r"^(?:bill\s*no|inv(?:oice)?\s*no|document\s*no|date|dated|gstin|gst\s*(?:no|in)|state\s*(?:name|code)|"
        r"ph(?:one)?\s*no|mob(?:ile)?|email|e-?mail|website|irn|ack|order\s*no|mode\s*of\s*payment|"
        r"bill(?:ed)?\s*to|ship(?:ped)?\s*to|buyer|recipient|consignee|customer|place\s*of\s*supply|"
        r"s\.?\s*no|sr\.?\s*no|sl\.?\s*no|hsn|item\s*name|description|particulars|tax\s*invoice|page\s*\d+)\b",
        re.IGNORECASE,
    )

    def _is_addr_noise(ln: str) -> bool:
        low = ln.lower()
        if any(k in low for k in ("original for", "duplicate for", "triplicate for", "tax invoice", "bill of supply")):
            return True
        if re.fullmatch(r"[\W_]+", ln):
            return True
        return False

    # 1. Explicit "Supplier Address:" / "Shipping Address:" / "Address:" near party role
    role_is_seller = role.lower() == "seller"
    for i, ln in enumerate(clean_lines):
        low = ln.lower()
        if role_is_seller and re.match(r"^(?:supplier|registered)\s+address\s*[:\-]\s*(.+)$", ln, re.IGNORECASE):
            val = re.sub(r"^(?:supplier|registered)\s+address\s*[:\-]\s*", "", ln, flags=re.IGNORECASE).strip(" ,")
            if val:
                addr_lines.append(val)
            break
        if (not role_is_seller) and re.match(r"^(?:billing|shipping|buyer|customer)\s+address\s*[:\-]\s*(.+)$", ln, re.IGNORECASE):
            val = re.sub(r"^(?:billing|shipping|buyer|customer)\s+address\s*[:\-]\s*", "", ln, flags=re.IGNORECASE).strip(" ,")
            if val:
                addr_lines.append(val)
            break

    # 2. Walk after party_name anchor (or before target_gstin) to collect contiguous address lines
    anchor_idx = -1
    name_norm = re.sub(r"[^a-z0-9]", "", (party_name or "").lower())
    if len(name_norm) >= 4:
        for i, ln in enumerate(clean_lines[:55]):
            ln_norm = re.sub(r"[^a-z0-9]", "", ln.lower())
            if name_norm in ln_norm or (len(name_norm) >= 8 and ln_norm in name_norm and len(ln_norm) >= 6):
                anchor_idx = i
                break

    if not addr_lines and anchor_idx >= 0:
        for nxt in clean_lines[anchor_idx + 1:anchor_idx + 7]:
            if _is_addr_noise(nxt):
                continue
            if stop_re.match(nxt) or (len(nxt) <= 3 and not re.search(r"\d", nxt)):
                break
            if party_gstin and party_gstin in re.sub(r"[^A-Z0-9]", "", nxt.upper()):
                break
            if re.search(r"\bpan\s*[:\-]", nxt, re.IGNORECASE) and pan_re.search(nxt.upper()):
                if not pan:
                    pan = pan_re.search(nxt.upper()).group(1)
                break
            cleaned_ln = re.sub(r"^(?:from\s+address|to\s+address|address|registered\s+office)\s*[:\-]\s*", "", nxt, flags=re.IGNORECASE).strip(" ,")
            if cleaned_ln:
                addr_lines.append(cleaned_ln)

    if not addr_lines and party_gstin:
        for i, ln in enumerate(clean_lines[:60]):
            if party_gstin in re.sub(r"[^A-Z0-9]", "", ln.upper()):
                back_cands: List[str] = []
                for b in range(1, 6):
                    if i - b < 0:
                        break
                    prev = clean_lines[i - b]
                    if _is_addr_noise(prev) or stop_re.match(prev):
                        break
                    prev_norm = re.sub(r"[^a-z0-9]", "", prev.lower())
                    if name_norm and (name_norm in prev_norm or prev_norm in name_norm):
                        break
                    back_cands.append(prev.strip(" ,"))
                if back_cands:
                    addr_lines = list(reversed(back_cands))
                break

    # Check printed PAN near party block if not derived from GSTIN
    if not pan:
        scope_start = max(0, anchor_idx) if anchor_idx >= 0 else 0
        scope_end = min(len(clean_lines), (anchor_idx + 12) if anchor_idx >= 0 else 35)
        for ln in clean_lines[scope_start:scope_end]:
            if re.search(r"\b(?:pan|income\s*tax)\b", ln, re.IGNORECASE):
                mp = pan_re.search(ln.upper())
                if mp:
                    pan = mp.group(1)
                    break

    address = ", ".join(dict.fromkeys(x for x in addr_lines if x))
    address = re.sub(r",\s*,+", ", ", address).strip(" ,")[:240]
    m_pin = pin_re.search(address)
    pincode = m_pin.group(1) if m_pin else ""
    return address, pan, pincode


def _extract_party_name_near(lines: List[str], target_gstin: str, role_keywords: Tuple[str, ...], fallback_top: bool, sig_hint: str = "") -> str:
    clean_lines = [_strip_md(ln) for ln in lines[:65]]
    clean_lines = [ln for ln in clean_lines if ln]

    def _with_top_brand_prefix(name: str) -> str:
        if fallback_top and clean_lines:
            top_brand = _clean_party_name(clean_lines[0])
            if (
                top_brand
                and re.fullmatch(r"[A-Z][A-Z0-9&.\-]{2,15}", top_brand)
                and top_brand.lower() not in name.lower()
                and re.match(r"^(?:cash\s+and\s+carry|wholesale|retail|india\s+ltd|private\s+ltd|pvt\.?\s*ltd)\b", name, re.IGNORECASE)
            ):
                return f"{top_brand} {name}"[:120]
        return name

    # 1. Explicit role label on line (e.g. "Party Name : BALAJI..." or "To BALAJI TRADING CO" or "From:\nVEERABHADRESHWARA...")
    for i, ln in enumerate(clean_lines[:55]):
        low = ln.lower()
        if any(noise in low for noise in ("original for", "duplicate for", "triplicate for", "for recipient", "supplier address", "registered address", "shipping address")):
            continue
        m_direct = re.match(r"^(?:to|from|registered\s*name|party\s*name|customer\s*name|buyer\s*name|supplier\s*name|seller\s*name)\.?\s*[:\-]?\s+(.+)$", ln, re.IGNORECASE)
        if m_direct and (
            (fallback_top and low.startswith(("from", "supplier", "seller", "registered")))
            or (not fallback_top and low.startswith(("to", "party", "customer", "buyer")))
        ):
            after = _clean_party_name(m_direct.group(1))
            if after:
                return _with_top_brand_prefix(after)
        if any(k in low for k in role_keywords):
            if ":" in ln:
                after = _clean_party_name(ln.split(":", 1)[1])
                if after:
                    return _with_top_brand_prefix(after)
            for nxt in range(1, 4):
                if i + nxt < len(clean_lines):
                    cand = _clean_party_name(clean_lines[i + nxt])
                    if cand:
                        return _with_top_brand_prefix(cand)

    # 2. Walk near target GSTIN line (scoring seller candidates so business names beat closer street/locality lines)
    if target_gstin:
        sig_norm = re.sub(r"[^A-Z0-9]", "", (sig_hint or "").upper())
        for i, ln in enumerate(clean_lines[:60]):
            if target_gstin in re.sub(r"[^A-Za-z0-9]", "", ln).upper():
                if not fallback_top:
                    for back in range(1, 9):
                        if i - back >= 0:
                            cand = _clean_party_name(clean_lines[i - back])
                            if cand:
                                return cand
                else:
                    seller_cands: List[Tuple[int, str]] = []
                    for back in range(1, 10):
                        if i - back < 0:
                            break
                        prev_low = clean_lines[i - back].lower()
                        if re.match(r"^(?:m/s|bill(?:ed)?\s*to|buyer|ship(?:ped)?\s*to)\b", prev_low):
                            break
                        cand = _clean_party_name(clean_lines[i - back])
                        if cand and not any(re.match(r"^(?:m/s|bill(?:ed)?\s*to|buyer)\b", clean_lines[k].lower()) for k in range(max(0, i - back - 2), i - back)):
                            sc = 0
                            cand_norm = re.sub(r"[^A-Z0-9]", "", cand.upper())
                            if _BUSINESS_KEYWORD_RE.search(cand):
                                sc += 10
                            if sig_norm and (sig_norm in cand_norm or cand_norm in sig_norm):
                                sc += 20
                            if re.fullmatch(r"[A-Z][A-Z0-9&.\-]{2,15}", cand):
                                sc -= 2
                            sc -= back  # prefer closer only as tie-breaker when no stronger keyword/signature
                            seller_cands.append((sc, cand))
                    if seller_cands:
                        seller_cands.sort(key=lambda x: x[0], reverse=True)
                        return _with_top_brand_prefix(seller_cands[0][1])
                if fallback_top:
                    fwd_cands: List[Tuple[int, str]] = []
                    for fwd in range(1, 8):
                        if i + fwd >= len(clean_lines):
                            break
                        nxt_low = clean_lines[i + fwd].lower()
                        if re.match(r"^(?:m/s|bill(?:ed)?\s*to|buyer|ship(?:ped)?\s*to|to\b[:.\-\s]|sn\.?|sl\.?\s*no|sr\.?\s*no|particulars|product(?:\s+name)?|description\s+of\s+goods|item\s+name|hsn(?:/sac)?|qty|quantity)\b", nxt_low):
                            break
                        cand = _clean_party_name(clean_lines[i + fwd])
                        if cand:
                            sc = -fwd
                            cand_norm = re.sub(r"[^A-Z0-9]", "", cand.upper())
                            if _BUSINESS_KEYWORD_RE.search(cand):
                                sc += 10
                            if sig_norm and (sig_norm in cand_norm or cand_norm in sig_norm):
                                sc += 20
                            fwd_cands.append((sc, cand))
                    if fwd_cands:
                        fwd_cands.sort(key=lambda x: x[0], reverse=True)
                        return _with_top_brand_prefix(fwd_cands[0][1])
                else:
                    for fwd in range(1, 4):
                        if i + fwd < len(clean_lines):
                            cand = _clean_party_name(clean_lines[i + fwd])
                            if cand:
                                return _with_top_brand_prefix(cand)

    # 3. Top header fallback for seller
    if fallback_top:
        for idx, ln in enumerate(clean_lines[:10]):
            cand = _clean_party_name(ln)
            if cand:
                if re.fullmatch(r"[A-Z][A-Z0-9&.\-]{2,15}", cand):
                    for nxt_ln in clean_lines[idx + 1:idx + 6]:
                        nxt_cand = _clean_party_name(nxt_ln)
                        if nxt_cand and cand.lower() not in nxt_cand.lower() and re.match(
                            r"^(?:cash\s+and\s+carry|wholesale|retail|india\s+ltd|private\s+ltd|pvt\.?\s*ltd)\b",
                            nxt_cand,
                            re.IGNORECASE,
                        ):
                            return f"{cand} {nxt_cand}"[:120]
                return _with_top_brand_prefix(cand)
    return ""


def _table_party_column_scores(
    tables: Optional[List[List[List[str]]]],
    gstins: List[str],
    sig_seller_hint: str,
) -> Dict[str, Tuple[int, int]]:
    """Score Seller vs Buyer using same-column cell groups in HTML header tables (avoids 2-column line interleaving)."""
    col_scores: Dict[str, Tuple[int, int]] = {}
    if not tables or not gstins:
        return col_scores
    buyer_kw = ("buyer", "bill to", "billed to", "ship to", "shipped to", "recipient", "consignee", "customer", "sold to", "party :", "party:", "fssai no : 0", "fssai no: 0")
    seller_kw = ("seller", "supplier", "from:", "consignor", "registered name", "branch name", "fssai no : 1", "fssai no: 1")
    item_hdr_kw = ("hsn", "taxable", "particulars", "description of goods", "item name", "cgst", "sgst", "igst")

    for mat in tables[:2]:
        if not mat or len(mat) < 2:
            continue
        hdr_blob = " ".join(c for c in mat[0] if c).lower()
        if any(k in hdr_blob for k in item_hdr_kw):
            continue
        col_texts: Dict[int, List[str]] = {}
        gst_locs: Dict[str, Tuple[int, int]] = {}
        for r_idx, row in enumerate(mat):
            for c_idx, cell in enumerate(row):
                txt = _strip_md(str(cell or "")).strip()
                if not txt:
                    continue
                col_texts.setdefault(c_idx, []).append(txt)
                norm_c = re.sub(r"[^A-Za-z0-9]", "", txt).upper()
                for g in gstins:
                    if g in gst_locs:
                        continue
                    pan_p = g[2:12] if len(g) == 15 else g
                    if g in norm_c or (len(pan_p) == 10 and pan_p in norm_c and ("gst" in txt.lower() or "pan" in txt.lower())):
                        gst_locs[g] = (r_idx, c_idx)
        if not gst_locs:
            continue
        min_col = min(c for _, c in gst_locs.values())
        max_col = max(c for _, c in gst_locs.values())
        for g, (_, c_idx) in gst_locs.items():
            grp = list(col_texts.get(c_idx, []))
            # Include right-adjacent metadata columns in split multi-column headers (e.g. col 2 GSTN under col 4 Customer Name)
            if c_idx > min_col:
                for adj_c, adj_lines in col_texts.items():
                    if adj_c > c_idx:
                        grp.extend(adj_lines)
            ctx = " | ".join(grp).lower()
            ctx_norm = re.sub(r"[^A-Z0-9]", "", ctx.upper())
            s_sc, b_sc = 0, 0
            if any(m in ctx for m in buyer_kw) or re.search(r"\bm/s\.?(?:\s|[:\-])", ctx):
                b_sc += 6
            if any(m in ctx for m in seller_kw):
                s_sc += 6
            if sig_seller_hint and sig_seller_hint in ctx_norm:
                s_sc += 6
            if len(gst_locs) >= 2 and max_col > min_col:
                if c_idx == min_col and b_sc == 0:
                    s_sc += 3
                elif c_idx > min_col and s_sc == 0:
                    b_sc += 3
            prev = col_scores.get(g, (0, 0))
            col_scores[g] = (max(prev[0], s_sc), max(prev[1], b_sc))
    return col_scores


def resolve_seller_buyer(
    plain: str,
    gstins: List[str],
    known_client_gstin: Optional[str] = None,
    direction_hint: str = "Auto",
    tables: Optional[List[List[List[str]]]] = None,
    learned_rules: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    upper_lines = [_strip_md(ln) for ln in plain.splitlines() if ln.strip()]
    seller_g = ""
    buyer_g = ""

    sig_seller_hint = ""
    for ln in reversed(upper_lines):
        m_for = re.search(r"\bfor\s+([A-Z][A-Z0-9 &.,'-]{3,})$", ln, re.IGNORECASE)
        if m_for:
            sig_seller_hint = re.sub(r"[^A-Z0-9]", "", m_for.group(1).upper())
            break

    party_hints = (learned_rules or {}).get("partyRoleHints") or {}
    learned_seller_anchors = tuple(str(a).lower() for a in (party_hints.get("sellerAnchors") or []) if str(a).strip())
    learned_buyer_anchors = tuple(str(a).lower() for a in (party_hints.get("buyerAnchors") or []) if str(a).strip())

    col_scores = _table_party_column_scores(tables, gstins, sig_seller_hint)
    scores: Dict[str, Tuple[int, int]] = {}
    for g in gstins:
        if g in col_scores and (col_scores[g][0] != col_scores[g][1]):
            scores[g] = col_scores[g]
            continue
        s_score = col_scores.get(g, (0, 0))[0]
        b_score = col_scores.get(g, (0, 0))[1]
        pan_part = g[2:12] if len(g) == 15 else g
        for idx, ln in enumerate(upper_lines):
            norm_ln = re.sub(r"[^A-Za-z0-9]", "", ln).upper()
            if g in norm_ln or (len(pan_part) == 10 and pan_part in norm_ln and ("gst" in ln.lower() or "pan" in ln.lower())):
                ctx_lines = upper_lines[max(0, idx - 4):idx + 2]
                ctx = " | ".join(ctx_lines).lower()
                ctx_self = ln.lower()
                if re.search(r"company['\u2019]?s\s+gstin", ctx_self):
                    s_score += 8
                elif any(m in ctx for m in ("buyer", "bill to", "billed to", "ship to", "shipped to", "recipient", "consignee", "customer", "sold to", "party :", "party:", "fssai no : 0", "fssai no: 0") + learned_buyer_anchors) or (
                    idx >= 3 and re.search(r"\bm/s\.?(?:\s|[:\-])", ctx)
                ):
                    b_score += 5
                if any(m in ctx for m in ("seller", "supplier", "from:", "consignor", "registered name", "fssai no : 1", "fssai no: 1") + learned_seller_anchors):
                    s_score += 5
                if "tax invoice" in ctx and idx > 5:
                    s_score += 3
                if idx <= 6:
                    s_score += 2
                if sig_seller_hint and any(sig_seller_hint in re.sub(r"[^A-Z0-9]", "", cl.upper()) for cl in ctx_lines):
                    s_score += 4
                break
        scores[g] = (s_score, b_score)

    if len(gstins) == 1:
        g0 = gstins[0]
        ss, bs = scores[g0]
        if bs > ss:
            buyer_g = g0
        else:
            seller_g = g0
    elif len(gstins) >= 2:
        g_sorted_seller = sorted(gstins, key=lambda x: (scores[x][0] - scores[x][1]), reverse=True)
        seller_g = g_sorted_seller[0]
        buyer_g = next((x for x in gstins if x != seller_g), "")

    if known_client_gstin:
        cg, cok, _ = repair_gstin(known_client_gstin)
        if cok and cg in gstins:
            hint = (direction_hint or "Auto").strip().lower()
            if hint == "sales" and seller_g != cg:
                if buyer_g == cg:
                    buyer_g = seller_g
                seller_g = cg
            elif hint == "purchase" and buyer_g != cg:
                if seller_g == cg:
                    seller_g = buyer_g
                buyer_g = cg
            elif hint == "auto" and seller_g == cg:
                ss, bs = scores.get(cg, (0, 0))
                cg_ctx = " ".join(
                    ln for ln in upper_lines[:75]
                    if cg[2:12] in re.sub(r"[^A-Za-z0-9]", "", ln).upper() or cg in re.sub(r"[^A-Za-z0-9]", "", ln).upper()
                )
                is_explicit_sales_sig = False
                if sig_seller_hint and len(sig_seller_hint) >= 5:
                    # Only treat cg as Sales seller if the bottom "For <Firm>" signature actually belongs to cg's nearby name/firm, not to another party.
                    cg_zone_lines = []
                    for i_ln, ln in enumerate(upper_lines[:75]):
                        norm_l = re.sub(r"[^A-Za-z0-9]", "", ln).upper()
                        if cg in norm_l or cg[2:12] in norm_l:
                            cg_zone_lines.extend(upper_lines[max(0, i_ln - 6):i_ln + 2])
                    cg_zone_toks = {t for t in re.findall(r"[A-Z]{4,}", " ".join(cg_zone_lines).upper()) if t not in {"STATE", "KARNATAKA", "GSTIN", "INDIA", "TRADING"}}
                    sig_raw = ""
                    for ln in reversed(upper_lines):
                        m_for2 = re.search(r"\bfor\s+([A-Z][A-Z0-9 &.,'-]{3,})$", ln, re.IGNORECASE)
                        if m_for2:
                            sig_raw = m_for2.group(1).upper()
                            break
                    sig_toks = {t for t in re.findall(r"[A-Z]{4,}", sig_raw) if t not in {"STATE", "KARNATAKA", "GSTIN", "INDIA"}}
                    if sig_toks and cg_zone_toks and (sig_toks & cg_zone_toks) and bs == 0 and ss > bs:
                        is_explicit_sales_sig = True
                others = [x for x in gstins if x != cg]
                # Genuine Sales evidence in Auto mode:
                # 1) Client GSTIN clearly sits in Seller header (ss > bs and bs == 0) AND every other GSTIN sits in Buyer position (other_bs > other_ss), OR
                # 2) Explicit "For <Client>" signature at bottom.
                _clear_b2b_sales = bool(
                    others
                    and bs == 0
                    and ss > bs
                    and all(scores[o][1] > scores[o][0] for o in others)
                )
                if others and (bs > ss or (not is_explicit_sales_sig and not _clear_b2b_sales)):
                    seller_g = max(others, key=lambda x: scores[x][0] - scores[x][1])
                    buyer_g = cg
                elif bs > ss:
                    seller_g = ""
                    buyer_g = cg
        elif cok and buyer_g == "" and seller_g != cg:
            # Fill buyer GSTIN from client GSTIN when only client's PAN is printed under Buyer/BillTo/ShipTo (e.g. Metro Cash & Carry or split '29ABZPB5530G / ZE')
            cg_pan = cg[2:12]
            for idx, ln in enumerate(upper_lines[:75]):
                norm_ln = re.sub(r"[^A-Za-z0-9]", "", ln).upper()
                if cg_pan in norm_ln:
                    ctx = " | ".join(upper_lines[max(0, idx - 6):idx + 3]).lower()
                    if any(m in ctx for m in ("billed to", "bill to", "ship to", "buyer", "customer", "consignee", "recipient", "to.", "party", "m/s", "gstin")):
                        buyer_g = cg
                        break

    return seller_g, buyer_g


def extract_place_of_supply(lines: List[str]) -> str:
    for ln in lines[:60]:
        m = re.search(r"Place\s+of\s+Supply\s*[:\-]?\s*([A-Za-z0-9\s,\-()]{2,50})", ln, re.IGNORECASE)
        if m:
            return re.sub(r"\s+", " ", m.group(1)).strip(" :-,")
    return ""


def extract_einvoice_details(raw_text: str, qr_einvoice: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """Extract NIC e-Invoice IRN (64-char hex), Ack No, and normalized Ack Date from QR + printed OCR text."""
    irn = ""
    ack_no = ""
    ack_date = ""

    if isinstance(qr_einvoice, dict):
        qr_irn = re.sub(r"[^0-9a-fA-F]", "", str(qr_einvoice.get("Irn") or qr_einvoice.get("irn") or "")).lower()
        if re.fullmatch(r"[0-9a-f]{64}", qr_irn):
            irn = qr_irn
        qr_ack_no = re.sub(r"[^0-9]", "", str(qr_einvoice.get("AckNo") or qr_einvoice.get("ackNo") or ""))
        if 10 <= len(qr_ack_no) <= 20:
            ack_no = qr_ack_no
        qr_dt = str(qr_einvoice.get("AckDt") or qr_einvoice.get("ackDate") or qr_einvoice.get("IrnDt") or "").strip()
        if qr_dt:
            norm_qdt = normalize_date(qr_dt)
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", norm_qdt):
                ack_date = norm_qdt

    clean_txt = re.sub(r"<br\s*/?>", " ", str(raw_text or ""), flags=re.IGNORECASE)
    clean_txt = re.sub(r"<[^>]+>", " ", clean_txt)
    clean_txt = re.sub(r"[*_~`]+", "", clean_txt)
    clean_txt = re.sub(r"\r\n?|\n", " ", clean_txt)
    clean_txt = re.sub(r"\s+", " ", clean_txt)

    if not irn and clean_txt:
        # Match standard "IRN:", "Invoice Ref No:" as well as OCR-dropped leading "I" ("RN:", "1RN:", "|RN:")
        # (requiring explicit colon/dash when the leading I was dropped so ordinary words never false-match).
        irn_prefix_re = re.compile(
            r"\b(?:IRN(?:\s*No\.?)?|Invoice\s*Ref(?:erence)?\s*No\.?)\s*[:\-]?\s*|\b[1l|]?RN(?:\s*No\.?)?\s*[:\-]\s*",
            re.IGNORECASE,
        )
        partial_irn = ""
        for m_irn in irn_prefix_re.finditer(clean_txt):
            tail = clean_txt[m_irn.end() : m_irn.end() + 180].strip()
            if not tail or re.match(r"^(?:N/?A|NIL|NONE|ACK|DATE)\b", tail, re.IGNORECASE):
                continue
            raw_tokens: List[str] = []
            for tok in tail.split():
                tok_clean = tok.strip(".,;:|()[]")
                if re.fullmatch(r"(?:ACK|DATE|INV|INVOICE|GSTIN|ROUTE|CHANNEL|CIN|PAN|BILL|BILLED|SHIP|SHIPPED|BUYER|SELLER|TO|FROM|STATE|PLACE|ORDER|DOCUMENT|PARTY|TAX|REVERSE|SUPPLY|NO|SIGNED|QR)\b", tok_clean, re.IGNORECASE):
                    break
                if re.fullmatch(r"[0-9A-Za-z\-]{2,}", tok_clean):
                    tok_norm = (
                        tok_clean.replace("O", "0")
                        .replace("o", "0")
                        .replace("I", "1")
                        .replace("l", "1")
                    )
                    alnum = re.sub(r"[^0-9a-zA-Z]", "", tok_norm).lower()
                    if not alnum:
                        break
                    hex_cnt = sum(1 for ch in alnum if ch in "0123456789abcdef")
                    if hex_cnt / max(1, len(alnum)) < 0.75:
                        break
                    cand_joined = "".join(raw_tokens) + alnum
                    if len(cand_joined) > 65:
                        break
                    raw_tokens.append(alnum)
                    joined = cand_joined
                    if len(joined) == 64:
                        if re.fullmatch(r"[0-9a-f]{64}", joined) and re.search(r"[0-9]", joined) and re.search(r"[a-f]", joined):
                            irn = joined
                        elif not partial_irn and 58 <= len(joined) <= 65:
                            partial_irn = joined
                        break
                else:
                    break
            if irn:
                break
            joined_all = "".join(raw_tokens)
            if not partial_irn and 58 <= len(joined_all) <= 65:
                hex_cnt = sum(1 for ch in joined_all if ch in "0123456789abcdef")
                if re.search(r"[0-9]", joined_all) and re.search(r"[a-f]", joined_all) and hex_cnt / max(1, len(joined_all)) >= 0.90:
                    partial_irn = joined_all
        # Safe fallback: standalone 64-char mixed hex SHA-256 IRN in header zone even if OCR dropped the label completely
        if not irn:
            for m_bare in re.finditer(r"\b([0-9a-fA-F]{64})\b", clean_txt[:2500]):
                cand_bare = m_bare.group(1).lower()
                if re.search(r"[0-9]", cand_bare) and re.search(r"[a-f]", cand_bare):
                    irn = cand_bare
                    break
        if not irn and partial_irn:
            irn = partial_irn

    if not ack_no and clean_txt:
        m_ack = re.search(
            r"\b(?:Ack(?:nowledgement)?\.?\s*No\.?|IRN\s*Ack\.?\s*No\.?)\s*[:\-]?\s*([0-9]{10,20})\b",
            clean_txt,
            re.IGNORECASE,
        )
        if m_ack:
            ack_no = m_ack.group(1).strip()

    if clean_txt:
        dt_pat_val = r"([0-9]{1,2}[\-/.\s]+(?:[0-9]{1,2}|[A-Za-z]{3,9})[\-/.\s]+\d{2,4}|[0-9]{4}[\-/]\d{1,2}[\-/]\d{1,2})"
        m_dt = re.search(
            rf"\b(?:Ack(?:nowledgement)?\.?\s*Date|IRN\s*Ack\.?\s*Date)\s*[:\-]?\s*{dt_pat_val}\b",
            clean_txt,
            re.IGNORECASE,
        )
        if not m_dt and not ack_date:
            m_dt = re.search(
                rf"\b(?:Ack\.?\s*Dt\.?|E-?Inv\.?\s*(?:Dt\.?|Date)|IRN\s*(?:Dt\.?|Date))\s*[:\-]?\s*{dt_pat_val}\b",
                clean_txt,
                re.IGNORECASE,
            )
        if m_dt:
            norm_dt = normalize_date(m_dt.group(1).strip())
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", norm_dt):
                ack_date = norm_dt

    return {"irn": irn, "ackNo": ack_no, "ackDate": ack_date}


def detect_document_type(lines: List[str], qr_einvoice: Optional[Dict[str, Any]] = None) -> str:
    doc_typ = str((qr_einvoice or {}).get("DocTyp") or "").strip().upper()
    if doc_typ == "CRN":
        return "Credit Note"
    if doc_typ == "DBN":
        return "Debit Note"
    head = "\n".join(lines[:15]).upper()
    if "CREDIT NOTE" in head:
        return "Credit Note"
    if "DEBIT NOTE" in head:
        return "Debit Note"
    if "BILL OF SUPPLY" in head and "TAX INVOICE" not in head:
        return "Bill of Supply"
    if "DELIVERY CHALLAN" in head:
        return "Delivery Challan"
    if "PROFORMA" in head:
        return "Proforma Invoice"
    return "Tax Invoice"


def extract_html_tables(raw_text: str) -> List[str]:
    return [m.group(0) for m in re.finditer(r"<table\b[^>]*>.*?</table>", raw_text or "", re.IGNORECASE | re.DOTALL)]


def build_gst_slabs(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_rate: Dict[float, Dict[str, float]] = {}
    for r in rows:
        tx = float(r.get("taxable") or 0.0)
        cg = float(r.get("cgst") or 0.0)
        sg = float(r.get("sgst") or 0.0)
        ig = float(r.get("igst") or 0.0)
        cs = float(r.get("cess") or 0.0)
        rt = float(r.get("gstRate") or 0.0)
        if tx <= 0 and (cg + sg + ig) <= 0:
            continue
        bucket = by_rate.setdefault(rt, {"gstRate": rt, "taxable": 0.0, "cgst": 0.0, "sgst": 0.0, "igst": 0.0, "cess": 0.0})
        bucket["taxable"] += tx
        bucket["cgst"] += cg
        bucket["sgst"] += sg
        bucket["igst"] += ig
        bucket["cess"] += cs
    slabs = []
    for rt in sorted(by_rate.keys()):
        b = by_rate[rt]
        slabs.append({
            "gstRate": round2(rt),
            "taxable": round2(b["taxable"]),
            "cgst": round2(b["cgst"]),
            "sgst": round2(b["sgst"]),
            "igst": round2(b["igst"]),
            "cess": round2(b["cess"]),
            "combinedTax": round2(b["cgst"] + b["sgst"] + b["igst"] + b["cess"]),
        })
    return slabs


def _extract_table_kv(
    tables: List[List[List[str]]],
    label_re: re.Pattern,
    value_filter,
    *,
    skip_table_re: Optional[re.Pattern] = None,
    skip_row_re: Optional[re.Pattern] = None,
) -> str:
    for mat in tables:
        if _is_tax_summary_table(mat):
            continue
        if skip_table_re is not None and mat:
            hdr_flat = " ".join(_strip_md(c) for c in mat[0])
            if skip_table_re.search(hdr_flat):
                continue
        item_hdrs = [i for i, r in enumerate(mat) if _is_item_table_header(r)]
        row_limit = item_hdrs[0] if item_hdrs else len(mat)
        for i in range(row_limit):
            row_flat = " ".join(_strip_md(c) for c in mat[i])
            if skip_row_re is not None and skip_row_re.search(row_flat):
                continue
            for c, raw_cell in enumerate(mat[i]):
                cell = _strip_md(raw_cell)
                if not cell or len(cell) > 40 or not label_re.search(cell):
                    continue
                if skip_row_re is not None and skip_row_re.search(cell):
                    continue
                cands: List[str] = []
                if i + 1 < row_limit and c < len(mat[i + 1]):
                    cands.append(_strip_md(mat[i + 1][c]))
                if c + 1 < len(mat[i]):
                    cands.append(_strip_md(mat[i][c + 1]))
                for cand in cands:
                    if value_filter(cand):
                        return cand
    return ""


def _extract_br_paired_kv(
    html_text: str,
    label_re: re.Pattern,
    value_filter,
    *,
    skip_line_re: Optional[re.Pattern] = None,
) -> str:
    """Extract aligned key/value pairs from sibling <td> cells that stack multiple labels/values with <br>."""
    if not html_text or "<td" not in html_text.lower() or "<br" not in html_text.lower():
        return ""
    try:
        soup = BeautifulSoup(html_text, "lxml")
    except Exception:
        return ""
    for tr in soup.find_all("tr"):
        tds = tr.find_all(["th", "td"])
        if len(tds) < 2:
            continue
        cell_lines = [
            [" ".join(_strip_md(part).split()) for part in td.get_text("\n", strip=True).splitlines() if _strip_md(part).strip()]
            for td in tds
        ]
        for c_idx in range(len(cell_lines) - 1):
            lbls = cell_lines[c_idx]
            vals = cell_lines[c_idx + 1]
            if len(lbls) < 2 or len(vals) < 1:
                continue
            for ln_idx, lbl in enumerate(lbls):
                if len(lbl) > 40 or not label_re.search(lbl):
                    continue
                if skip_line_re is not None and skip_line_re.search(lbl):
                    continue
                if ln_idx < len(vals):
                    cand = vals[ln_idx]
                    if skip_line_re is not None and skip_line_re.search(cand):
                        continue
                    if value_filter(cand):
                        return cand
    return ""


def _split_tables_for_text(txt: str) -> List[List[List[str]]]:
    t = _otsl_tables_to_matrices(txt)
    if not t:
        t = _html_tables_to_matrices(txt) + _markdown_tables_to_matrices(txt)
    return t


def _to_plain_text(txt: str) -> str:
    cleaned = re.sub(r"<(?:fcel|ecel|lcel|ucel|xcel)>", " ", txt).replace("<nl>", "\n")
    cleaned = (
        cleaned.replace("\u00e2\u0086\u0092", "\u2192")
        .replace("\u00e2\u2020\u2019", "\u2192")
        .replace("\u00e2\u0082\u00b9", "\u20b9")
        .replace("\u00e2\u201a\u00b9", "\u20b9")
    )
    soup = BeautifulSoup(cleaned, "lxml") if "<table" in cleaned or "<td" in cleaned else None
    return soup.get_text("\n") if soup else cleaned


def _repair_single_digit_qty_slip(qty: float, rate_price: float, disc: float, taxable: float) -> float:
    """Repair a single-digit OCR slip on Qty (e.g. 160 -> 150) when Qty * Rate differs from Taxable."""
    if (
        qty > 0
        and rate_price > 0
        and taxable > 0
        and disc == 0.0
        and abs(qty * rate_price - taxable) > max(1.5, taxable * 0.01)
    ):
        implied_qty = taxable / rate_price
        if implied_qty > 0 and abs(implied_qty - round(implied_qty)) <= 1e-4 and abs(qty - round(qty)) <= 1e-4:
            s_old = str(int(round(qty)))
            s_new = str(int(round(implied_qty)))
            if len(s_old) == len(s_new) and sum(a != b for a, b in zip(s_old, s_new)) == 1:
                return float(int(round(implied_qty)))
    return qty


def parse_document_text_to_canonical(
    raw_text: str,
    qr_einvoice: Optional[Dict[str, Any]] = None,
    known_client_gstin: Optional[str] = None,
    direction_hint: str = "Auto",
    qr_upi_meta: Optional[Dict[str, Any]] = None,
    learned_rules: Optional[Dict[str, Any]] = None,
    known_client_name: str = "",
    memory_db: str = "",
) -> Dict[str, Any]:
    """Unified parser handling JSON VLM output, multi-page OTSL/HTML/Markdown tables, or plain OCR text."""
    obj = extract_json_object(raw_text)
    if obj and (obj.get("rows") or obj.get("invoiceNumber") or obj.get("invoiceTotal")):
        return normalize_canonical_dict(
            obj,
            raw_text,
            qr_einvoice,
            qr_upi_meta=qr_upi_meta,
            known_client_gstin=known_client_gstin or "",
            direction_hint=direction_hint,
            known_client_name=known_client_name,
            memory_db=memory_db,
        )

    page_texts = [p.strip() for p in re.split(r"<!--\s*PAGE\s+BREAK\s*-->", raw_text or "", flags=re.IGNORECASE) if p.strip()]
    if not page_texts:
        page_texts = [raw_text or ""]

    page_tables_list = [_split_tables_for_text(pt) for pt in page_texts]
    tables = [mat for pts in page_tables_list for mat in pts]
    plain_pages = [_to_plain_text(pt) for pt in page_texts]
    plain = "\n\n".join(plain_pages)
    plain_lines = [ln.strip() for ln in plain.splitlines() if ln.strip()]
    first_page_plain = plain_pages[0]
    first_page_lines = [ln.strip() for ln in first_page_plain.splitlines() if ln.strip()]

    all_rows: List[Dict[str, Any]] = []
    footer_hints: Dict[str, float] = {}
    if learned_rules is None and memory_db and os.path.isfile(memory_db):
        try:
            from ai_self_learning import lookup_layout_rules

            prelim_g = find_gstins_in_text(raw_text or "")
            cg_up = re.sub(r"[^A-Z0-9]", "", str(known_client_gstin or "").upper())
            sup_g = next((g for g in prelim_g if g and g != cg_up), "")
            lctx = lookup_layout_rules(memory_db, raw_text or "", supplier_gstin=sup_g, client_gstin=cg_up)
            if isinstance(lctx.get("rules"), dict) and lctx["rules"]:
                learned_rules = lctx["rules"]
        except Exception:
            pass
    if isinstance(learned_rules, dict) and learned_rules.get("taxInclusive"):
        footer_hints["_learned_table_is_incl"] = True
    last_item_hdr_rows: List[List[str]] = []
    accepted_table_records: List[Tuple[List[float], set]] = []

    def _multiset_overlap_ratio(a: List[float], b: List[float]) -> float:
        if not a or not b:
            return 0.0
        used = [False] * len(b)
        hits = 0
        for x in a:
            for bi, y in enumerate(b):
                if not used[bi] and abs(x - y) <= 1.50:
                    used[bi] = True
                    hits += 1
                    break
        return hits / float(len(a))

    def _extract_table_sl_set(tbl_mat: List[List[str]]) -> set:
        sls: set = set()
        for tr_m in tbl_mat:
            if not tr_m:
                continue
            s0 = str(tr_m[0] or "").strip().rstrip(".")
            if re.fullmatch(r"\d{1,3}", s0):
                iv = int(s0)
                if 1 <= iv <= 500:
                    sls.add(iv)
        return sls

    for page_mats in page_tables_list:
        seen_page_table_fps = set()
        seen_page_row_sigs = set()
        seen_page_tx_sigs = set()
        seen_page_row_details: set = set()
        for mat in page_mats:
            if _is_tax_summary_table(mat):
                continue
            mat_fp = tuple(tuple(re.sub(r"\s+", " ", c).strip() for c in r) for r in mat)
            if mat_fp in seen_page_table_fps:
                continue
            seen_page_table_fps.add(mat_fp)
            had_explicit_hdr = any(_is_item_table_header(r) for r in mat)
            item_start_indices = [i for i, r in enumerate(mat) if _is_item_table_header(r)]
            effective_mat = mat
            if not item_start_indices and last_item_hdr_rows:
                ncols_cur = max((len(r) for r in mat), default=0)
                ncols_prev = max((len(r) for r in last_item_hdr_rows), default=0)
                joined_mat = " ".join(" ".join(r) for r in mat)
                if (
                    ncols_prev > 0
                    and abs(ncols_cur - ncols_prev) <= 1
                    and (re.search(r"\b\d{4,8}\b", joined_mat) or re.search(r"\b\d+[.,]\d{2}\b", joined_mat))
                    and not re.search(r"\b(?:delivery note|dispatch doc|buyer.?s order|terms of delivery|total\s*amount|grand\s*total|net\s*payable|amount\s*in\s*words|initiative\s*name|credit\s*note\s*number|free\s*product|total\s*margin|cgst\s*2\.5|scst\s*9\.0|ean\s*code|product\s*batch|expiry\s*date)\b", joined_mat, re.IGNORECASE)
                    and not (re.search(r"\brupees\b", joined_mat, re.IGNORECASE) and not re.search(r"\b\d{6,8}\b", joined_mat))
                ):
                    effective_mat = last_item_hdr_rows + mat
                    item_start_indices = [0]

            if item_start_indices:
                idx0 = item_start_indices[0]
                sub = effective_mat[idx0:]
                if had_explicit_hdr:
                    has_hdr2_cand = len(sub) > 1 and not any(re.search(r"\b\d{4,8}\b", c) for c in sub[1]) and not (len(sub[1]) > 0 and re.fullmatch(r"\s*\d+\s*", sub[1][0] or ""))
                    last_item_hdr_rows = sub[:2] if has_hdr2_cand else sub[:1]
                cut_at = len(sub)
                j_start = 2 if (len(sub) > 1 and not any(re.search(r"\b\d{4,8}\b", c) for c in sub[1])) else 1
                for j in range(j_start, len(sub)):
                    jl = " ".join(sub[j]).lower()
                    if (
                        ("cgst 2.5" in jl and "sgst" in jl)
                        or ("particulars" in jl and "gross amt" in jl)
                        or ("tax desc" in jl and "tax%" in jl)
                        or ("taxable" in jl and ("cgst" in jl or "sgst" in jl or "igst" in jl) and "net" not in jl and "product" not in jl and "rate" not in jl and "gross" not in jl)
                        or ("initiative name" in jl)
                        or ("credit note number" in jl)
                        or ("digital signature" in jl)
                        or ("terms & conditions" in jl)
                        or any(k in jl for k in ("registered address", "customer address", "shipping address", "branch name"))
                        or ("customer name" in jl and sum(1 for c in sub[j] if str(c or "").strip()) <= 5)
                    ):
                        cut_at = j
                        break
                parsed_rows, fh = _parse_item_rows_from_matrix(sub[:cut_at], learned_rules=learned_rules)
                if parsed_rows:
                    def _row_sig(rw: Dict[str, Any]) -> Tuple[str, str, float, float]:
                        dn = re.sub(r"[^a-z0-9]", "", str(rw.get("description") or "").lower())[:24]
                        return (dn, str(rw.get("hsnSac") or ""), round(float(rw.get("quantity") or 0.0), 2), round(float(rw.get("lineTotal") or 0.0), 2))

                    def _tx_sig(rw: Dict[str, Any]) -> Optional[Tuple[str, float]]:
                        txv = float(rw.get("taxable") or 0.0)
                        if txv <= 0.0:
                            return None
                        return (str(rw.get("hsnSac") or ""), round(txv, 1))

                    def _detail_match(rw: Dict[str, Any]) -> bool:
                        dn16 = re.sub(r"[^a-z0-9]", "", str(rw.get("description") or "").lower())[:16]
                        hsn_s = str(rw.get("hsnSac") or "")
                        txv = round2(float(rw.get("taxable") or 0.0))
                        qtyv = round2(float(rw.get("quantity") or 0.0))
                        rtv = round2(float(rw.get("rate") or 0.0))
                        if hsn_s and txv > 0 and ("hsn", hsn_s, txv) in seen_page_row_details:
                            return True
                        if qtyv > 0 and rtv > 0 and txv > 0 and ("qrt", qtyv, rtv, txv) in seen_page_row_details:
                            return True
                        if dn16 and txv > 0 and ("dtx", dn16, txv) in seen_page_row_details:
                            return True
                        return False

                    sigs = [_row_sig(rw) for rw in parsed_rows]
                    dup_hits = sum(1 for sg in sigs if sg[0] and sg in seen_page_row_sigs)
                    tx_sigs = [s for s in (_tx_sig(rw) for rw in parsed_rows) if s is not None]
                    tx_dup_hits = sum(1 for ts in tx_sigs if ts in seen_page_tx_sigs)

                    pos_rows = [rw for rw in parsed_rows if float(rw.get("taxable") or 0.0) > 0.0 or float(rw.get("lineTotal") or 0.0) > 0.0]
                    detail_dup_hits = sum(1 for rw in pos_rows if _detail_match(rw)) if (1 <= len(pos_rows) <= 3) else 0

                    cur_amts = [
                        round2(float(rw.get("taxable") or 0.0) if float(rw.get("taxable") or 0.0) > 0.0 else float(rw.get("lineTotal") or 0.0))
                        for rw in parsed_rows
                        if (float(rw.get("taxable") or 0.0) > 10.0 or float(rw.get("lineTotal") or 0.0) > 10.0)
                    ]
                    cur_sls = _extract_table_sl_set(sub[:cut_at])
                    amt_dup_table = False
                    if len(cur_amts) >= 4:
                        for prev_amts, prev_sls in accepted_table_records:
                            if len(cur_sls) >= 4 and len(prev_sls) >= 4 and not (cur_sls & prev_sls):
                                # Distinct explicit serial-number sequences (e.g. Page 1 SL 1..10 vs Page 2 SL 11..20)
                                continue
                            if _multiset_overlap_ratio(cur_amts, prev_amts) >= 0.50:
                                amt_dup_table = True
                                break

                    # Drop same-page or cross-page duplicate/carbon-copy item table (e.g. Metro 4x repeated item table,
                    # footer-crop 776cf5ff T1, or dual-extracted Amazon T0+T5 table on same page)
                    if (
                        dup_hits == len(parsed_rows)
                        or (not had_explicit_hdr and dup_hits >= 2 and dup_hits * 2 >= len(parsed_rows))
                        or (len(tx_sigs) >= 2 and tx_dup_hits * 10 >= len(tx_sigs) * 6)
                        or (1 <= len(pos_rows) <= 3 and detail_dup_hits == len(pos_rows))
                        or amt_dup_table
                    ):
                        # Salvage non-additive footer scalars from a duplicate slice without duplicating item rows or tax/discount sums
                        if fh.get("table_total_last", 0.0) > 0.0:
                            footer_hints["table_total_last"] = fh["table_total_last"]
                        if fh.get("roundOff", 0.0) != 0.0 and footer_hints.get("roundOff", 0.0) == 0.0:
                            footer_hints["roundOff"] = fh["roundOff"]
                        if fh.get("preTaxDiscount", 0.0) > 0.0 and footer_hints.get("preTaxDiscount", 0.0) == 0.0:
                            footer_hints["preTaxDiscount"] = fh["preTaxDiscount"]
                        for fk_tax in ("cgstTotal", "sgstTotal", "igstTotal"):
                            if fh.get(fk_tax, 0.0) > 0.0 and footer_hints.get(fk_tax, 0.0) == 0.0:
                                footer_hints[fk_tax] = fh[fk_tax]
                        continue

                    # Filter out individually duplicated rows on subsequent tables of the document
                    if seen_page_row_details:
                        disjoint_sl_cont = len(cur_sls) >= 4 and any(
                            len(p_sls) >= 4 and not (cur_sls & p_sls) for _, p_sls in accepted_table_records
                        )
                        if disjoint_sl_cont:
                            filtered_dup = [
                                rw for rw in parsed_rows
                                if not (
                                    (dn16_c := re.sub(r"[^a-z0-9]", "", str(rw.get("description") or "").lower())[:16])
                                    and round2(float(rw.get("taxable") or 0.0)) > 0
                                    and ("dtx", dn16_c, round2(float(rw.get("taxable") or 0.0))) in seen_page_row_details
                                )
                            ]
                        else:
                            filtered_dup = [rw for rw in parsed_rows if not _detail_match(rw)]
                        if len(filtered_dup) < len(parsed_rows):
                            parsed_rows = filtered_dup
                            if not parsed_rows:
                                if fh.get("table_total_last", 0.0) > 0.0:
                                    footer_hints["table_total_last"] = fh["table_total_last"]
                                if fh.get("roundOff", 0.0) != 0.0 and footer_hints.get("roundOff", 0.0) == 0.0:
                                    footer_hints["roundOff"] = fh["roundOff"]
                                continue
                            sigs = [_row_sig(rw) for rw in parsed_rows]
                            tx_sigs = [s for s in (_tx_sig(rw) for rw in parsed_rows) if s is not None]
                            pos_rows = [rw for rw in parsed_rows if float(rw.get("taxable") or 0.0) > 0.0 or float(rw.get("lineTotal") or 0.0) > 0.0]
                            cur_amts = [
                                round2(float(rw.get("taxable") or 0.0) if float(rw.get("taxable") or 0.0) > 0.0 else float(rw.get("lineTotal") or 0.0))
                                for rw in parsed_rows
                                if (float(rw.get("taxable") or 0.0) > 10.0 or float(rw.get("lineTotal") or 0.0) > 10.0)
                            ]
                    if len(cur_amts) >= 3:
                        accepted_table_records.append((cur_amts, cur_sls))
                    for sg in sigs:
                        if sg[0]:
                            seen_page_row_sigs.add(sg)
                    for ts in tx_sigs:
                        seen_page_tx_sigs.add(ts)
                    for rw in pos_rows:
                        dn16 = re.sub(r"[^a-z0-9]", "", str(rw.get("description") or "").lower())[:16]
                        hsn_s = str(rw.get("hsnSac") or "")
                        txv = round2(float(rw.get("taxable") or 0.0))
                        qtyv = round2(float(rw.get("quantity") or 0.0))
                        rtv = round2(float(rw.get("rate") or 0.0))
                        if hsn_s and txv > 0:
                            seen_page_row_details.add(("hsn", hsn_s, txv))
                        if qtyv > 0 and rtv > 0 and txv > 0:
                            seen_page_row_details.add(("qrt", qtyv, rtv, txv))
                        if dn16 and txv > 0:
                            seen_page_row_details.add(("dtx", dn16, txv))
                    has_hdr2 = len(sub) > 1 and not any(re.search(r"\b\d{4,8}\b", c) for c in sub[1])
                    last_item_hdr_rows = sub[:2] if has_hdr2 else sub[:1]
                    all_rows.extend(parsed_rows)
                    for fk, fv in fh.items():
                        if fk == "_discoveredColumnAliases" and isinstance(fv, dict):
                            merged_aliases = dict(footer_hints.get("_discoveredColumnAliases") or {})
                            merged_aliases.update(fv)
                            footer_hints["_discoveredColumnAliases"] = merged_aliases
                        elif fk in ("preTaxDiscount", "cgstTotal", "sgstTotal", "igstTotal"):
                            footer_hints[fk] = round2(footer_hints.get(fk, 0.0) + float(fv or 0.0))
                        else:
                            footer_hints[fk] = fv
                if cut_at < len(sub) and _is_tax_summary_table(sub[cut_at:]):
                    tables.append(sub[cut_at:])
            elif _is_tax_summary_table(mat):
                continue

    rows = all_rows
    # Plain-text Sree Vinayaka item + HSN fallback when HTML <table> is missing, truncated, or dropped columns (e.g. Inv Arr / HSN)
    has_sv_plain_hdr = bool(re.search(r"(?:^|\n)\s*#*\s*S\.?No\s+HSN\s+Code\s+Product\s+Name\b", plain, re.IGNORECASE))
    sv_html_incomplete = (
        not rows
        or any(r.get("_truncated_source") for r in rows)
        or (has_sv_plain_hdr and any(not str(r.get("hsnSac") or "").strip() or (float(r.get("taxable") or 0.0) > 0 and float(r.get("cgst") or 0.0) + float(r.get("sgst") or 0.0) == 0.0) for r in rows))
    )
    if has_sv_plain_hdr and sv_html_incomplete:
        m_pt_hdr = re.search(
            r"(?:^|\n)\s*#*\s*S\.?No\s+HSN\s+Code\s+Product\s+Name\b[^\n]*(?:\n|$)",
            plain,
            re.IGNORECASE,
        )
        if m_pt_hdr:
            pt_rows: List[Dict[str, Any]] = []
            pt_lines = plain[m_pt_hdr.end():].splitlines()
            for pln in pt_lines:
                pls = _strip_md(pln).strip()
                if not pls:
                    continue
                if re.match(r"^(?:no\.?\s*of\s*items|##\s*hsn\s*code|hsn\s*code\s+taxable|total\b)", pls, re.IGNORECASE):
                    break
                m_sv = re.match(
                    r"^(\d{1,3})\s+(\d{6,8})\s+(.+?)\s+([0-9,]+\.\d{2}|[1-9]\d{0,4})\s+(\d+)\s+(\d+)\s+(\d+)\s+([0-9,]+\.\d{2})\s+([0-9,]+\.\d{2})\s+([0-9,]+\.\d{2})\s+([0-9,]+\.\d{2})\s+([0-9,]+\.\d{2})\s+([0-9,]+\.\d{2})\s+([0-9,]+\.\d{2})\s+([0-9,]+\.\d{2})\s+([0-9,]+\.\d{1,2})\s*$",
                    pls,
                )
                if m_sv:
                    hsn_v = m_sv.group(2)
                    desc_v = m_sv.group(3).strip()
                    cs_q, pc_q = clean_num(m_sv.group(5)), clean_num(m_sv.group(6))
                    qty_v = cs_q if cs_q > 0 else pc_q
                    rate_v = clean_num(m_sv.group(8))
                    sch_a = clean_num(m_sv.group(11))
                    inv_d = clean_num(m_sv.group(12))
                    tx_v = clean_num(m_sv.group(13))
                    gst_r = clean_num(m_sv.group(14))
                    tax_a = clean_num(m_sv.group(15))
                    lt_v = round2(tx_v + tax_a) if abs(clean_num(m_sv.group(16)) - (tx_v + tax_a)) <= 0.15 else clean_num(m_sv.group(16))
                    half_t = _equal_local_tax_half(tx_v, gst_r, tax_a)
                    pt_rows.append({
                        "description": desc_v,
                        "hsnSac": hsn_v,
                        "quantity": round2(qty_v),
                        "unit": "CS" if cs_q > 0 else "PC",
                        "rate": round2(rate_v),
                        "discount": round2(sch_a + inv_d),
                        "taxable": round2(tx_v),
                        "gstRate": round2(gst_r),
                        "cgst": half_t,
                        "sgst": half_t,
                        "igst": 0.0,
                        "cess": 0.0,
                        "lineTotal": round2(lt_v),
                        "ocrBaseAmount": round2(tx_v),
                        "ocrRawGstRate": round2(gst_r),
                        "gstRateSource": "ocr_column",
                        "rowKind": "Item",
                        "_explicit_zero_rate": gst_r == 0.0 and tax_a == 0.0,
                    })
            if pt_rows:
                rows = pt_rows

    if rows:
        named_rows = [r for r in rows if (r.get("description") or "").strip()]
        unnamed_summary_rows = [
            r for r in rows
            if not (r.get("description") or "").strip() and float(r.get("quantity") or 0.0) == 0.0 and float(r.get("rate") or 0.0) == 0.0
        ]
        if named_rows and unnamed_summary_rows and len(named_rows) + len(unnamed_summary_rows) == len(rows):
            named_tx = round2(sum(float(r.get("taxable") or 0.0) for r in named_rows))
            unnamed_tx = round2(sum(float(r.get("taxable") or 0.0) for r in unnamed_summary_rows))
            if named_tx > 0 and (abs(named_tx - unnamed_tx) <= 1.0 or (footer_hints.get("cgstTotal", 0.0) + footer_hints.get("sgstTotal", 0.0) + footer_hints.get("igstTotal", 0.0) > 0 and unnamed_tx > named_tx * 0.5)):
                rows = named_rows

    plain_lines_clean = [_strip_md(re.sub(r"\|+", " ", ln)) for ln in plain.splitlines()]
    plain_lines_clean = [ln for ln in plain_lines_clean if ln]
    plain_joined = "\n".join(plain_lines_clean)

    first_lines_clean = [_strip_md(re.sub(r"\|+", " ", ln)) for ln in first_page_plain.splitlines()]
    first_lines_clean = [ln for ln in first_lines_clean if ln]
    first_joined = "\n".join(first_lines_clean)

    header_scope_text = first_joined if len(page_texts) > 1 else plain_joined
    header_scope_lines = first_page_lines if len(page_texts) > 1 else plain_lines

    if rows and any(not str(r.get("hsnSac") or "").strip() for r in rows):
        m_hdr_hsn = re.search(r"\bHSN(?:\s*/\s*SAC)?\s*(?:Code|No\.?)?\s*[:\-]\s*(\d{4,8})\b", header_scope_text, re.IGNORECASE)
        if m_hdr_hsn:
            hdr_hsn_val = m_hdr_hsn.group(1)
            for rw_h in rows:
                if not str(rw_h.get("hsnSac") or "").strip():
                    rw_h["hsnSac"] = hdr_hsn_val

    extra_gstin_hints: List[str] = []
    if known_client_gstin:
        extra_gstin_hints.append(known_client_gstin)
    upi_seller_gstin = str((qr_upi_meta or {}).get("sellerGstin") or "").strip().upper()
    if upi_seller_gstin and is_valid_gstin(upi_seller_gstin):
        extra_gstin_hints.append(upi_seller_gstin)

    gstins = find_gstins_in_text(header_scope_text, extra_candidates=extra_gstin_hints or None)
    if not gstins and len(page_texts) > 1:
        gstins = find_gstins_in_text(plain_joined, extra_candidates=extra_gstin_hints or None)
    sig_hint = ""
    for ln in reversed(plain_lines_clean):
        m_for = re.search(r"\bfor\s+([A-Z][A-Z0-9 &.,'-]{3,})$", ln, re.IGNORECASE)
        if m_for:
            sig_hint = m_for.group(1).strip(" .,")
            break
    seller_gstin, buyer_gstin = resolve_seller_buyer(
        first_page_plain if len(page_texts) > 1 else plain,
        gstins,
        known_client_gstin,
        direction_hint,
        tables=page_tables_list[0] if len(page_texts) > 1 else tables,
        learned_rules=learned_rules,
    )
    seller_name = _extract_party_name_near(header_scope_lines, seller_gstin, ("registered name", "supplier", "seller", "from:"), fallback_top=True, sig_hint=sig_hint)
    buyer_name = _extract_party_name_near(header_scope_lines, buyer_gstin, ("buyer (bill to)", "customer name", "party name", "buyer", "bill to", "billed to", "recipient", "customer", "consignee", "to:"), fallback_top=False)
    if len(page_texts) > 1 and not buyer_name:
        buyer_name = _extract_party_name_near(plain_lines, buyer_gstin, ("buyer (bill to)", "customer name", "party name", "buyer", "bill to", "billed to", "recipient", "customer", "consignee", "to:"), fallback_top=False)
    if seller_name and buyer_name and seller_name.lower() == buyer_name.lower():
        buyer_name = ""

    seller_address, seller_pan, seller_pincode = extract_party_address_and_pan(
        header_scope_lines, seller_name, seller_gstin, role="seller"
    )
    buyer_address, buyer_pan, buyer_pincode = extract_party_address_and_pan(
        header_scope_lines, buyer_name, buyer_gstin, role="buyer"
    )

    # Convert row CGST+SGST to IGST for interstate GSTINs when tax came from a combined Tax Amt column
    is_interstate = len(seller_gstin) == 15 and len(buyer_gstin) == 15 and seller_gstin[:2] != buyer_gstin[:2]
    for r in rows:
        if r.pop("_tax_from_combined", False) and is_interstate and (r["cgst"] + r["sgst"]) > 0 and r["igst"] == 0.0:
            r["igst"] = round2(r["cgst"] + r["sgst"])
            r["cgst"] = 0.0
            r["sgst"] = 0.0

    def _is_valid_inv_no_candidate(val: str) -> bool:
        v = (val or "").strip(" :-|,. ")
        if not v or len(v) < 2 or len(v) > 36 or "\n" in v or "\r" in v:
            return False
        if not re.search(r"\d", v):
            return False
        vl = v.lower()
        if vl in ("date", "dated", "no", "amt", "number", "na", "nil", "null", "none", "bill", "invoice"):
            return False
        if vl.startswith(("dated ", "date ", "dated:", "date:")):
            return False
        if re.fullmatch(r"\d+\.\d{1,2}", v):
            return False
        if re.fullmatch(r"\d{2}[A-Z]{5}\d{4}[A-Z][0-9A-Z]{3}", v.upper()):
            return False
        # Reject toll-free / customer-care phone numbers (e.g. Metro "1860-266-2010" or "1860 266 2010")
        if re.fullmatch(r"18[06]0[\s\-]?\d{3}[\s\-]?\d{3,4}", v):
            return False
        # Reject pure date strings (e.g. "31-Jul-2026", "13/08/2026", "2026-08-13") mistakenly read as invoice number
        if re.fullmatch(
            r"(?:\d{1,2}[./\-\s]+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*[./\-\s]+\d{2,4}"
            r"|\d{1,2}[./\-]\d{1,2}[./\-](?:19|20)\d{2}"
            r"|(?:19|20)\d{2}[./\-]\d{1,2}[./\-]\d{1,2})",
            v,
            re.IGNORECASE,
        ):
            return False
        return True

    _inv_no_label_re = re.compile(
        r"^(?:tax\s*invoice\s*no\.?|bill\s*no\.?|invoice\s*no\.?|inv\.?\s*no\.?|document\s*(?:no\.?|number)|voucher\s*no\.?)\s*[:#\-]?$",
        re.IGNORECASE,
    )
    inv_no = _extract_table_kv(
        page_tables_list[0] if len(page_texts) > 1 else tables,
        _inv_no_label_re,
        _is_valid_inv_no_candidate,
    )
    if not inv_no:
        inv_no = _extract_br_paired_kv(
            page_texts[0] if len(page_texts) > 1 else raw_text,
            _inv_no_label_re,
            _is_valid_inv_no_candidate,
        )
    if not inv_no and len(page_texts) > 1:
        inv_no = _extract_table_kv(
            tables,
            _inv_no_label_re,
            _is_valid_inv_no_candidate,
        )
    if not inv_no and len(page_texts) > 1:
        inv_no = _extract_br_paired_kv(
            raw_text,
            _inv_no_label_re,
            _is_valid_inv_no_candidate,
        )

    _skip_date_tbl_re = re.compile(r"\b(?:credit\s*note|cr\.?\s*note|expiry|exp\.?\s*dt|mfg\.?\s*dt)\b", re.IGNORECASE)
    _skip_explicit_date_row_re = re.compile(r"\b(?:credit\s*note|cr\.?\s*note|expiry|exp\.?\s*dt|mfg\.?\s*dt|ack\s*date|irn)\b", re.IGNORECASE)
    _skip_generic_date_row_re = re.compile(
        r"\b(?:credit\s*note|cr\.?\s*note|expiry|exp\.?|mfg|p\.?o\.?|po\s*date|order\s*date|delivery|dispatch|lr\b|e-?way|ack|irn|due)\b",
        re.IGNORECASE,
    )
    _date_tbl_scope = page_tables_list[0] if len(page_texts) > 1 else tables
    _explicit_date_lbl_re = re.compile(r"^(?:bill\s*date|invoice\s*date|inv\.?\s*date|dated)\s*[:\-]?$", re.IGNORECASE)
    _generic_date_lbl_re = re.compile(r"^date\s*[:\-]?$", re.IGNORECASE)
    inv_date = _extract_table_kv(
        _date_tbl_scope,
        _explicit_date_lbl_re,
        lambda v: len(normalize_date(v)) == 10,
        skip_table_re=_skip_date_tbl_re,
        skip_row_re=_skip_explicit_date_row_re,
    )
    if not inv_date:
        inv_date = _extract_br_paired_kv(
            page_texts[0] if len(page_texts) > 1 else raw_text,
            _explicit_date_lbl_re,
            lambda v: len(normalize_date(v)) == 10,
            skip_line_re=_skip_explicit_date_row_re,
        )
    if not inv_date:
        inv_date = _extract_table_kv(
            _date_tbl_scope,
            _generic_date_lbl_re,
            lambda v: len(normalize_date(v)) == 10,
            skip_table_re=_skip_date_tbl_re,
            skip_row_re=_skip_generic_date_row_re,
        )
    if not inv_date:
        inv_date = _extract_br_paired_kv(
            page_texts[0] if len(page_texts) > 1 else raw_text,
            _generic_date_lbl_re,
            lambda v: len(normalize_date(v)) == 10,
            skip_line_re=_skip_generic_date_row_re,
        )
    if inv_date and len(inv_date) > 10:
        inv_date = normalize_date(inv_date)

    search_scopes = [header_scope_text] + ([plain_joined] if plain_joined != header_scope_text else [])
    if not inv_no:
        for src_txt in search_scopes:
            m_comb = re.search(
                r"\bInv(?:oice)?\s*(?:No\.?)?\s*/\s*(?:Invoice\s*)?Date\s*[:#\-]?\s*([A-Z0-9][A-Z0-9\-/.]{2,32})\s*/\s*([0-9]{1,2}[./-][A-Za-z0-9]{1,9}[./-][0-9]{2,4})\b",
                src_txt,
                re.IGNORECASE,
            )
            if m_comb and _is_valid_inv_no_candidate(m_comb.group(1)):
                inv_no = m_comb.group(1).strip(" :-|,.")
                if not inv_date:
                    d_split = normalize_date(m_comb.group(2))
                    if len(d_split) == 10:
                        inv_date = d_split
                break

    if not inv_no:
        for src_txt in search_scopes:
            for pat in [
                r"(?:^|\n)[^\n]{0,20}\b(?:Tax\s*Invoice\s*No\.?|Invoice\s*No\.?|Bill\s*No\.?|Inv\.?\s*No\.?)\b[^\n]{0,60}\b(?:e-?Way\s*Bill|Dated|Delivery\s*Note)\b[^\n]*\n\s*([A-Z0-9][A-Z0-9\-/.]*(?:\s*/\s*[A-Z0-9\-/.]+)*)(?=[\s\n]|$)",
                r"\b(?:Tax\s*Invoice\s*No\.?|Bill\s*No\.?|Invoice\s*No\.?|Inv\.?\s*No\.?|Document\s*(?:No\.?|Number)|Voucher\s*No\.?)(?=$|[\s:#\-|\n])(?:\s*[:#\-]+\s*|\s*\n\s*|\s+)([A-Z]{1,6}\s+\d[A-Z0-9\-/.]{1,22}|[A-Z0-9][A-Z0-9\-/.]{1,28}(?:\s*/\s*[A-Z0-9\-/.]{1,12})*)",
                r"(?:^|\n)\s*([A-Z0-9\-/.]{3,22})\s*\n\s*(?:Bill\s*No\.?|Invoice\s*No\.?|No\.?)\s*(?=$|\n)",
            ]:
                for m in re.finditer(pat, src_txt, re.IGNORECASE):
                    cand = m.group(1).strip(" :-|,.")
                    if _is_valid_inv_no_candidate(cand):
                        inv_no = cand
                        break
                if inv_no:
                    break
            if inv_no:
                break

    if not inv_no:
        head_lines_txt = "\n".join(first_lines_clean[:25])
        for m_standalone_no in re.finditer(
            r"(?:^|\n)[ \t]*No(?:\.[ \t]*[:#\-]?[ \t]*|[ \t]*[:#\-][ \t]*|[ \t]+)([A-Z0-9][A-Z0-9\-/.]{1,24}(?:\s*/\s*[A-Z0-9\-/.]{1,10})*)(?=[ \t]*(?:\n|$))",
            head_lines_txt,
            re.IGNORECASE,
        ):
            cand = m_standalone_no.group(1).strip(" :-|,.")
            if _is_valid_inv_no_candidate(cand) and not re.fullmatch(r"\d{10}", cand) and len(normalize_date(cand)) != 10:
                inv_no = cand
                break

    if inv_no and "/" in inv_no:
        lhs, rhs = inv_no.rsplit("/", 1)
        d_rhs = normalize_date(rhs.strip())
        if len(d_rhs) == 10 and _is_valid_inv_no_candidate(lhs):
            inv_no = lhs.strip(" :-|,.")
            if not inv_date:
                inv_date = d_rhs

    if inv_no:
        inv_no = re.sub(r"\s*/\s*", "/", inv_no.strip(" :-|,."))
        inv_no = re.sub(r"(?<=\d{4})\.(?=\d{4,})", "", inv_no)

    if not inv_date:
        def _strip_legal_date_noise(txt: str, *, strict_generic: bool = False) -> str:
            kept = []
            for ln in (txt or "").splitlines():
                if re.search(r"\b(?:gst\s+notification|notification\s+no\.?|circular\s+no\.?|central\s+tax\s+dated|it\s+act\s+2000|food\s+safety\s+and\s+standards)\b", ln, re.IGNORECASE):
                    continue
                # Strip handwritten LaTeX signature/stamp dates like $\text{25/12/36}$ on footer pages
                if strict_generic and re.search(r"\$\\text\{[^}]*\}\$", ln):
                    continue
                # Strip Tally FY banner dates like "(from 1-Apr-26)" so they are never misread as Invoice Date
                ln = re.sub(r"\(\s*from\s+\d{1,2}[-\s/.](?:[A-Za-z]{3,9}|\d{1,2})[-\s/.]\d{2,4}\s*\)", "", ln, flags=re.IGNORECASE)
                if strict_generic and not re.search(r"\b(?:bill\s*date|invoice\s*date|inv\.?\s*date)\b", ln, re.IGNORECASE):
                    if re.search(r"\b(?:credit\s*note|cr\.?\s*note|expiry|exp\.?|mfg|p\.?o\.?|po\s*date|order\s*date|delivery|lr\b|e-?way|ack\s*date|irn|due\s*date)\b", ln, re.IGNORECASE):
                        continue
                kept.append(ln)
            return "\n".join(kept)

        def _is_plausible_invoice_date(iso_dt: str) -> bool:
            if len(iso_dt) != 10 or iso_dt[4] != "-" or iso_dt[7] != "-":
                return False
            try:
                yr = int(iso_dt[:4])
                mo = int(iso_dt[5:7])
                dy = int(iso_dt[8:10])
                from datetime import datetime as _dt_cls
                max_yr = max(_dt_cls.now().year, 2026) + 2
                return 2017 <= yr <= max_yr and 1 <= mo <= 12 and 1 <= dy <= 31
            except Exception:
                return False

        dt_tok = r"([0-9]{4}[-/][0-9]{1,2}[-/][0-9]{1,2}|[0-9]{1,2}[./-][A-Za-z0-9]{1,9}[./-][0-9]{2,4})"
        for pat, strict_g in [
            (rf"\b(?:Bill\s*Date|Invoice\s*Date|Inv\.?\s*Date|Dated)(?=$|[\s:#\-|\n])(?:\s*[:\-]+\s*|\s*\n\s*|\s+){dt_tok}", False),
            (rf"\bDate(?=$|[\s:#\-|\n])(?:\s*[:\-]+\s*|\s*\n\s*|\s+){dt_tok}", True),
            (r"\b([0-3]?\d[./-](?:0?[1-9]|1[0-2]|Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[./-](?:19|20)?\d{2})\b", True),
        ]:
            for src_txt in search_scopes:
                filtered_src = _strip_legal_date_noise(src_txt, strict_generic=strict_g)
                for m in re.finditer(pat, filtered_src, re.IGNORECASE):
                    cand_dt = normalize_date(m.group(1))
                    if _is_plausible_invoice_date(cand_dt):
                        inv_date = cand_dt
                        break
                if len(inv_date) == 10:
                    break
            if len(inv_date) == 10:
                break

    # Search totals/roundoff/credit note from final page backwards using markdown-cleaned text
    rev_plain_clean = "\n".join(
        reversed([
            "\n".join([ln for ln in (_strip_md(re.sub(r"\|+", " ", l)) for l in pp.splitlines()) if ln])
            for pp in plain_pages
        ])
    )
    rev_lines_bot = "\n".join(reversed(rev_plain_clean.splitlines()))
    amount_in_words = extract_amount_in_words(rev_plain_clean)
    amount_in_words_bot = extract_amount_in_words(rev_lines_bot)

    def _clean_total_str(raw_num: str) -> float:
        m_sp = re.fullmatch(r"([0-9,]+)[ \t]+(\d{2})", raw_num.strip())
        if m_sp:
            return float(f"{m_sp.group(1).replace(',', '')}.{m_sp.group(2)}")
        return clean_num(raw_num)

    inv_total = 0.0
    for text_src, pats in (
        (rev_plain_clean, [
            r"(?:Net\s*(?:Amount\s*)?(?:Payable|Receivable)|(?:Receivable|Collectable)\s*Amt(?:ount)?|Payable\s*Amt)(?:\s*\([^\)]*\))?\s*[:\-]?\s*(?:₹|INR|Rs\.?)?\s*([0-9,]+(?:[.,]\d{1,2}|[ \t]+\d{2}(?!\d))|[0-9,]{3,}(?!\d))",
            r"(?:Grand\s*Total|Invoice\s*Total|Total\s*Invoice\s*Value|Total\s*Payable)(?:\s*\([^\)]*\))?\s*[:\-]?\s*(?:₹|INR|Rs\.?)?\s*([0-9,]+(?:[.,]\d{1,2}|[ \t]+\d{2}(?!\d))|[0-9,]{2,}(?!\d))",
            r"Net\s*Amt(?:\s*Payable)?(?:\s*\([^\)]*\))?\s*[:\-]?\s*(?:₹|INR|Rs\.?)?\s*([0-9,]+(?:[.,]\d{1,2}|[ \t]+\d{2}(?!\d))|[0-9,]{3,}(?!\d))",
            r"Net\s*Amount(?:\s*after\s*TAX)?(?:\s*\([^\)]*\))?\s*[:\-]?\s*(?:₹|INR|Rs\.?)?\s*([0-9,]+(?:[.,]\d{1,2}|[ \t]+\d{2}(?!\d))|[0-9,]{3,}(?!\d))",
            r"(?<!Save\s)Bill\s*Amount(?:\s*\([^\)]*\))?\s*[:\-]?\s*(?:₹|INR|Rs\.?)?\s*([0-9,]+(?:[.,]\d{1,2}|[ \t]+\d{2}(?!\d))|[0-9,]{3,}(?!\d))",
        ]),
        (plain, [
            r"(?:^|\n)\s*TOTAL\s*\|[^\n]*\|\s*([0-9,]+\.\d{2})\s*(?:\n|$)",
        ]),
        (rev_lines_bot, [
            r"(?:^|\n)Total\b[^\n]{0,60}(?:→|₹|INR|Rs\.?)\s*([0-9,]+\.\d{1,2})",
            r"(?:^|\n)₹\s*([0-9,]+\.\d{1,2})\s*(?:\n|$)",
        ]),
    ):
        for pat in pats:
            for m in re.finditer(pat, text_src, re.IGNORECASE):
                cand_val = _clean_total_str(m.group(1))
                if cand_val >= 1.0:
                    inv_total = cand_val
                    break
                elif inv_total == 0.0 and cand_val > 0.0:
                    inv_total = cand_val
            if inv_total >= 1.0:
                break
        if inv_total >= 1.0:
            break

    credit_note = 0.0
    m_cn = re.search(
        r"Credit\s*(?:Note|Adj(?:/Payout)?)(?:\s*Amt)?(?:\s*\([^\)]*\))?\s*[:\-]?\s*(?:₹|INR|Rs\.?)?\s*(-?\s*[0-9,]+\.\d{1,2})",
        rev_plain_clean,
        re.IGNORECASE,
    )
    if m_cn:
        credit_note = round2(abs(clean_num(m_cn.group(1))))

    round_off = footer_hints.get("roundOff", 0.0)
    printed_round_off_found = bool(round_off != 0.0)
    m_ro = re.search(r"(?:Less\s*:\s*)?Round\s*Off(?:\s*Amt)?\s*[:\-]?\s*(?:₹|INR|Rs\.?)?\s*(\(?-\)?\s*\d+\.\d{2}-?|[-+]?\d+\.\d{2}-?)", rev_plain_clean, re.IGNORECASE)
    if m_ro:
        round_off = clean_num(m_ro.group(1))
        if m_ro.group(0).lower().startswith("less") and round_off > 0:
            round_off = -round_off
        printed_round_off_found = True

    if inv_total == 0.0 and footer_hints.get("table_total_last", 0.0) > 0:
        inv_total = round2(footer_hints["table_total_last"])

    summary_taxable = 0.0
    summary_cgst = 0.0
    summary_sgst = 0.0
    summary_igst = 0.0
    summary_cess = 0.0
    summary_credit_note = 0.0
    summary_pre_tax_disc_total = 0.0
    summary_cn_candidates: List[float] = []
    dedicated_cn_total = 0.0
    summary_discount_kv = 0.0
    summary_cash_disc_kv = 0.0
    other_charges = 0.0
    freight_charge_hint: Optional[Tuple[str, float, float]] = None
    summary_net_payable = 0.0
    summary_slabs: Dict[float, float] = {}
    summary_slabs_detail: List[Dict[str, Any]] = []
    hsn_rate_map: Dict[str, float] = {}

    # Scan dedicated Credit Note tables (e.g. Amazon T5: Credit Note Number | Date | Particulars | Amount)
    for mat_cn in tables:
        if not mat_cn or _is_tax_summary_table(mat_cn):
            continue
        hdr_cn = [c.strip().lower() for c in mat_cn[0]]
        joined_cn_hdr = " ".join(hdr_cn)
        if ("credit note" in joined_cn_hdr or "cr note" in joined_cn_hdr or "crn" in joined_cn_hdr) and any(
            k in joined_cn_hdr for k in ("amount", "amt", "value")
        ):
            amt_ci = max((ci for ci, ch in enumerate(hdr_cn) if any(k in ch for k in ("amount", "amt", "value"))), default=-1)
            if amt_ci != -1:
                tot_row_cn = 0.0
                row_sum_cn = 0.0
                for tr_cn in mat_cn[1:]:
                    if amt_ci >= len(tr_cn) or not re.search(r"\d", tr_cn[amt_ci]):
                        continue
                    v_cn = round2(abs(clean_num(tr_cn[amt_ci])))
                    if v_cn <= 0.0:
                        continue
                    first_c = str(tr_cn[0] or "").strip().lower()
                    if first_c == "total" or first_c.startswith("total"):
                        tot_row_cn = v_cn
                    else:
                        row_sum_cn = round2(row_sum_cn + v_cn)
                cand_ded_cn = tot_row_cn if tot_row_cn > 0.0 else row_sum_cn
                if cand_ded_cn > 0.0:
                    dedicated_cn_total = cand_ded_cn

    if summary_discount_kv == 0.0:
        for ln_d in reversed(plain_lines_clean[-40:]):
            m_disc_ln = re.search(
                r"(?:^|\b)(?:less\s*[:\-]?\s*)?(cash\s+|trade\s+|spl\.?\s+)?discount(?:\s+allowed)?\s*[:\-]\s*(?:₹|rs\.?|inr)?\s*([0-9][0-9,]*\.\d{2})\b",
                ln_d,
                re.IGNORECASE,
            )
            if m_disc_ln:
                dv = clean_num(m_disc_ln.group(2))
                if dv > 0:
                    if str(m_disc_ln.group(1) or "").strip().lower() == "cash":
                        summary_cash_disc_kv = dv
                    else:
                        summary_discount_kv = dv
                    break

    # Extract explicit TCS (post-tax addition, e.g. "Add: TCS @ 0.1%: 245.00"), below-table Freight/Packing/Courier charges,
    # and plain-text footer Taxable/CGST/SGST/IGST totals (when no HSN tax-summary table exists).
    plain_footer_tx = 0.0
    plain_footer_cg = 0.0
    plain_footer_sg = 0.0
    plain_footer_ig = 0.0
    for ln_c in reversed(plain_lines_clean):
        if other_charges == 0.0:
            m_tcs = re.search(
                r"(?:^|\b)(?:add\s*[:\-]?\s*)?tcs(?:\s*(?:@\s*\d+(?:\.\d+)?\s*%|u/s\s*206c[^\s:]*|on\s+sale[^\s:]*))?\s*[:\-]\s*(?:₹|rs\.?|inr)?\s*([0-9][0-9,]*\.\d{1,2})\b",
                ln_c,
                re.IGNORECASE,
            )
            if m_tcs:
                tv_c = clean_num(m_tcs.group(1))
                if tv_c > 0.0:
                    other_charges = round2(tv_c)
        if freight_charge_hint is None:
            m_frt = re.search(
                r"(?:^|\b)((?:freight(?:\s*(?:&|and)\s*(?:packing|loading|handling|forwarding))?|packing(?:\s*(?:&|and)\s*forwarding)?|shipping|delivery|handling|forwarding|courier|transport)\s*(?:charges?|amt)?)\s*[:\-]\s*(?:₹|rs\.?|inr)?\s*([0-9][0-9,]*\.\d{1,2})(?:[^\n]{0,32}?(?:gst|igst)\s*@?\s*(\d+(?:\.\d+)?)\s*%)?",
                ln_c,
                re.IGNORECASE,
            )
            if m_frt:
                fv_c = clean_num(m_frt.group(2))
                fg_c = clean_num(m_frt.group(3)) if m_frt.group(3) else 0.0
                if fv_c > 0.0:
                    freight_charge_hint = (m_frt.group(1).strip(), round2(fv_c), round2(fg_c))
        if plain_footer_tx == 0.0:
            m_ptx = re.search(r"(?:^|\b)total\s+taxable\s+(?:value|amt|amount)\s*[:\-]\s*(?:₹|rs\.?|inr)?\s*([0-9][0-9,]*\.\d{2})\b", ln_c, re.IGNORECASE)
            if m_ptx:
                plain_footer_tx = round2(clean_num(m_ptx.group(1)))
        if plain_footer_cg == 0.0:
            m_pcg = re.search(r"(?:^|\b)c[\s\-]?gst\s+total\s*[:\-]\s*(?:₹|rs\.?|inr)?\s*([0-9][0-9,]*\.\d{2})\b", ln_c, re.IGNORECASE)
            if m_pcg:
                plain_footer_cg = round2(clean_num(m_pcg.group(1)))
        if plain_footer_sg == 0.0:
            m_psg = re.search(r"(?:^|\b)s[\s\-]?gst\s+total\s*[:\-]\s*(?:₹|rs\.?|inr)?\s*([0-9][0-9,]*\.\d{2})\b", ln_c, re.IGNORECASE)
            if m_psg:
                plain_footer_sg = round2(clean_num(m_psg.group(1)))
        if plain_footer_ig == 0.0:
            m_pig = re.search(r"(?:^|\b)i[\s\-]?gst\s+total\s*[:\-]\s*(?:₹|rs\.?|inr)?\s*([0-9][0-9,]*\.\d{2})\b", ln_c, re.IGNORECASE)
            if m_pig:
                plain_footer_ig = round2(clean_num(m_pig.group(1)))

    best_slab_tbl: Optional[Tuple[Tuple[int, int, float], Dict[str, Any]]] = None
    for mat in reversed(tables):
        if _is_tax_summary_table(mat):
            t_taxable = 0.0
            t_cgst = 0.0
            t_sgst = 0.0
            t_igst = 0.0
            t_cess = 0.0
            t_credit_note = 0.0
            t_pre_tax_disc_total = 0.0
            t_cn_candidates: List[float] = []
            t_discount_kv = 0.0
            t_net_payable = 0.0
            t_slabs: Dict[float, float] = {}
            t_slabs_detail: List[Dict[str, Any]] = []
            t_hsn_rate_map: Dict[str, float] = {}

            if sum(1 for r in mat for c in r if re.fullmatch(r"\s*\d{1,7}\s\d{2}\s*", str(c or ""))) >= 2:
                norm_mat: List[List[str]] = []
                for ri_m, r_m in enumerate(mat):
                    nr: List[str] = []
                    for ci_m, c_m in enumerate(r_m):
                        cs = str(c_m or "").strip()
                        cs = re.sub(r"^([-+]?\d{1,7})\s(\d{2})$", r"\1.\2", cs)
                        if ci_m == 0 and ri_m > 0:
                            cs = re.sub(r"\b(\d{1,2})\s+(\d{3})\b", r"\1.\2", cs)
                        nr.append(cs)
                    norm_mat.append(nr)
                mat = norm_mat
            # Also inspect all rows (including <thead> row 0) for rightmost KV pairs (e.g. SUB TOTAL / DISCOUNT / SGST AMT / CGST AMT / NET AMT)
            for tr_kv in mat:
                if len(tr_kv) >= 2 and re.search(r"\d", tr_kv[-1]):
                    lbl_r = tr_kv[-2].strip().lower()
                    val_r = clean_num(tr_kv[-1])
                    if val_r <= 0:
                        continue
                    if "grand total" in lbl_r or "net amt" in lbl_r or "net payable" in lbl_r or "receivable" in lbl_r:
                        t_net_payable = val_r
                    elif ("%" not in lbl_r and "rate" not in lbl_r) and (
                        "sgst pay" in lbl_r or "sgst amt" in lbl_r or "sgst amount" in lbl_r
                        or re.fullmatch(r"(?:output\s+)?(?:sgst|utgst|state\s+tax)", lbl_r.rstrip(":"))
                    ) and t_sgst == 0.0:
                        t_sgst = val_r
                    elif ("%" not in lbl_r and "rate" not in lbl_r) and (
                        "cgst pay" in lbl_r or "cgst amt" in lbl_r or "cgst amount" in lbl_r
                        or re.fullmatch(r"(?:output\s+)?(?:cgst|central\s+tax)", lbl_r.rstrip(":"))
                    ) and t_cgst == 0.0:
                        t_cgst = val_r
                    elif ("%" not in lbl_r and "rate" not in lbl_r) and (
                        "igst pay" in lbl_r or "igst amt" in lbl_r or "igst amount" in lbl_r
                        or re.fullmatch(r"(?:output\s+)?(?:igst|integrated\s+tax)", lbl_r.rstrip(":"))
                    ) and t_igst == 0.0:
                        t_igst = val_r
                    elif "sub total" in lbl_r or "subtotal" in lbl_r:
                        t_taxable = val_r
                    elif ("discount" in lbl_r or "cash disc" in lbl_r) and "%" not in lbl_r:
                        t_discount_kv = val_r
            h0 = [c.lower() for c in mat[0]]
            has_h1 = len(mat) > 1 and any(any(k in c.lower() for k in ("rate", "amt", "amount")) for c in mat[1]) and not any("total" in c.lower() for c in mat[1])
            h1 = [c.lower() for c in mat[1]] if has_h1 else [""] * len(h0)
            h0_filled = list(h0)
            for ci in range(1, len(h0_filled)):
                if not h0_filled[ci].strip() and any(k in h0_filled[ci - 1] for k in ("cgst", "central", "sgst", "utgst", "state", "igst", "integrated", "cess")):
                    h0_filled[ci] = h0_filled[ci - 1]
            ncols_ts = max(len(h0_filled), len(h1))
            taxable_col_idx = -1
            hsn_col_idx = -1
            tot_tax_col_idx = -1
            cg_rate_idx = cg_amt_idx = sg_rate_idx = sg_amt_idx = ig_rate_idx = ig_amt_idx = cs_amt_idx = -1

            # Detect OCR-flattened colspan multi-column tax summary headers (e.g. METRO:
            # row 0 has [HSN, Taxable, CGST, SGST, IGST, Cess, Total Tax, '', '', '', '']
            # while row 1 has ['', '', Rate (%), Amt, Rate (%), Amt, Rate (%), Amt, Rate (%), Amt, ''])
            h1_rate_cols = [ci for ci, c1 in enumerate(h1) if "rate" in c1] if has_h1 else []
            ordered_tax_groups: List[str] = []
            for c0 in h0:
                cl = c0.strip().lower()
                if ("cgst" in cl or "central" in cl) and "cgst" not in ordered_tax_groups:
                    ordered_tax_groups.append("cgst")
                elif ("sgst" in cl or "utgst" in cl or "state gst" in cl or "state tax" in cl) and "sgst" not in ordered_tax_groups:
                    ordered_tax_groups.append("sgst")
                elif ("igst" in cl or "integrated" in cl) and "igst" not in ordered_tax_groups:
                    ordered_tax_groups.append("igst")
                elif "cess" in cl and "cess" not in ordered_tax_groups:
                    ordered_tax_groups.append("cess")

            tax_desc_col_idx = -1
            tax_pct_col_idx = -1
            generic_tax_amt_idx = -1
            if has_h1 and len(h1_rate_cols) >= 2 and len(ordered_tax_groups) >= 2:
                # Bind HSN / Taxable from row 0 before the first Rate column, and pair each Rate+Amt with ordered_tax_groups
                for ci in range(ncols_ts):
                    c0 = h0[ci] if ci < len(h0) else ""
                    if hsn_col_idx == -1 and ("hsn" in c0 or "sac" in c0):
                        hsn_col_idx = ci
                    if taxable_col_idx == -1 and ("taxable" in c0 or "taxa." in c0 or ("class" in h0 and c0.strip() == "total")):
                        taxable_col_idx = ci
                for grp, r_ci in zip(ordered_tax_groups, h1_rate_cols):
                    a_ci = r_ci + 1 if (r_ci + 1 < ncols_ts and any(k in h1[r_ci + 1] for k in ("amt", "amount", "val"))) else -1
                    if a_ci != -1 and a_ci < len(h0) and "total tax" in h0[a_ci]:
                        a_ci = -1
                    if grp == "cgst":
                        cg_rate_idx, cg_amt_idx = r_ci, a_ci
                    elif grp == "sgst":
                        sg_rate_idx, sg_amt_idx = r_ci, a_ci
                    elif grp == "igst":
                        ig_rate_idx, ig_amt_idx = r_ci, a_ci
                    elif grp == "cess" and cs_amt_idx == -1:
                        cs_amt_idx = a_ci
                for ci in range(ncols_ts):
                    if tot_tax_col_idx == -1 and "total tax" in (h0[ci] if ci < len(h0) else ""):
                        tot_tax_col_idx = ci
            else:
                for ci in range(ncols_ts):
                    c0 = h0_filled[ci] if ci < len(h0_filled) else ""
                    c1 = h1[ci] if ci < len(h1) else ""
                    ch = (c0 + " " + c1).strip()
                    c1_is_taxable = ("taxable" in c1 or "assessable" in c1 or "taxa." in c1) and not any(
                        k in c1 for k in ("cgst", "sgst", "utgst", "igst", "cess")
                    )
                    if tax_desc_col_idx == -1 and any(k in ch for k in ("tax desc", "gst desc", "tax type", "tax name", "tax slab", "gst slab", "particulars", "slab")):
                        tax_desc_col_idx = ci
                    if taxable_col_idx == -1 and ("taxable" in ch or "taxa." in ch or ("class" in h0 and ("sub total" in ch or "subtotal" in ch or c0.strip() == "total"))):
                        taxable_col_idx = ci
                    if hsn_col_idx == -1 and ("hsn" in ch or "sac" in ch):
                        hsn_col_idx = ci
                    if c1_is_taxable:
                        continue
                    if ("cgst" in ch or "central" in ch or (c0.strip() == "cost" and "sgst" in " ".join(h0_filled))):
                        if "rate" in c1 or "%" in ch:
                            cg_rate_idx = ci
                        elif cg_amt_idx == -1:
                            cg_amt_idx = ci
                    elif "sgst" in ch or "utgst" in ch or "state gst" in ch or "state tax" in ch:
                        if "rate" in c1 or "%" in ch:
                            sg_rate_idx = ci
                        elif sg_amt_idx == -1:
                            sg_amt_idx = ci
                    elif "igst" in ch or "integrated" in ch:
                        if "rate" in c1 or "%" in ch:
                            ig_rate_idx = ci
                        elif ig_amt_idx == -1:
                            ig_amt_idx = ci
                    elif "cess" in ch and "rate" not in c1 and "%" not in ch and cs_amt_idx == -1:
                        cs_amt_idx = ci
                    elif generic_tax_amt_idx == -1 and any(k in ch for k in ("taxamt", "tax amt", "tax amount")):
                        generic_tax_amt_idx = ci
                    elif tax_pct_col_idx == -1 and (ch in ("tax %", "tax%", "rate") or ("tax" in ch and "%" in ch)) and "amt" not in ch:
                        tax_pct_col_idx = ci

            hdr_cells = h0
            data_row_start = 2 if has_h1 else 1
            # Merge split descriptor-only summary rows (e.g. 810b2671 T2 row 1 has CGST 2.500 + SGST 2.500 and row 2 has amounts)
            if 0 <= tax_desc_col_idx and data_row_start < len(mat):
                raw_dr = list(mat[data_row_start:])
                merged_dr: List[List[str]] = []
                ri_dr = 0
                while ri_dr < len(raw_dr):
                    r_cur = raw_dr[ri_dr]
                    if ri_dr + 1 < len(raw_dr) and tax_desc_col_idx < len(r_cur):
                        r_nxt = raw_dr[ri_dr + 1]
                        d_cur = str(r_cur[tax_desc_col_idx] or "").strip()
                        d_nxt = str(r_nxt[tax_desc_col_idx] or "").strip() if tax_desc_col_idx < len(r_nxt) else ""
                        cur_dec_cnt = sum(1 for ci_x, c_x in enumerate(r_cur) if ci_x != tax_desc_col_idx and re.search(r"\d+\.\d{2}", str(c_x or "")))
                        nxt_dec_cnt = sum(1 for ci_x, c_x in enumerate(r_nxt) if ci_x != tax_desc_col_idx and re.search(r"\d+\.\d{2}", str(c_x or "")))
                        if (
                            re.search(r"(?:c[\s\-]?gst|cost|s[\s\-]?gst|scst|utgst|i[\s\-]?gst)", d_cur, re.IGNORECASE)
                            and not d_nxt
                            and cur_dec_cnt == 0
                            and nxt_dec_cnt >= 2
                            and "total" not in " ".join(str(x or "").lower() for x in r_nxt)
                        ):
                            w_len = max(len(r_cur), len(r_nxt))
                            m_row: List[str] = []
                            for ci_x in range(w_len):
                                v_c = str(r_cur[ci_x] if ci_x < len(r_cur) else "").strip()
                                v_n = str(r_nxt[ci_x] if ci_x < len(r_nxt) else "").strip()
                                if ci_x == tax_desc_col_idx:
                                    m_row.append(d_cur)
                                elif v_n:
                                    m_row.append(v_n)
                                else:
                                    m_row.append(v_c)
                            merged_dr.append(m_row)
                            ri_dr += 2
                            continue
                    merged_dr.append(r_cur)
                    ri_dr += 1
                if len(merged_dr) < len(raw_dr):
                    mat = list(mat[:data_row_start]) + merged_dr

            comp_cgst = comp_sgst = comp_igst = 0.0
            comp_from_comb_split = False
            comp_slabs_seen: set = set()
            if tax_desc_col_idx != -1 and taxable_col_idx != -1 and generic_tax_amt_idx == -1 and cg_amt_idx == -1 and (taxable_col_idx + 1) < ncols_ts:
                # Amazon summary table sometimes drops "Tax Amt" header (shifts into Total Margin) or inserts a blank Pcs column (+1 right shift)
                for tr_probe in mat[data_row_start:]:
                    if taxable_col_idx + 1 >= len(tr_probe):
                        continue
                    td_p = str(tr_probe[tax_desc_col_idx] or "").lower()
                    m_rp = re.search(r"(?:c[\s\-]?gst|cost)\s*(\d+(?:\.\d+)?)\s*%?\s*[+&/,]\s*(?:s[\s\-]?gst|scst|utgst)\s*(\d+(?:\.\d+)?)", td_p, re.IGNORECASE)
                    if not m_rp:
                        continue
                    r_p = round2(float(m_rp.group(1)) + float(m_rp.group(2)))
                    tx_p = clean_num(tr_probe[taxable_col_idx])
                    nx_p = clean_num(tr_probe[taxable_col_idx + 1])
                    if r_p > 0.0 and tx_p > 50.0 and nx_p > 0.50 and abs(tx_p * r_p / 100.0 - nx_p) <= max(0.50, tx_p * 0.015):
                        generic_tax_amt_idx = taxable_col_idx + 1
                        break
                    if taxable_col_idx + 2 < len(tr_probe):
                        tx_p2 = clean_num(tr_probe[taxable_col_idx + 1])
                        nx_p2 = clean_num(tr_probe[taxable_col_idx + 2])
                        if r_p > 0.0 and tx_p2 > 50.0 and nx_p2 > 0.50 and abs(tx_p2 * r_p / 100.0 - nx_p2) <= max(0.50, tx_p2 * 0.015):
                            taxable_col_idx = taxable_col_idx + 1
                            generic_tax_amt_idx = taxable_col_idx + 1
                            break
            is_comp_tbl = (tax_desc_col_idx != -1 and generic_tax_amt_idx != -1 and cg_amt_idx == -1 and sg_amt_idx == -1 and ig_amt_idx == -1)

            def _summary_amt_row(tr_r: List[str], col_i: int) -> float:
                if not (0 <= col_i < len(tr_r)):
                    return 0.0
                cell_s = str(tr_r[col_i] or "")
                if "%" not in cell_s and re.search(r"\d", cell_s):
                    return clean_num(cell_s)
                if "%" in cell_s and (col_i + 1) < len(tr_r):
                    nxt_s = str(tr_r[col_i + 1] or "")
                    if "%" not in nxt_s and re.search(r"\d", nxt_s):
                        return clean_num(nxt_s)
                return 0.0

            for tr_idx, tr in enumerate(mat[data_row_start:], start=data_row_start):
                joined_tr = " ".join(tr).lower()
                # Check rightmost 2 cells on MARG Tax Summary for SUB TOTAL / CGST PAYBLE / SGST PAYBLE / GRAND TOTAL
                if len(tr) >= 2:
                    lbl_r = tr[-2].strip().lower()
                    val_r = clean_num(tr[-1])
                    if "grand total" in lbl_r and val_r > 0:
                        t_net_payable = val_r
                    elif ("sgst pay" in lbl_r) and val_r > 0:
                        t_sgst = val_r
                    elif ("cgst pay" in lbl_r) and val_r > 0:
                        t_cgst = val_r
                    elif "sub total" in lbl_r and val_r > 0:
                        t_taxable = val_r

                if "total" in (tr[0].lower() if tr else "") or joined_tr.startswith("total"):
                    if len(tr) <= 3 and len(hdr_cells) <= 3 and any("net payable" in h and "taxable" in h for h in hdr_cells):
                        m_nums = parse_nums_in_cell(" ".join(tr[1:]))
                        if m_nums:
                            t_net_payable = round2(m_nums[-1])
                            if len(m_nums) >= 6 and m_nums[4] > 0 and abs((m_nums[1] - m_nums[2] - m_nums[3]) - m_nums[4]) <= 1.50:
                                t_taxable = round2(m_nums[4])
                                if m_nums[5] > 0 and abs((m_nums[4] + m_nums[5]) - t_net_payable) <= 2.50 and t_cgst == 0.0 and t_sgst == 0.0 and t_igst == 0.0:
                                    if is_interstate:
                                        t_igst = round2(m_nums[5])
                                    else:
                                        half_s = _equal_local_tax_half(t_taxable, 0.0, m_nums[5])
                                        t_cgst = half_s
                                        t_sgst = half_s
                    if len(tr) == len(hdr_cells) and any(k in h for h in hdr_cells for k in ("net payable", "credit note", "credit adj", "payout", "taxable")):
                        row_net_val = 0.0
                        for h_n, val_n in zip(hdr_cells, tr):
                            if "net payable" in h_n and re.search(r"\d", val_n):
                                vn = clean_num(val_n)
                                if vn > 0:
                                    row_net_val = vn
                                    t_net_payable = vn
                        row_pre_disc_sum = 0.0
                        for h, val in zip(hdr_cells, tr):
                            if not re.search(r"\d", val):
                                continue
                            v = clean_num(val)
                            if any(k in h for k in ("credit note", "credit adj", "payout")) and abs(v) > 0:
                                if (t_net_payable > 0 and abs(abs(v) - t_net_payable) <= 1.0) or (
                                    row_net_val > 0 and abs(abs(v) - row_net_val) <= 1.0
                                ):
                                    continue
                                cn_v = round2(abs(v))
                                if cn_v not in t_cn_candidates:
                                    t_cn_candidates.append(cn_v)
                                if t_credit_note == 0.0:
                                    t_credit_note = cn_v
                            elif "taxable" in h and v > 0:
                                t_taxable = v
                            elif (
                                any(k in h for k in ("sch amt", "scheme amt", "sch disc", "rs disc", "disc amt", "discount"))
                                and not any(k in h for k in ("credit", "payout", "post", "net", "taxable", "gross", "%"))
                                and v > 0
                            ):
                                row_pre_disc_sum = round2(row_pre_disc_sum + v)
                        if row_pre_disc_sum > 0.0 and t_pre_tax_disc_total == 0.0:
                            t_pre_tax_disc_total = row_pre_disc_sum
                    if taxable_col_idx != -1 and taxable_col_idx < len(tr) and re.search(r"\d", tr[taxable_col_idx]):
                        t_taxable = clean_num(tr[taxable_col_idx])
                    if cg_amt_idx != -1 and cg_amt_idx < len(tr) and re.search(r"\d", tr[cg_amt_idx]):
                        t_cgst = clean_num(tr[cg_amt_idx])
                    if sg_amt_idx != -1 and sg_amt_idx < len(tr) and re.search(r"\d", tr[sg_amt_idx]):
                        t_sgst = clean_num(tr[sg_amt_idx])
                    if ig_amt_idx != -1 and ig_amt_idx < len(tr) and re.search(r"\d", tr[ig_amt_idx]):
                        t_igst = clean_num(tr[ig_amt_idx])
                    if cs_amt_idx != -1 and cs_amt_idx < len(tr) and re.search(r"\d", tr[cs_amt_idx]):
                        t_cess = clean_num(tr[cs_amt_idx])
                    if t_cgst == 0.0 and t_sgst == 0.0 and t_igst == 0.0:
                        nums = [clean_num(c) for c in tr if re.search(r"\d", c)]
                        if is_interstate:
                            if len(nums) >= 4 and abs((nums[1] + nums[2]) - nums[3]) <= 0.2:
                                t_taxable = nums[0]
                                t_igst = round2(nums[1] + nums[2])
                        else:
                            if len(nums) >= 4 and abs((nums[1] + nums[2]) - nums[3]) <= 0.2:
                                t_taxable, t_cgst, t_sgst = nums[0], nums[1], nums[2]
                            elif len(nums) >= 3 and abs(nums[1] - nums[2]) <= 0.2:
                                t_taxable, t_cgst, t_sgst = nums[0], nums[1], nums[2]
                    # Guard left-shifted Total rows (e.g. 810b2671 Total has 13 cells vs 15 headers) from poisoning t_taxable/t_cgst/t_sgst
                    _sd_tx_sum = round2(sum(d["taxable"] for d in t_slabs_detail)) if t_slabs_detail else 0.0
                    if _sd_tx_sum > 10.0 and (len(tr) != len(hdr_cells) or abs(t_taxable - _sd_tx_sum) > max(2.0, _sd_tx_sum * 0.02)):
                        t_taxable = _sd_tx_sum
                    if t_taxable > 10.0 and (t_cgst + t_sgst + t_igst) > t_taxable * 0.42 + 2.0:
                        t_cgst = 0.0
                        t_sgst = 0.0
                        t_igst = 0.0
                    # Heal shifted Amazon summary Total + trailing Net Payable row (e.g. a5814eb1 Total has [..., 20183.22, 1676.80, 33.77, 21860.00, 181.00] and next row has [21679.00])
                    tot_comp_tax = round2(comp_cgst + comp_sgst + comp_igst)
                    tot_sum_tax = round2(t_cgst + t_sgst + t_igst)
                    if (is_comp_tbl or any("net payable" in h for h in hdr_cells)) and t_taxable > 10.0 and tot_comp_tax > 0.0:
                        g_exp = round2(t_taxable + tot_comp_tax + t_cess)
                        cand_nums_t = [clean_num(c) for c in tr if re.search(r"\d", c)]
                        if tr_idx + 1 < len(mat):
                            next_tr = mat[tr_idx + 1]
                            if not any("total" in str(c or "").lower() for c in next_tr):
                                cand_nums_t.extend(clean_num(c) for c in next_tr if re.search(r"\d", c))
                        g_hit = next((v for v in cand_nums_t if v > t_taxable * 0.8 and abs(v - g_exp) <= 2.0), 0.0)
                        if g_hit > 0.0:
                            g_idx = cand_nums_t.index(g_hit)
                            reconciled_pair = False
                            for cn_idx, cn_v in enumerate(cand_nums_t):
                                if not (0.0 < cn_v < g_hit * 0.25):
                                    continue
                                if (
                                    abs(cn_v - tot_comp_tax) <= 1.0
                                    or abs(cn_v - tot_sum_tax) <= 1.0
                                    or (comp_cgst > 0 and abs(cn_v - comp_cgst) <= 0.5)
                                    or (comp_sgst > 0 and abs(cn_v - comp_sgst) <= 0.5)
                                    or (t_cgst > 0 and abs(cn_v - t_cgst) <= 0.5)
                                    or (t_sgst > 0 and abs(cn_v - t_sgst) <= 0.5)
                                ):
                                    continue
                                for np_idx in range(g_idx + 1, len(cand_nums_t)):
                                    np_v = cand_nums_t[np_idx]
                                    if (
                                        np_v > g_hit * 0.50
                                        and abs(np_v - t_taxable) > 2.0
                                        and abs(np_v - g_hit) > 1.0
                                        and abs((g_hit - cn_v) - np_v) <= 1.50
                                    ):
                                        t_net_payable = round2(np_v)
                                        cn_r = round2(cn_v)
                                        t_credit_note = cn_r
                                        if cn_r not in t_cn_candidates:
                                            t_cn_candidates.append(cn_r)
                                        reconciled_pair = True
                                        break
                                if reconciled_pair:
                                    break
                            if not reconciled_pair and t_net_payable > 10.0 and abs(g_exp - t_net_payable) <= 1.50:
                                t_credit_note = 0.0
                                t_cn_candidates.clear()
                            elif not reconciled_pair and t_net_payable < g_hit * 0.25:
                                t_net_payable = round2(g_hit)
                                if t_credit_note >= g_hit * 0.50:
                                    t_credit_note = 0.0
                    continue

                probe_Comb_row = False
                if not is_comp_tbl and 0 <= tax_desc_col_idx < len(tr):
                    td_probe_s = re.sub(r"[*_~]+", "", tr[tax_desc_col_idx]).strip().lower()
                    if re.search(
                        r"(?:c[\s\-]?gst|cost)\s*(\d+(?:\.\d+)?)\s*%?\s*[+&/,]\s*(?:s[\s\-]?gst|scst|utgst)\s*(\d+(?:\.\d+)?)",
                        td_probe_s,
                        re.IGNORECASE,
                    ):
                        pr_tx = clean_num(tr[taxable_col_idx]) if (0 <= taxable_col_idx < len(tr)) else 0.0
                        pr_cg = _summary_amt_row(tr, cg_amt_idx)
                        pr_sg = _summary_amt_row(tr, sg_amt_idx)
                        pr_gen = clean_num(tr[generic_tax_amt_idx]) if (0 <= generic_tax_amt_idx < len(tr)) else 0.0
                        if (
                            taxable_col_idx == -1
                            or pr_tx == 0.0
                            or (pr_cg == 0.0 and pr_gen == 0.0)
                            or ((pr_cg + pr_sg) > pr_tx * 0.42 + 2.0)
                        ):
                            probe_Comb_row = True

                if (is_comp_tbl or probe_Comb_row) and 0 <= tax_desc_col_idx < len(tr):
                    td_name = re.sub(r"[*_~]+", "", tr[tax_desc_col_idx]).strip().lower()
                    c_tx = clean_num(tr[taxable_col_idx]) if (0 <= taxable_col_idx < len(tr)) else 0.0
                    c_pct = clean_num(tr[tax_pct_col_idx]) if (0 <= tax_pct_col_idx < len(tr)) else 0.0
                    c_amt = clean_num(tr[generic_tax_amt_idx]) if (0 <= generic_tax_amt_idx < len(tr)) else 0.0
                    m_comb_cs = re.search(
                        r"(?:c[\s\-]?gst|cost)\s*(\d+(?:\.\d+)?)\s*%?\s*[+&/,]\s*(?:s[\s\-]?gst|scst|utgst)\s*(\d+(?:\.\d+)?)",
                        td_name,
                        re.IGNORECASE,
                    )
                    is_igst_row = bool(re.match(r"^(?:i[\s\-]?gst|integrated)", td_name))
                    exp_comp_rate = 0.0
                    if m_comb_cs:
                        g1_cs = float(m_comb_cs.group(1))
                        g2_cs = float(m_comb_cs.group(2))
                        if (g1_cs == 0.0 or g2_cs == 0.0) and c_amt == 0.0 and c_tx > 0.0:
                            # OCR typo like 'COST 9.000 + SCST 0.000' with printed Tax=0.00 -> genuine 0% exempt slab
                            exp_comp_rate = 0.0
                        else:
                            exp_comp_rate = round2(g1_cs + g2_cs)
                    elif c_pct > 0.0:
                        exp_comp_rate = round2(c_pct) if is_igst_row else round2(c_pct * 2.0)
                    else:
                        m_td_p = re.search(r"(\d+(?:\.\d+)?)\s*%", td_name)
                        if m_td_p:
                            pr_v = float(m_td_p.group(1))
                            exp_comp_rate = round2(pr_v) if is_igst_row else round2(pr_v * 2.0)

                    row_tx_cap = round2(sum(rw_x["taxable"] for rw_x in rows)) if rows else 0.0
                    ref_tx_cap = c_tx if c_tx > 0.0 else (t_taxable if t_taxable > 0.0 else row_tx_cap)
                    if (
                        (c_tx == 0.0)
                        or (generic_tax_amt_idx == -1 and c_amt == 0.0)
                        or (c_tx > 0.0 and c_amt > c_tx * 0.42 + 2.0)
                        or (ref_tx_cap > 0.0 and c_amt > ref_tx_cap * 0.42 + 2.0)
                    ) and exp_comp_rate > 0.0:
                        cand_nums: List[float] = []
                        for ci_r in range(tax_desc_col_idx + 1, len(tr)):
                            cell_s = str(tr[ci_r] or "").strip()
                            if not re.search(r"\d", cell_s) or "%" in cell_s:
                                continue
                            for nv in parse_nums_in_cell(cell_s):
                                if nv > 0.0:
                                    cand_nums.append(round2(nv))
                        rate_div = 100.0 if (m_comb_cs or is_igst_row) else 200.0
                        slab_tx_targets: List[float] = []
                        if rows:
                            rate_full = round2(exp_comp_rate if (m_comb_cs or is_igst_row) else exp_comp_rate)
                            slab_sum_r = round2(sum(rw_x["taxable"] for rw_x in rows if abs(rw_x.get("gstRate", 0.0) - rate_full) <= 0.1))
                            if slab_sum_r > 0:
                                slab_tx_targets.append(slab_sum_r)
                        rate_cands_try = [exp_comp_rate]
                        if exp_comp_rate not in (0.0, 3.0, 5.0, 12.0, 18.0, 28.0) and m_comb_cs:
                            g1_try = float(m_comb_cs.group(1))
                            g2_try = float(m_comb_cs.group(2))
                            for _ht in (g1_try, g2_try):
                                if round2(_ht * 2.0) in (3.0, 5.0, 12.0, 18.0, 28.0) and round2(_ht * 2.0) not in rate_cands_try:
                                    rate_cands_try.append(round2(_ht * 2.0))
                        best_pair_score: Optional[Tuple[int, int, int, float]] = None
                        best_pair: Optional[Tuple[float, float]] = None
                        for rt_idx_t, try_rt in enumerate(rate_cands_try):
                            for i_tx, cand_tx_v in enumerate(cand_nums):
                                for j_amt, cand_amt_v in enumerate(cand_nums):
                                    if j_amt <= i_tx:
                                        continue
                                    exp_tax_v = round2(cand_tx_v * try_rt / rate_div)
                                    if exp_tax_v <= 0.0:
                                        continue
                                    rel_err = abs(cand_amt_v - exp_tax_v) / max(1.0, exp_tax_v)
                                    if (
                                        cand_tx_v > cand_amt_v
                                        and cand_amt_v <= cand_tx_v * 0.42 + 2.0
                                        and (abs(cand_amt_v - exp_tax_v) <= 0.50 or rel_err <= 0.015)
                                    ):
                                        is_exact_rt = 1 if rt_idx_t == 0 else 0
                                        is_adj = 1 if (j_amt == i_tx + 1) else 0
                                        slab_match = 1 if any(abs(cand_tx_v - stx) <= max(1.5, stx * 0.01) for stx in slab_tx_targets) else 0
                                        sc = (is_exact_rt, is_adj, slab_match, -rel_err)
                                        if best_pair_score is None or sc > best_pair_score:
                                            best_pair_score = sc
                                            best_pair = (cand_tx_v, cand_amt_v)
                        if best_pair is not None:
                            c_tx, c_amt = best_pair

                    eff_cap_tx = c_tx if c_tx > 0.0 else ref_tx_cap
                    if eff_cap_tx > 0.0 and (c_amt > eff_cap_tx * 0.42 + 2.0 or (c_tx == 0.0 and abs(c_amt - eff_cap_tx) <= 1.0)):
                        continue

                    if m_comb_cs and c_amt == 0.0 and exp_comp_rate == 0.0 and c_tx > 0.0:
                        k_s = (0.0, round2(c_tx))
                        if k_s not in comp_slabs_seen:
                            comp_slabs_seen.add(k_s)
                            t_slabs[0.0] = round2(t_slabs.get(0.0, 0.0) + c_tx)
                            t_slabs_detail.append({"hsn": "", "rate": 0.0, "taxable": round2(c_tx), "cgst": 0.0, "sgst": 0.0, "igst": 0.0, "cess": 0.0, "from_comb_split": True})
                        continue
                    if m_comb_cs and c_amt > 0:
                        full_r = round2(exp_comp_rate) if exp_comp_rate > 0 else round2(float(m_comb_cs.group(1)) + float(m_comb_cs.group(2)))
                        if c_tx > 0.0 and full_r not in (0.0, 3.0, 5.0, 12.0, 18.0, 28.0):
                            eff_pct_c = (c_amt / c_tx) * 100.0
                            for _std_r in (3.0, 5.0, 12.0, 18.0, 28.0):
                                if abs(eff_pct_c - _std_r) <= 0.45:
                                    full_r = _std_r
                                    break
                        half_amt = _equal_local_tax_half(c_tx, full_r, c_amt)
                        comp_cgst = round2(comp_cgst + half_amt)
                        comp_sgst = round2(comp_sgst + half_amt)
                        comp_from_comb_split = True
                        k_s = (full_r, round2(c_tx))
                        if c_tx > 0 and k_s not in comp_slabs_seen:
                            comp_slabs_seen.add(k_s)
                            t_slabs[full_r] = round2(t_slabs.get(full_r, 0.0) + c_tx)
                            t_slabs_detail.append({"hsn": "", "rate": full_r, "taxable": round2(c_tx), "cgst": round2(half_amt), "sgst": round2(half_amt), "igst": 0.0, "cess": 0.0, "from_comb_split": True})
                        continue
                    if re.match(r"^(?:c[\s\-]?gst|cost|central)", td_name):
                        comp_cgst = round2(comp_cgst + c_amt)
                        full_r = round2(c_pct * 2.0) if c_pct > 0 else 0.0
                        k_s = (full_r, round2(c_tx))
                        if c_tx > 0 and k_s not in comp_slabs_seen:
                            comp_slabs_seen.add(k_s)
                            t_slabs[full_r] = round2(t_slabs.get(full_r, 0.0) + c_tx)
                            t_slabs_detail.append({"hsn": "", "rate": full_r, "taxable": round2(c_tx), "cgst": round2(c_amt), "sgst": round2(c_amt), "igst": 0.0, "cess": 0.0})
                        continue
                    elif re.match(r"^(?:s[\s\-]?gst|utgst|state)", td_name):
                        comp_sgst = round2(comp_sgst + c_amt)
                        full_r = round2(c_pct * 2.0) if c_pct > 0 else 0.0
                        k_s = (full_r, round2(c_tx))
                        if c_tx > 0 and k_s not in comp_slabs_seen:
                            comp_slabs_seen.add(k_s)
                            t_slabs[full_r] = round2(t_slabs.get(full_r, 0.0) + c_tx)
                            t_slabs_detail.append({"hsn": "", "rate": full_r, "taxable": round2(c_tx), "cgst": round2(c_amt), "sgst": round2(c_amt), "igst": 0.0, "cess": 0.0})
                        continue
                    elif re.match(r"^(?:i[\s\-]?gst|integrated)", td_name):
                        comp_igst = round2(comp_igst + c_amt)
                        full_r = round2(c_pct)
                        k_s = (full_r, round2(c_tx))
                        if c_tx > 0 and k_s not in comp_slabs_seen:
                            comp_slabs_seen.add(k_s)
                            t_slabs[full_r] = round2(t_slabs.get(full_r, 0.0) + c_tx)
                            t_slabs_detail.append({"hsn": "", "rate": full_r, "taxable": round2(c_tx), "cgst": 0.0, "sgst": 0.0, "igst": round2(c_amt), "cess": 0.0})
                        continue
                    elif td_name.startswith("tcs") or td_name.startswith("cess"):
                        continue

                cg_m = re.search(r"\b(?:cgst|cost)\s*(\d+(?:\.\d+)?)", joined_tr)
                sg_m = re.search(r"\b(?:sgst|scst)\s*(\d+(?:\.\d+)?)", joined_tr)
                ig_m = re.search(r"\bigst\s*(\d+(?:\.\d+)?)", joined_tr)
                gst_m = re.search(r"\bgst\s*(\d+(?:\.\d+)?)", joined_tr)
                slab_rate = 0.0
                has_explicit_zero = False
                if cg_m and sg_m:
                    slab_rate = round2(float(cg_m.group(1)) + float(sg_m.group(1)))
                elif ig_m:
                    slab_rate = round2(float(ig_m.group(1)))
                elif gst_m:
                    slab_rate = round2(float(gst_m.group(1)))
                elif cg_rate_idx != -1 or sg_rate_idx != -1 or ig_rate_idx != -1:
                    cgr = clean_num(tr[cg_rate_idx]) if (0 <= cg_rate_idx < len(tr) and re.search(r"\d", tr[cg_rate_idx])) else 0.0
                    sgr = clean_num(tr[sg_rate_idx]) if (0 <= sg_rate_idx < len(tr) and re.search(r"\d", tr[sg_rate_idx])) else 0.0
                    igr = clean_num(tr[ig_rate_idx]) if (0 <= ig_rate_idx < len(tr) and re.search(r"\d", tr[ig_rate_idx])) else 0.0
                    if igr > 0 and igr <= 40.0 and is_supported_gst_rate(igr):
                        slab_rate = round2(igr)
                    elif (cgr + sgr) > 0 and cgr <= 20.0 and sgr <= 20.0:
                        comb_cs = round2(cgr + sgr)
                        if comb_cs in (0, 3, 5, 12, 18, 28) and (cgr == 0 or sgr == 0 or abs(cgr - sgr) <= 0.05):
                            slab_rate = comb_cs
                        elif cgr in (1.5, 2.5, 6, 9, 14) and round2(cgr * 2.0) in (3, 5, 12, 18, 28):
                            slab_rate = round2(cgr * 2.0)
                        elif sgr in (1.5, 2.5, 6, 9, 14) and round2(sgr * 2.0) in (3, 5, 12, 18, 28):
                            slab_rate = round2(sgr * 2.0)
                        elif is_supported_gst_rate(comb_cs):
                            slab_rate = comb_cs
                    elif cgr == 0.0 and sgr == 0.0 and igr == 0.0:
                        has_explicit_zero = True
                if slab_rate == 0.0 and not has_explicit_zero:
                    pcts = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)\s*%", joined_tr)]
                    if len(pcts) >= 2 and abs(pcts[0] - pcts[1]) <= 0.1 and (pcts[0] + pcts[1]) in (0, 3, 5, 12, 18, 28):
                        slab_rate = round2(pcts[0] + pcts[1])
                        if slab_rate == 0.0:
                            has_explicit_zero = True
                    elif len(pcts) == 1 and pcts[0] in (0, 3, 5, 12, 18, 28):
                        slab_rate = round2(pcts[0])
                        if slab_rate == 0.0:
                            has_explicit_zero = True

                def _summary_amt(col_i: int) -> float:
                    if not (0 <= col_i < len(tr)):
                        return 0.0
                    cell_s = str(tr[col_i] or "")
                    if "%" not in cell_s and re.search(r"\d", cell_s):
                        return clean_num(cell_s)
                    if "%" in cell_s and (col_i + 1) < len(tr):
                        nxt_s = str(tr[col_i + 1] or "")
                        if "%" not in nxt_s and re.search(r"\d", nxt_s):
                            return clean_num(nxt_s)
                    return 0.0

                row_tx_val = clean_num(tr[taxable_col_idx]) if (0 <= taxable_col_idx < len(tr) and re.search(r"\d", tr[taxable_col_idx])) else 0.0
                row_cg_val = _summary_amt(cg_amt_idx)
                row_sg_val = _summary_amt(sg_amt_idx)
                row_ig_val = _summary_amt(ig_amt_idx)
                row_cs_val = _summary_amt(cs_amt_idx)
                row_tot_tax_val = clean_num(tr[tot_tax_col_idx]) if (0 <= tot_tax_col_idx < len(tr) and re.search(r"\d", tr[tot_tax_col_idx])) else 0.0
                # Colspan Tax % / Amount fallback (e.g. e8b1b6c8 T1: ['5,890.86', '9.00', '530.18', '9.00', '530.18', '0.00'])
                if (
                    row_tx_val > 0.0
                    and row_cg_val == 0.0
                    and row_sg_val == 0.0
                    and row_ig_val == 0.0
                    and taxable_col_idx == 0
                    and len(tr) >= 5
                    and ("cgst" in " ".join(h0) and "sgst" in " ".join(h0))
                ):
                    r1_num = clean_num(tr[1]) if re.search(r"\d", tr[1]) else 0.0
                    a1_num = clean_num(tr[2]) if re.search(r"\d", tr[2]) else 0.0
                    r2_num = clean_num(tr[3]) if re.search(r"\d", tr[3]) else 0.0
                    a2_num = clean_num(tr[4]) if re.search(r"\d", tr[4]) else 0.0
                    if (
                        r1_num in (1.5, 2.5, 6.0, 9.0, 14.0)
                        and abs((row_tx_val * r1_num / 100.0) - a1_num) <= max(0.50, row_tx_val * 0.005)
                    ):
                        slab_rate = round2(r1_num * 2.0)
                        row_cg_val = round2(a1_num)
                        if abs(r2_num - r1_num) <= 0.10 and abs((row_tx_val * r2_num / 100.0) - a2_num) <= max(0.50, row_tx_val * 0.005):
                            row_sg_val = round2(a2_num)
                        else:
                            row_sg_val = round2(a1_num)
                        if len(tr) >= 6 and re.search(r"\d", tr[5]):
                            row_cs_val = round2(clean_num(tr[5]))
                if row_ig_val == 0.0 and row_tot_tax_val > 0.0:
                    if row_cg_val > 0.0 and abs(2.0 * row_cg_val - row_tot_tax_val) <= 0.15 and abs(row_sg_val - row_cg_val) > 0.10:
                        row_sg_val = row_cg_val
                    elif row_sg_val > 0.0 and abs(2.0 * row_sg_val - row_tot_tax_val) <= 0.15 and abs(row_cg_val - row_sg_val) > 0.10:
                        row_cg_val = row_sg_val
                if row_tx_val > 0 and slab_rate > 0 and row_ig_val == 0.0:
                    exp_half_tax = round2(row_tx_val * slab_rate / 200.0)
                    if row_cg_val > 0 and (row_sg_val == 0.0 or abs(row_sg_val - exp_half_tax) > max(1.0, exp_half_tax * 0.05)) and abs(row_cg_val - exp_half_tax) <= max(0.25, exp_half_tax * 0.02):
                        row_sg_val = row_cg_val
                    elif row_sg_val > 0 and (row_cg_val == 0.0 or abs(row_cg_val - exp_half_tax) > max(1.0, exp_half_tax * 0.05)) and abs(row_sg_val - exp_half_tax) <= max(0.25, exp_half_tax * 0.02):
                        row_cg_val = row_sg_val
                if slab_rate not in (3.0, 5.0, 12.0, 18.0, 28.0) and row_tx_val > 0 and (row_cg_val + row_sg_val + row_ig_val) > 0:
                    est = ((row_cg_val + row_sg_val + row_ig_val) / row_tx_val) * 100.0
                    tol_snap = 0.6 if slab_rate == 0.0 else 0.45
                    for std in (3, 5, 12, 18, 28):
                        if abs(est - std) <= tol_snap:
                            slab_rate = float(std)
                            break
                if row_tx_val > 0 and (slab_rate > 0 or has_explicit_zero or (row_cg_val + row_sg_val + row_ig_val) == 0.0):
                    t_slabs[slab_rate] = round2(t_slabs.get(slab_rate, 0.0) + row_tx_val)
                    h_digits = ""
                    if 0 <= hsn_col_idx < len(tr):
                        h_digits = re.sub(r"[^0-9]", "", re.sub(r"\.0+\b", "", tr[hsn_col_idx]))
                        if 4 <= len(h_digits) <= 8 and slab_rate > 0:
                            t_hsn_rate_map[h_digits] = slab_rate
                    t_slabs_detail.append({
                        "hsn": h_digits,
                        "rate": slab_rate,
                        "taxable": round2(row_tx_val),
                        "cgst": round2(row_cg_val),
                        "sgst": round2(row_sg_val),
                        "igst": round2(row_ig_val),
                        "cess": round2(row_cs_val),
                    })
            row_tax_total_existing = round2(sum(r["cgst"] + r["sgst"] + r["igst"] for r in rows)) if rows else 0.0
            _comp_tx_ref = t_taxable if t_taxable > 0.0 else round2(sum(r["taxable"] for r in rows))
            _comp_tax_ok = (_comp_tx_ref <= 0.0) or ((comp_cgst + comp_sgst + comp_igst) <= _comp_tx_ref * 0.42 + 2.0)
            skip_comb_override = (
                comp_from_comb_split
                and row_tax_total_existing > 0.0
                and abs(row_tax_total_existing - (comp_cgst + comp_sgst)) <= 0.15
            )
            if not skip_comb_override and _comp_tax_ok:
                if comp_cgst > 0 and t_cgst == 0.0:
                    t_cgst = comp_cgst
                if comp_sgst > 0 and t_sgst == 0.0:
                    t_sgst = comp_sgst
                if comp_igst > 0 and t_igst == 0.0:
                    t_igst = comp_igst
            if t_taxable == 0.0 and t_slabs_detail:
                t_taxable = round2(sum(d["taxable"] for d in t_slabs_detail))
                if not skip_comb_override:
                    if t_cgst == 0.0:
                        t_cgst = round2(sum(d["cgst"] for d in t_slabs_detail))
                    if t_sgst == 0.0:
                        t_sgst = round2(sum(d["sgst"] for d in t_slabs_detail))
                    if t_igst == 0.0:
                        t_igst = round2(sum(d["igst"] for d in t_slabs_detail))
                if t_cess == 0.0:
                    t_cess = round2(sum(d["cess"] for d in t_slabs_detail))

            if t_slabs_detail:
                eff_tx = t_taxable if t_taxable > 0.0 else round2(sum(d["taxable"] for d in t_slabs_detail))
                if skip_comb_override:
                    eff_cg, eff_sg, eff_ig = t_cgst, t_sgst, t_igst
                    eff_tax_chk = round2(eff_cg + eff_sg + eff_ig) if (eff_cg + eff_sg + eff_ig) > 0.0 else round2(sum(d["cgst"] + d["sgst"] + d["igst"] for d in t_slabs_detail))
                else:
                    eff_cg = t_cgst if (t_cgst > 0.0 or t_igst > 0.0) else round2(sum(d["cgst"] for d in t_slabs_detail))
                    eff_sg = t_sgst if (t_sgst > 0.0 or t_igst > 0.0) else round2(sum(d["sgst"] for d in t_slabs_detail))
                    eff_ig = t_igst if (t_igst > 0.0 or t_cgst > 0.0 or t_sgst > 0.0) else round2(sum(d["igst"] for d in t_slabs_detail))
                    eff_tax_chk = round2(eff_cg + eff_sg + eff_ig)
                eff_cs = t_cess if t_cess > 0.0 else round2(sum(d["cess"] for d in t_slabs_detail))
                if eff_tx < 10.0 or eff_tax_chk > max(eff_tx, 1.0) * 0.42 + 2.0:
                    continue
                target_ref = t_net_payable if t_net_payable > 10.0 else (summary_net_payable if summary_net_payable > 10.0 else inv_total)
                cand_gross = round2(eff_tx + eff_tax_chk + eff_cs - t_credit_note)
                reconciles = 1 if (target_ref > 10.0 and abs(cand_gross - target_ref) <= 2.50) else 0
                all_std = 1 if all(round2(float(d.get("rate") or 0.0)) in (0.0, 3.0, 5.0, 12.0, 18.0, 28.0) for d in t_slabs_detail) else 0
                tbl_score = (reconciles, all_std, round2(eff_tx))
                if best_slab_tbl is None or tbl_score > best_slab_tbl[0]:
                    best_slab_tbl = (
                        tbl_score,
                        {
                            "taxable": round2(eff_tx),
                            "cgst": round2(eff_cg),
                            "sgst": round2(eff_sg),
                            "igst": round2(eff_ig),
                            "cess": round2(eff_cs),
                            "net_payable": round2(t_net_payable),
                            "credit_note": round2(t_credit_note),
                            "cn_candidates": list(t_cn_candidates),
                            "pre_tax_disc": round2(t_pre_tax_disc_total),
                            "discount_kv": round2(t_discount_kv),
                            "slabs": dict(t_slabs),
                            "slabs_detail": list(t_slabs_detail),
                            "hsn_rate_map": dict(t_hsn_rate_map),
                        },
                    )
            else:
                if t_net_payable > 0.0:
                    summary_net_payable = t_net_payable
                if t_discount_kv > 0.0:
                    summary_discount_kv = t_discount_kv
                if t_credit_note > 0.0 and summary_credit_note == 0.0:
                    summary_credit_note = t_credit_note
                for _cn_kv in t_cn_candidates:
                    if _cn_kv not in summary_cn_candidates:
                        summary_cn_candidates.append(_cn_kv)
                if t_pre_tax_disc_total > 0.0 and summary_pre_tax_disc_total == 0.0:
                    summary_pre_tax_disc_total = t_pre_tax_disc_total
                if t_taxable > 0.0:
                    summary_taxable = t_taxable
                if t_cgst > 0.0 and summary_cgst == 0.0:
                    summary_cgst = t_cgst
                if t_sgst > 0.0 and summary_sgst == 0.0:
                    summary_sgst = t_sgst
                if t_igst > 0.0 and summary_igst == 0.0:
                    summary_igst = t_igst
                if t_cess > 0.0 and summary_cess == 0.0:
                    summary_cess = t_cess

    if best_slab_tbl is not None:
        _bs = best_slab_tbl[1]
        summary_slabs = _bs["slabs"]
        summary_slabs_detail = _bs["slabs_detail"]
        hsn_rate_map.update(_bs["hsn_rate_map"])
        summary_taxable = _bs["taxable"]
        summary_cgst = _bs["cgst"]
        summary_sgst = _bs["sgst"]
        summary_igst = _bs["igst"]
        if _bs["cess"] > 0.0:
            summary_cess = _bs["cess"]
        if _bs["net_payable"] > 0.0:
            summary_net_payable = _bs["net_payable"]
        if _bs["credit_note"] > 0.0 and summary_credit_note == 0.0:
            summary_credit_note = _bs["credit_note"]
        for _cn_bs in _bs["cn_candidates"]:
            if _cn_bs not in summary_cn_candidates:
                summary_cn_candidates.append(_cn_bs)
        if _bs["pre_tax_disc"] > 0.0 and summary_pre_tax_disc_total == 0.0:
            summary_pre_tax_disc_total = _bs["pre_tax_disc"]
        if _bs["discount_kv"] > 0.0 and summary_discount_kv == 0.0:
            summary_discount_kv = _bs["discount_kv"]

    if amount_in_words_bot and amount_in_words and abs(amount_in_words_bot - amount_in_words) >= 1.0:
        _w_ref = 0.0
        if summary_net_payable > 10.0:
            _w_ref = summary_net_payable
        elif summary_taxable > 10.0 and (summary_cgst + summary_sgst + summary_igst) > 0.0:
            _w_ref = round2(summary_taxable + summary_cgst + summary_sgst + summary_igst + summary_cess - summary_credit_note)
        elif inv_total > 10.0:
            _w_ref = inv_total
        if _w_ref > 10.0 and abs(amount_in_words_bot - _w_ref) + 0.5 < abs(amount_in_words - _w_ref):
            amount_in_words = amount_in_words_bot

    # Parse Tally footer ledger lines (e.g. "CGST @ 2.5%: 2.50 % → 550.00" or "SGST @ 2.5% ₹ 83.18")
    footer_ledger_rates: List[Tuple[str, float, float]] = list(footer_hints.get("_ledger_rates") or [])
    if rows and footer_ledger_rates:
        row_tx_total = round2(sum(r["taxable"] for r in rows))
        if row_tx_total > 0:
            repaired_ledger_rates: List[Tuple[str, float, float]] = []
            repaired_sums: Dict[str, float] = {}
            repaired_kinds: set[str] = set()
            for kind, lrate, lamt in footer_ledger_rates:
                norm_kind = "SGST" if kind == "UTGST" else kind
                exp_comp = round2(row_tx_total * lrate / 100.0) if lrate > 0 else 0.0
                if exp_comp > 0 and lamt > exp_comp * 5.0 and abs(lamt - round(lamt)) <= 1e-6:
                    for div in (10.0, 100.0):
                        cand = round2(lamt / div)
                        if abs(cand - exp_comp) <= max(1.0, exp_comp * 0.015):
                            lamt = cand
                            repaired_kinds.add(norm_kind)
                            break
                repaired_ledger_rates.append((kind, lrate, lamt))
                repaired_sums[norm_kind] = round2(repaired_sums.get(norm_kind, 0.0) + lamt)
            if repaired_kinds:
                footer_ledger_rates = repaired_ledger_rates
                if "CGST" in repaired_kinds:
                    footer_hints["cgstTotal"] = repaired_sums["CGST"]
                if "SGST" in repaired_kinds:
                    footer_hints["sgstTotal"] = repaired_sums["SGST"]
                if "IGST" in repaired_kinds:
                    footer_hints["igstTotal"] = repaired_sums["IGST"]
    for kind, lrate, lamt in footer_ledger_rates:
        if kind == "CGST" and summary_cgst == 0.0:
            summary_cgst = lamt
        elif kind in ("SGST", "UTGST") and summary_sgst == 0.0:
            summary_sgst = lamt
        elif kind == "IGST" and summary_igst == 0.0:
            summary_igst = lamt
    seen_ledger = set(footer_ledger_rates)
    for m_arr in re.finditer(
        r"\b(CGST|SGST|UTGST|IGST)\s*@\s*(\d+(?:\.\d+)?)\s*%[^\n]{0,60}?(?:→|[:\-|]|\s)\s*(?:₹|INR|Rs\.?)?\s*([0-9,]+\.\d{2})(?!\s*%)",
        rev_plain_clean,
        re.IGNORECASE,
    ):
        kind = m_arr.group(1).upper()
        lrate = float(m_arr.group(2))
        lamt = clean_num(m_arr.group(3))
        if lamt > 0 and (kind, lrate, lamt) not in seen_ledger:
            seen_ledger.add((kind, lrate, lamt))
            footer_ledger_rates.append((kind, lrate, lamt))
            if kind == "CGST" and summary_cgst == 0.0:
                summary_cgst = lamt
            elif kind in ("SGST", "UTGST") and summary_sgst == 0.0:
                summary_sgst = lamt
            elif kind == "IGST" and summary_igst == 0.0:
                summary_igst = lamt

    # Parse inline text tax summary line (e.g. "Tax Per 5% Taxable 2477.14 SGST 61.93 CGST 61.93 IGST 0")
    for m_in in re.finditer(
        r"Tax\s*(?:Per|%)?\s*(\d+(?:\.\d+)?)\s*%?\s*Taxable\s*[:\-]?\s*([0-9,]+\.\d{2})\s*"
        r"(?:SGST\s*[:\-]?\s*([0-9,]+(?:\.\d{2})?)\s*CGST\s*[:\-]?\s*([0-9,]+(?:\.\d{2})?)|"
        r"CGST\s*[:\-]?\s*([0-9,]+(?:\.\d{2})?)\s*SGST\s*[:\-]?\s*([0-9,]+(?:\.\d{2})?))"
        r"(?:\s*IGST\s*[:\-]?\s*([0-9,]+(?:\.\d{2})?))?",
        rev_plain_clean,
        re.IGNORECASE,
    ):
        r_pct = clean_num(m_in.group(1))
        r_tx = clean_num(m_in.group(2))
        if m_in.group(3) is not None:
            r_sg, r_cg = clean_num(m_in.group(3)), clean_num(m_in.group(4))
        else:
            r_cg, r_sg = clean_num(m_in.group(5)), clean_num(m_in.group(6))
        r_ig = clean_num(m_in.group(7))
        if r_tx > 0:
            summary_taxable = round2(summary_taxable + r_tx) if summary_slabs else r_tx
            summary_cgst = round2(summary_cgst + r_cg) if summary_slabs else r_cg
            summary_sgst = round2(summary_sgst + r_sg) if summary_slabs else r_sg
            summary_igst = round2(summary_igst + r_ig) if summary_slabs else r_ig
            if r_pct > 0:
                summary_slabs[round2(r_pct)] = r_tx

    # Merged horizontal summary banner (in plain text or inside a tax summary HTML table):
    # e.g. header cell "Net Amt Credit Note Amt Net Payable" followed later in the same table (Total row)
    # by space-separated numbers ending in "... 21860.00 181.00 21679.00" (self-verified by Net - CN == NetPayable).
    if summary_net_payable == 0.0 or summary_credit_note == 0.0:
        _ban_found = False
        for _mat_b in tables:
            _has_ban_hdr = any(
                re.search(r"Net\s*(?:Amt|Amount)\s+Credit\s*Note\s*(?:Amt|Amount)?\s+Net\s*Payable", " ".join(str(c or "") for c in _rb), re.IGNORECASE)
                for _rb in _mat_b
            )
            if not _has_ban_hdr:
                continue
            for _rb in reversed(_mat_b):
                _rb_txt = " ".join(str(c or "") for c in _rb)
                _ban_nums = [clean_num(x) for x in re.findall(r"-?[0-9][0-9,]*(?:\.\d{1,2})?", _rb_txt)]
                if len(_ban_nums) >= 3:
                    _bn_net, _bn_cn, _bn_pay = _ban_nums[-3], _ban_nums[-2], _ban_nums[-1]
                    if _bn_net > 0.0 and _bn_pay > 0.0 and 0.0 <= _bn_cn < _bn_net and abs((_bn_net - _bn_cn) - _bn_pay) <= 1.00:
                        if summary_net_payable == 0.0:
                            summary_net_payable = round2(_bn_pay)
                        if _bn_cn > 0.0:
                            if summary_credit_note == 0.0:
                                summary_credit_note = round2(_bn_cn)
                            if round2(_bn_cn) not in summary_cn_candidates:
                                summary_cn_candidates.append(round2(_bn_cn))
                        _ban_found = True
                        break
            if _ban_found:
                break
        if not _ban_found:
            for _m_ban in re.finditer(
                r"Net\s*(?:Amt|Amount)\s+Credit\s*Note\s*(?:Amt|Amount)?\s+Net\s*Payable[^\n]{0,80}\n\s*([^\n]{6,220})",
                plain,
                re.IGNORECASE,
            ):
                _ban_nums = [clean_num(x) for x in re.findall(r"-?[0-9][0-9,]*(?:\.\d{1,2})?", _m_ban.group(1))]
                if len(_ban_nums) >= 3:
                    _bn_net, _bn_cn, _bn_pay = _ban_nums[-3], _ban_nums[-2], _ban_nums[-1]
                    if _bn_net > 0.0 and _bn_pay > 0.0 and 0.0 <= _bn_cn < _bn_net and abs((_bn_net - _bn_cn) - _bn_pay) <= 1.00:
                        if summary_net_payable == 0.0:
                            summary_net_payable = round2(_bn_pay)
                        if _bn_cn > 0.0:
                            if summary_credit_note == 0.0:
                                summary_credit_note = round2(_bn_cn)
                            if round2(_bn_cn) not in summary_cn_candidates:
                                summary_cn_candidates.append(round2(_bn_cn))
                        break

    # ANVI Marketing: "Gross/GST Totals: 5589.60 -317.3 5272.30 131.81 131.81 5535.92"
    m_anvi_tot = re.search(
        r"Gross\s*/\s*GST\s*Totals\s*[:\-]?\s*([0-9,]+\.\d{2})\s+(-?[0-9,]+\.\d{1,2})\s+([0-9,]+\.\d{2})\s+([0-9,]+\.\d{2})\s+([0-9,]+\.\d{2})\s+([0-9,]+\.\d{2})",
        plain,
        re.IGNORECASE,
    )
    if m_anvi_tot:
        a_tx, a_cg, a_sg, a_net = clean_num(m_anvi_tot.group(3)), clean_num(m_anvi_tot.group(4)), clean_num(m_anvi_tot.group(5)), clean_num(m_anvi_tot.group(6))
        if a_tx > 0 and abs((a_tx + a_cg + a_sg) - a_net) <= 1.50:
            summary_taxable, summary_cgst, summary_sgst = a_tx, a_cg, a_sg
            if inv_total == 0.0:
                inv_total = a_net

    # Footer scheme/DB discount fallback (only when rows did not already capture per-row discounts)
    m_sid_sch = re.search(r"Total\s+Scheme\s*(?:\([^\)]*\))?\s*[:\-]?\s*([0-9,]+\.\d{2})", plain, re.IGNORECASE)
    m_sid_db = re.search(r"DB\s+Disc\s*(?:\([^\)]*\))?\s*[:\-]?\s*([0-9,]+\.\d{2})", plain, re.IGNORECASE)
    if m_sid_sch or m_sid_db:
        sid_d = round2((clean_num(m_sid_sch.group(1)) if m_sid_sch else 0.0) + (clean_num(m_sid_db.group(1)) if m_sid_db else 0.0))
        _already_row_disc = round2(sum(float(r.get("discount") or 0.0) for r in rows))
        if sid_d > 0 and footer_hints.get("preTaxDiscount", 0.0) == 0.0 and _already_row_disc + 0.10 < sid_d:
            footer_hints["preTaxDiscount"] = sid_d

    # General multi-slab plain/pipe-delimited GST Tax Summary parser (works for ANY supplier printing
    # "Taxable Amt ... GST (%) ... GST (Amt)" outside an HTML <table> — reads ALL slabs, not just the 1st!)
    if not summary_slabs_detail:
        m_txt_slab_hdr = re.search(
            r"Taxable\s*(?:Amt|Amount|Value)(?:\s*\([^\)]*\))?[\s|]+(?:GST|Tax)\s*(?:\(%\)|%|Rate)[\s|]+(?:GST|Tax)\s*(?:Amt|Amount|\([^\)]*\))",
            plain,
            re.IGNORECASE,
        )
        if m_txt_slab_hdr:
            _valid_gst_slabs = (0.0, 0.25, 3.0, 5.0, 12.0, 18.0, 28.0, 40.0)
            _txt_slabs_found: List[Tuple[float, float, float]] = []
            _after_hdr = plain[m_txt_slab_hdr.end():m_txt_slab_hdr.end() + 900]
            for _sln in _after_hdr.splitlines()[:14]:
                if re.search(r"\b(?:amount\s+in\s+words|net\s+payable|terms\s*&?\s*conditions|for\s+[A-Z])", _sln, re.IGNORECASE):
                    break
                for _m3 in re.finditer(r"(?<![\d.])([0-9,]+\.\d{2})\s+(\d+(?:\.\d{1,2})?)\s+([0-9,]+\.\d{2})(?![\d.])", _sln):
                    _stx = clean_num(_m3.group(1))
                    _srt = round2(clean_num(_m3.group(2)))
                    _sgst = clean_num(_m3.group(3))
                    if _stx <= 0.0 or _srt not in _valid_gst_slabs:
                        continue
                    _exp_gst = round2(_stx * _srt / 100.0)
                    if abs(_exp_gst - _sgst) <= max(0.20, _stx * 0.0025):
                        _txt_slabs_found.append((_stx, _srt, _sgst))
            if _txt_slabs_found:
                _tot_stx = 0.0
                _tot_scg = 0.0
                _tot_ssg = 0.0
                _tot_sig = 0.0
                for _stx, _srt, _sgst in _txt_slabs_found:
                    _tot_stx = round2(_tot_stx + _stx)
                    summary_slabs[_srt] = round2(summary_slabs.get(_srt, 0.0) + _stx)
                    if is_interstate:
                        _tot_sig = round2(_tot_sig + _sgst)
                        summary_slabs_detail.append({"hsn": "", "rate": _srt, "taxable": _stx, "cgst": 0.0, "sgst": 0.0, "igst": round2(_sgst), "cess": 0.0})
                    else:
                        _hf_s = _equal_local_tax_half(_stx, _srt, _sgst)
                        _tot_scg = round2(_tot_scg + _hf_s)
                        _tot_ssg = round2(_tot_ssg + _hf_s)
                        summary_slabs_detail.append({"hsn": "", "rate": _srt, "taxable": _stx, "cgst": _hf_s, "sgst": _hf_s, "igst": 0.0, "cess": 0.0})
                summary_taxable = _tot_stx
                if is_interstate:
                    summary_igst = _tot_sig
                else:
                    summary_cgst, summary_sgst = _tot_scg, _tot_ssg

    # Sree Vinayaka plain-text HSN Summary block fallback when HTML lacked closing tags
    if not summary_slabs_detail:
        m_sv_hsn = re.search(r"(?:^|\n)\s*#*\s*HSN\s*Code\s+Taxable\s+CGST%\s+CGST\s*Amt\s+SGST%\s+SGST\s*Amt\s+IGST%\s+IGST\s*Amt[^\n]*\n([\s\S]{10,600})", plain, re.IGNORECASE)
        if m_sv_hsn:
            for hln in m_sv_hsn.group(1).splitlines():
                hs = _strip_md(hln).strip()
                if not hs:
                    continue
                if re.match(r"^(?:##\s*Total|Total\s+qty|Gross\b)", hs, re.IGNORECASE):
                    break
                m_hr = re.fullmatch(r"(\d{4,8})\s+([0-9,]+\.\d{2})\s+(\d+(?:\.\d+)?)\s+([0-9,]+\.\d{2})\s+(\d+(?:\.\d+)?)\s+([0-9,]+\.\d{2})\s+(\d+(?:\.\d+)?)\s+([0-9,]+\.\d{2})", hs)
                if m_hr:
                    h_code = m_hr.group(1)
                    h_tx, c_r, c_a, s_r, s_a, i_r, i_a = [clean_num(m_hr.group(k)) for k in range(2, 9)]
                    full_rt = round2(i_r if i_r > 0 else (c_r + s_r))
                    summary_slabs[full_rt] = round2(summary_slabs.get(full_rt, 0.0) + h_tx)
                    if full_rt > 0:
                        hsn_rate_map[h_code] = full_rt
                    summary_slabs_detail.append({"hsn": h_code, "rate": full_rt, "taxable": h_tx, "cgst": c_a, "sgst": s_a, "igst": i_a, "cess": 0.0})
                elif re.fullmatch(r"([0-9,]+\.\d{2})\s+([0-9,]+\.\d{2})\s+([0-9,]+\.\d{2})\s+([0-9,]+\.\d{2})", hs):
                    t_nums = [clean_num(x) for x in hs.split()]
                    summary_taxable, summary_cgst, summary_sgst, summary_igst = t_nums[0], t_nums[1], t_nums[2], t_nums[3]

    # Apply globally/supplier learned footer KV labels (ONLY when not already extracted)
    learned_region_labels = [
        lbl for lbl in ((learned_rules or {}).get("learnedRegionLabels") or []) if isinstance(lbl, dict)
    ]
    if learned_region_labels:
        try:
            from ai_self_learning import (
                canonical_agent_name,
                canonical_label_signature,
                label_has_percent_semantics,
                normalize_region_label,
            )

            existing_row_disc_sum = round2(sum(float(r.get("discount") or 0.0) for r in rows)) if rows else 0.0
            kv_pairs: List[Tuple[str, float]] = []
            for pln in plain_lines_clean[-60:]:
                m_kv = re.match(
                    r"^\s*(.+?)\s*[:\-–]\s*(?:₹|rs\.?|inr)?\s*(-?[0-9][0-9,]*\.\d{2})\s*$",
                    _strip_md(pln),
                    re.IGNORECASE,
                )
                if not m_kv:
                    m_kv = re.match(
                        r"^\s*([A-Za-z][A-Za-z0-9\s/().%\-]{2,45}?)\s+(?:₹|rs\.?|inr)?\s*(-?[0-9][0-9,]*\.\d{2})\s*$",
                        _strip_md(pln),
                        re.IGNORECASE,
                    )
                if m_kv:
                    kv_pairs.append((m_kv.group(1).strip(), clean_num(m_kv.group(2))))

            for mat_kv in reversed(tables[-4:]):
                if mat_kv and _is_item_table_header(mat_kv[0]):
                    continue
                for tr_kv in mat_kv:
                    for ci_k, cell_k in enumerate(tr_kv):
                        lbl_k = _strip_md(cell_k).strip().rstrip(":").strip()
                        if not lbl_k or not re.search(r"[A-Za-z]{2,}", lbl_k) or re.fullmatch(r"[\d.,\-%]+", lbl_k):
                            continue
                        for cj_k in range(ci_k + 1, min(len(tr_kv), ci_k + 3)):
                            cell_v = _strip_md(tr_kv[cj_k]).strip()
                            if not cell_v:
                                continue
                            if re.search(r"-?\d+(?:\.\d{1,2})?", cell_v):
                                m_dv = re.search(r"(-?[0-9][0-9,]*\.\d{2})", cell_v)
                                if m_dv:
                                    kv_pairs.append((lbl_k, clean_num(m_dv.group(1))))
                            break

            for k_raw, dv in kv_pairs:
                k_norm = normalize_region_label(k_raw)
                k_sig = canonical_label_signature(k_raw)
                k_pct = label_has_percent_semantics(k_raw)
                for lbl_rec in learned_region_labels:
                    l_ag = canonical_agent_name(str(lbl_rec.get("agentName") or ""))
                    l_role = str(lbl_rec.get("fieldRole") or "").strip().lower()
                    l_norm = str(lbl_rec.get("labelNorm") or "") or normalize_region_label(str(lbl_rec.get("labelText") or ""))
                    l_sig = str(lbl_rec.get("canonicalSig") or "") or canonical_label_signature(str(lbl_rec.get("labelText") or ""))
                    l_mode = str(lbl_rec.get("discountMode") or "").strip()
                    matched = (bool(l_norm) and k_norm == l_norm) or (
                        bool(l_sig) and k_sig == l_sig and (k_pct == bool(lbl_rec.get("hasPercent")))
                    )
                    if not matched:
                        continue
                    if l_ag == "round_off":
                        if round_off == 0.0 and abs(dv) <= 2.50:
                            round_off = round2(dv)
                    elif l_ag == "discount_charges":
                        if k_pct and l_role not in ("disc_pct",):
                            continue
                        if l_role in ("round_off", "roundoff"):
                            if round_off == 0.0 and abs(dv) <= 2.50:
                                round_off = round2(dv)
                        elif l_role in ("credit_note", "creditnote"):
                            if credit_note == 0.0 and abs(dv) > 0.0:
                                credit_note = round2(abs(dv))
                        elif abs(dv) > 0.0:
                            if l_mode.lower() == "posttax":
                                if summary_credit_note == 0.0 and credit_note == 0.0:
                                    summary_credit_note = round2(abs(dv))
                            elif (
                                footer_hints.get("preTaxDiscount", 0.0) == 0.0
                                and existing_row_disc_sum < abs(dv) - 0.50
                            ):
                                footer_hints["preTaxDiscount"] = round2(abs(dv))
                                if summary_discount_kv == 0.0:
                                    summary_discount_kv = round2(abs(dv))
                    elif l_ag == "tax_summary_slab" and dv > 0.0:
                        if l_role == "taxable_total" and summary_taxable == 0.0:
                            summary_taxable = round2(dv)
                        elif l_role == "cgst_total" and summary_cgst == 0.0:
                            summary_cgst = round2(dv)
                        elif l_role == "sgst_total" and summary_sgst == 0.0:
                            summary_sgst = round2(dv)
                        elif l_role == "igst_total" and summary_igst == 0.0:
                            summary_igst = round2(dv)
                    elif l_ag == "totals_words" and dv > 0.0 and summary_net_payable == 0.0:
                        summary_net_payable = round2(dv)
        except Exception:
            pass

    _sum_tx_cmp = round2(sum(r["taxable"] for r in rows)) if rows else 0.0
    _sum_tax_cmp = round2(sum(r["cgst"] + r["sgst"] + r["igst"] + r["cess"] for r in rows)) if rows else 0.0
    if _sum_tax_cmp == 0.0 and (summary_cgst + summary_sgst + summary_igst) > 0:
        _sum_tax_cmp = round2(summary_cgst + summary_sgst + summary_igst)

    if dedicated_cn_total > 0.0 and dedicated_cn_total not in summary_cn_candidates:
        summary_cn_candidates.insert(0, dedicated_cn_total)

    valid_cn_cands: List[float] = []
    for _cnc in summary_cn_candidates:
        if _cnc <= 0.0:
            continue
        if (
            (inv_total > 0.0 and _cnc >= inv_total * 0.90)
            or (summary_net_payable > 0.0 and abs(_cnc - summary_net_payable) <= 1.0)
            or (_sum_tx_cmp > 0.0 and _cnc >= _sum_tx_cmp * 0.90)
        ):
            continue
        if _cnc not in valid_cn_cands:
            valid_cn_cands.append(_cnc)

    if len(valid_cn_cands) >= 2:
        non_tax_typo_cns = [
            c for c in valid_cn_cands
            if not (_sum_tax_cmp > 1.0 and (abs(c - _sum_tax_cmp * 0.5) <= 0.15 or abs(c - _sum_tax_cmp) <= 0.15))
        ]
        pool_cns = non_tax_typo_cns if non_tax_typo_cns else valid_cn_cands
        tgt_net_cn = summary_net_payable if summary_net_payable > 0.0 else inv_total
        if tgt_net_cn > 0.0 and _sum_tx_cmp > 0.0:
            pool_cns.sort(
                key=lambda c: (
                    round2(abs((_sum_tx_cmp + _sum_tax_cmp - c + round_off) - tgt_net_cn)),
                    0 if (dedicated_cn_total > 0.0 and abs(c - dedicated_cn_total) <= 0.10) else 1,
                )
            )
            summary_credit_note = pool_cns[0]
        elif dedicated_cn_total > 0.0 and any(abs(c - dedicated_cn_total) <= 0.10 for c in pool_cns):
            summary_credit_note = dedicated_cn_total
        else:
            summary_credit_note = pool_cns[0]
    elif len(valid_cn_cands) == 1:
        summary_credit_note = valid_cn_cands[0]
    elif dedicated_cn_total > 0.0:
        summary_credit_note = dedicated_cn_total
    else:
        summary_credit_note = 0.0

    if credit_note == 0.0 and summary_credit_note > 0:
        credit_note = round2(summary_credit_note)
    _exp_net_cmp = round2(_sum_tx_cmp + _sum_tax_cmp - credit_note) if _sum_tx_cmp > 0 else 0.0
    if summary_net_payable > 0 and (
        inv_total == 0.0
        or summary_credit_note > 0
        or abs(inv_total - summary_net_payable) <= 1.0
        or inv_total < summary_net_payable * 0.5
        or (_exp_net_cmp > 0 and abs(summary_net_payable - _exp_net_cmp) <= 2.0 and abs(inv_total - _exp_net_cmp) > 2.0)
    ):
        inv_total = round2(summary_net_payable)

    raw_only_rows = [r for r in rows if r.get("_raw_amt_only", 0.0) > 0]
    if raw_only_rows and len(raw_only_rows) == len(rows):
        sum_raw_only = round2(sum(r["_raw_amt_only"] for r in rows))
        footer_tax_sum = round2(
            footer_hints.get("cgstTotal", 0.0)
            + footer_hints.get("sgstTotal", 0.0)
            + footer_hints.get("igstTotal", 0.0)
        )
        # Single-row qty * rate OCR slip repair when tax-inclusive AMOUNT rows total slightly off printed inv_total
        if inv_total > 0.0 and (summary_cgst + summary_sgst + summary_igst) > 0.0 and summary_taxable > 0.0 and summary_taxable < inv_total * 0.96:
            gap_raw = round2(inv_total - sum_raw_only)
            sum_all_t = round2(summary_cgst + summary_sgst + summary_igst + summary_cess)
            if 0.50 <= abs(gap_raw) <= max(50.0, inv_total * 0.05) and abs((summary_taxable + sum_all_t + round_off) - inv_total) <= 1.50:
                cands_qr = []
                for rw in rows:
                    if rw["quantity"] > 0 and rw["rate"] > 0:
                        exp_qr = round2(rw["quantity"] * rw["rate"] - rw.get("discount", 0.0))
                        if abs(exp_qr - round2(rw["_raw_amt_only"] + gap_raw)) <= 0.15:
                            cands_qr.append((rw, exp_qr))
                if len(cands_qr) == 1:
                    others_ok = all(
                        (o is cands_qr[0][0]) or (o["quantity"] <= 0 or o["rate"] <= 0)
                        or abs(round2(o["quantity"] * o["rate"] - o.get("discount", 0.0)) - o["_raw_amt_only"]) <= max(0.50, o["_raw_amt_only"] * 0.02)
                        for o in rows
                    )
                    if others_ok:
                        rw0, exp0 = cands_qr[0]
                        rw0["_raw_amt_only"] = exp0
                        rw0["lineTotal"] = exp0
                        rt0 = rw0["gstRate"]
                        if rt0 > 0:
                            tx0 = round2(exp0 / (1.0 + rt0 / 100.0))
                            tx_a0 = round2(exp0 - tx0)
                            rw0["taxable"] = tx0
                            if summary_igst > 0 and summary_cgst == 0 and summary_sgst == 0:
                                rw0["igst"] = tx_a0
                                rw0["cgst"] = 0.0
                                rw0["sgst"] = 0.0
                            else:
                                rw0["cgst"] = round2(tx_a0 / 2.0)
                                rw0["sgst"] = round2(tx_a0 - rw0["cgst"])
                        sum_raw_only = round2(sum(r["_raw_amt_only"] for r in rows))

        has_tax_payble_hint = bool(re.search(r"\b(?:cgst|sgst|igst)\s*pay(?:a)?ble\b", plain, re.IGNORECASE))
        has_footer_tax_label = bool(re.search(r"\b(?:sgst|cgst|igst)\s*[:\-]?\s*[0-9,]+\.\d{2}\b", plain, re.IGNORECASE))
        pre_tax_d = round2(float(footer_hints.get("preTaxDiscount") or 0.0))
        is_tax_excl = (
            (summary_taxable > 0 and abs(sum_raw_only - summary_taxable) <= 1.0)
            or (pre_tax_d > 0.0 and abs(round2((sum_raw_only - pre_tax_d) + summary_cgst + summary_sgst + summary_igst + footer_tax_sum + round_off) - inv_total) <= 0.65)
            or (footer_hints.get("subtotal", 0.0) > 0 and abs(sum_raw_only - footer_hints["subtotal"]) <= 1.0 and (summary_cgst + summary_sgst + summary_igst + footer_tax_sum > 0 or has_footer_tax_label or inv_total > sum_raw_only + 1.0))
            or (inv_total > sum_raw_only + 1.0 and (
                "output cgst" in plain.lower()
                or "output sgst" in plain.lower()
                or has_tax_payble_hint
                or has_footer_tax_label
                or (summary_cgst + summary_sgst + summary_igst + footer_tax_sum) > 0
            ))
            or (amount_in_words is not None and amount_in_words > sum_raw_only + 1.0 and (footer_tax_sum > 0 or has_footer_tax_label))
        )
        if is_tax_excl:
            for r in rows:
                tx = round2(r["_raw_amt_only"])
                rt = r["gstRate"]
                half = round2(tx * rt / 200.0)
                r["taxable"] = tx
                r["cgst"] = half
                r["sgst"] = half
                r["lineTotal"] = round2(tx + 2.0 * half)
                r["ocrBaseAmount"] = tx
    for r in rows:
        r.pop("_raw_amt_only", None)
        if r["quantity"] > 0 and r["rate"] > 0 and r["taxable"] > 0 and abs((r["quantity"] * r["rate"] - r["discount"]) - r["taxable"]) > max(1.5, r["taxable"] * 0.01):
            if r["lineTotal"] > r["taxable"] and abs((r["quantity"] * r["rate"] - r["discount"]) - r["lineTotal"]) <= max(1.5, r["lineTotal"] * 0.01):
                r["rate"] = round2((r["taxable"] + r["discount"]) / r["quantity"])
            elif r["discount"] > 0 and abs((r["quantity"] * r["rate"]) - r["taxable"]) <= max(1.5, r["taxable"] * 0.01):
                r["rate"] = round2((r["taxable"] + r["discount"]) / r["quantity"])
            else:
                r["quantity"] = _repair_single_digit_qty_slip(r["quantity"], r["rate"], r["discount"], r["taxable"])

    # Single-row digit-slip repair via Net Amount - Tax & slab taxable summary cross-check
    rows_match_summary_tx = (
        bool(rows)
        and summary_taxable > 0.0
        and abs(round2(sum(r["taxable"] for r in rows)) - summary_taxable) <= 1.0
    )
    for r in rows:
        if r["lineTotal"] > 0 and abs((r["taxable"] + r["cgst"] + r["sgst"] + r["igst"] + r["cess"]) - r["lineTotal"]) > 0.25:
            row_tax = round2(r["cgst"] + r["sgst"] + r["igst"] + r["cess"])
            tax_only = round2(r["cgst"] + r["sgst"] + r["igst"])
            cur_rate_ok = (
                r["taxable"] > 0
                and r["gstRate"] > 0
                and abs(r["taxable"] * (r["gstRate"] / 100.0) - tax_only) <= max(0.35, r["taxable"] * 0.005)
            )
            # If row taxable sum ALREADY matches Tax Summary and row's GST% math already holds (e.g. TSUN15852), normalize lineTotal rather than altering exact Taxable!
            if (rows_match_summary_tx or cur_rate_ok) and r["taxable"] > 0 and tax_only > 0 and cur_rate_ok:
                r["lineTotal"] = round2(r["taxable"] + row_tax)
                continue
            cand_tx = round2(r["lineTotal"] - row_tax)
            rate_ok = r["gstRate"] == 0.0 or abs(cand_tx * (r["gstRate"] / 100.0) - tax_only) <= max(0.35, cand_tx * 0.005)
            qty_rate_ok = True
            if r["quantity"] > 0 and r["rate"] > 0:
                qr_tx = round2(r["quantity"] * r["rate"] - r["discount"])
                qty_rate_ok = abs(qr_tx - cand_tx) < abs(qr_tx - r["taxable"])
            if cand_tx > 0 and rate_ok and qty_rate_ok and not rows_match_summary_tx:
                snapped = cand_tx
                if r["gstRate"] in summary_slabs:
                    other_tx = sum(
                        o["taxable"] for o in rows if o is not r and abs(o["gstRate"] - r["gstRate"]) <= 0.05
                    )
                    slab_res = round2(summary_slabs[r["gstRate"]] - other_tx)
                    if abs(slab_res - cand_tx) <= 0.10:
                        snapped = slab_res
                r["taxable"] = round2(snapped)

    # 1) Tax-inclusive multi-slab subset allocation (e.g. METRO 0% + 5% sharing same HSN)
    inclusive_slab_partitioned = False
    summary_total_tax = round2(summary_cgst + summary_sgst + summary_igst + summary_cess)
    row_lt_sum = round2(sum(r["lineTotal"] for r in rows))
    row_tax_cur = round2(sum(r["cgst"] + r["sgst"] + r["igst"] for r in rows))
    if (
        rows
        and summary_slabs_detail
        and summary_taxable > 0
        and summary_total_tax > 0
        and row_tax_cur == 0.0
        and abs((summary_taxable + summary_total_tax) - row_lt_sum) <= max(1.50, 0.002 * len(rows))
    ):
        rate_incl_targets: Dict[float, float] = {}
        rate_tx_targets: Dict[float, float] = {}
        rate_cess_targets: Dict[float, float] = {}
        for sd in summary_slabs_detail:
            rt = float(sd["rate"])
            incl = round2(sd["taxable"] + sd["cgst"] + sd["sgst"] + sd["igst"] + sd["cess"])
            rate_incl_targets[rt] = round2(rate_incl_targets.get(rt, 0.0) + incl)
            rate_tx_targets[rt] = round2(rate_tx_targets.get(rt, 0.0) + sd["taxable"])
            rate_cess_targets[rt] = round2(rate_cess_targets.get(rt, 0.0) + float(sd.get("cess") or 0.0))
        part = _partition_rows_to_inclusive_slabs([float(r["lineTotal"]) for r in rows], rate_incl_targets, tol=1.00)
        if part is not None:
            inclusive_slab_partitioned = True
            is_igst_doc = summary_igst > 0 and summary_cgst == 0 and summary_sgst == 0
            by_rate_idx: Dict[float, List[int]] = {}
            for ridx, rrate in part.items():
                rw = rows[ridx]
                lt_v = float(rw["lineTotal"])
                rw["gstRate"] = round2(rrate)
                if str(rw.get("gstRateSource") or "") in ("", "default_zero") and rrate > 0:
                    rw["gstRateSource"] = "tax_summary_slab"
                _slab_tx_t = rate_tx_targets.get(rrate, 0.0)
                _slab_cs_t = rate_cess_targets.get(rrate, 0.0)
                _slab_cs_pct = round2((_slab_cs_t / _slab_tx_t) * 100.0) if (_slab_cs_t > 0.05 and _slab_tx_t > 0.0) else 0.0
                if rrate == 0.0 and _slab_cs_pct == 0.0:
                    rw["taxable"] = round2(lt_v)
                    rw["cgst"] = 0.0
                    rw["sgst"] = 0.0
                    rw["igst"] = 0.0
                    rw["cess"] = 0.0
                elif is_igst_doc:
                    tx_v = round2(lt_v / (1.0 + (rrate + _slab_cs_pct) / 100.0))
                    cs_v = round2(tx_v * _slab_cs_pct / 100.0) if _slab_cs_pct > 0.0 else 0.0
                    ig_v = round2(lt_v - tx_v - cs_v) if rrate > 0.0 else 0.0
                    rw["taxable"] = tx_v
                    rw["igst"] = ig_v
                    rw["cgst"] = 0.0
                    rw["sgst"] = 0.0
                    rw["cess"] = cs_v
                else:
                    tx_v = round2(lt_v / (1.0 + (rrate + _slab_cs_pct) / 100.0))
                    cs_v = round2(tx_v * _slab_cs_pct / 100.0) if _slab_cs_pct > 0.0 else 0.0
                    half = _equal_local_tax_half(tx_v, rrate, round2(lt_v - tx_v - cs_v)) if rrate > 0.0 else 0.0
                    rw["taxable"] = tx_v
                    rw["cgst"] = half
                    rw["sgst"] = half
                    rw["igst"] = 0.0
                    rw["cess"] = cs_v
                by_rate_idx.setdefault(rrate, []).append(ridx)
            # Reconcile exact 1-2 paisa rounding against summary slab taxable target
            for rrate, idxs in by_rate_idx.items():
                if not idxs:
                    continue
                tgt_tx = rate_tx_targets.get(rrate, 0.0)
                cur_tx = round2(sum(rows[i]["taxable"] for i in idxs))
                delta = round2(tgt_tx - cur_tx)
                if 0.0 < abs(delta) <= 0.15:
                    rows[idxs[-1]]["taxable"] = round2(rows[idxs[-1]]["taxable"] + delta)

    # 2) Tax-exclusive mixed-rate footer-implied slab allocation (e.g. Sri Rajalakshmi CGST @ 2.5% = 550.00 -> 22,000 @ 5%)
    if (
        rows
        and round2(sum(r["cgst"] + r["sgst"] + r["igst"] for r in rows)) == 0.0
        and not summary_slabs_detail
        and footer_ledger_rates
    ):
        rate_amts: Dict[float, float] = {}
        is_igst_ledger = any(k == "IGST" for k, _, _ in footer_ledger_rates)
        for kind, lrate, lamt in footer_ledger_rates:
            if kind == "CGST" and lrate > 0:
                full_rate = round2(lrate * 2.0)
                rate_amts[full_rate] = lamt
            elif kind == "IGST" and lrate > 0:
                rate_amts[round2(lrate)] = lamt
        used_indices: set[int] = set()
        for full_rate, cmp_amt in rate_amts.items():
            div = (full_rate / 100.0) if is_igst_ledger else (full_rate / 200.0)
            if div <= 0:
                continue
            implied_tx = round2(cmp_amt / div)
            avail = [i for i in range(len(rows)) if i not in used_indices]
            matched = _subset_match_indices([float(r["taxable"]) for r in rows], implied_tx, tol=max(1.50, 0.50 / div), available=avail)
            if not matched and len(rate_amts) == 1 and avail:
                total_avail_tx = round2(sum(float(rows[i]["taxable"]) for i in avail))
                if total_avail_tx > 0 and abs(round2(total_avail_tx * div) - cmp_amt) <= max(0.50, total_avail_tx * 0.0025):
                    matched = list(avail)
            if matched:
                for i in matched:
                    used_indices.add(i)
                    rw = rows[i]
                    rw["gstRate"] = full_rate
                    if str(rw.get("gstRateSource") or "") in ("", "default_zero"):
                        rw["gstRateSource"] = "footer_ledger_inferred"
                    tx_v = float(rw["taxable"])
                    if is_igst_ledger:
                        ig_v = round2(tx_v * full_rate / 100.0)
                        rw["igst"] = ig_v
                        rw["lineTotal"] = round2(tx_v + ig_v)
                    else:
                        half = round2(tx_v * full_rate / 200.0)
                        rw["cgst"] = half
                        rw["sgst"] = half
                        rw["lineTotal"] = round2(tx_v + 2.0 * half)
                if is_igst_ledger:
                    diff_ig = round2(cmp_amt - sum(rows[i]["igst"] for i in matched))
                    if 0.0 < abs(diff_ig) <= 0.50:
                        rows[matched[-1]]["igst"] = round2(rows[matched[-1]]["igst"] + diff_ig)
                        rows[matched[-1]]["lineTotal"] = round2(rows[matched[-1]]["taxable"] + rows[matched[-1]]["igst"])
                else:
                    diff_h = round2(cmp_amt - sum(rows[i]["cgst"] for i in matched))
                    if 0.0 < abs(diff_h) <= 0.50:
                        rows[matched[-1]]["cgst"] = round2(rows[matched[-1]]["cgst"] + diff_h)
                        rows[matched[-1]]["sgst"] = rows[matched[-1]]["cgst"]
                        rows[matched[-1]]["lineTotal"] = round2(rows[matched[-1]]["taxable"] + 2.0 * rows[matched[-1]]["cgst"])

    # 3) Snap MARG/Tax-Summary per-slab 1-2 paisa rounding differences when rows already carry tax
    if rows and summary_slabs_detail and round2(sum(r["cgst"] + r["sgst"] + r["igst"] for r in rows)) > 0.0:
        for sd in summary_slabs_detail:
            if sd.get("from_comb_split"):
                continue
            rt = float(sd["rate"])
            slab_rows = [r for r in rows if abs(r["gstRate"] - rt) <= 0.05]
            if not slab_rows:
                continue
            diff_tx = round2(sd["taxable"] - sum(r["taxable"] for r in slab_rows))
            if 0.0 < abs(diff_tx) <= 0.15:
                slab_rows[-1]["taxable"] = round2(slab_rows[-1]["taxable"] + diff_tx)

    pre_tax_disc = round2(float(footer_hints.get("preTaxDiscount") or 0.0))
    post_tax_disc = round2(float(footer_hints.get("postTaxDiscount") or 0.0))
    _eff_cg_pre = round2(summary_cgst or footer_hints.get("cgstTotal", 0.0))
    _eff_sg_pre = round2(summary_sgst or footer_hints.get("sgstTotal", 0.0))
    _eff_ig_pre = round2(summary_igst or footer_hints.get("igstTotal", 0.0))
    _raw_tx_s = round2(sum(r["taxable"] for r in rows)) if rows else 0.0
    _sum_tax_s = round2(_eff_cg_pre + _eff_sg_pre + _eff_ig_pre + summary_cess)
    if (
        pre_tax_disc > 0.0
        and post_tax_disc == 0.0
        and _raw_tx_s > 0.0
        and _sum_tax_s > 0.0
        and summary_taxable > 0.0
        and abs(summary_taxable - _raw_tx_s) <= max(1.0, _raw_tx_s * 0.005)
        and inv_total > 0.0
        and abs(round2(_raw_tx_s + _sum_tax_s - pre_tax_disc + round_off) - inv_total) <= 1.50
    ):
        post_tax_disc = pre_tax_disc
        pre_tax_disc = 0.0
    # Infer missing Less: DISCOUNT ALLOWED (e.g. Nilgiri CF/26-27/1681 where OCR dropped merged footer row digits)
    _has_blank_desc_row = any(not str(r.get("description") or "").strip() for r in rows)
    _inferred_pre_disc = round2(_raw_tx_s - summary_taxable) if _raw_tx_s > summary_taxable else 0.0
    if (
        pre_tax_disc == 0.0
        and rows
        and not _has_blank_desc_row
        and summary_taxable > 0.0
        and _raw_tx_s > summary_taxable + 1.0
        and _inferred_pre_disc <= _raw_tx_s * 0.30
        and inv_total > 0.0
        and _sum_tax_s > 0.0
        and re.search(r"(?:less\s*:\s*disc|discount\s+allowed)", plain, re.IGNORECASE)
        and abs(round2(summary_taxable + _sum_tax_s + round_off) - inv_total) <= 1.50
    ):
        pre_tax_disc = _inferred_pre_disc

    # First try exact 1:1 HSN summary taxable mapping if each active HSN appears once in summary_slabs_detail (e.g. Nilgiri 2-item bill)
    if pre_tax_disc > 0.0 and rows and summary_slabs_detail and len(rows) == len(summary_slabs_detail):
        by_hsn_sd = {str(sd.get("hsn") or ""): sd for sd in summary_slabs_detail if str(sd.get("hsn") or "")}
        if len(by_hsn_sd) == len(rows) and all(str(rw.get("hsnSac") or "") in by_hsn_sd for rw in rows):
            _is_ig_pre = _eff_ig_pre > 0 and _eff_cg_pre == 0 and _eff_sg_pre == 0
            for _rw in rows:
                sd = by_hsn_sd[str(_rw.get("hsnSac") or "")]
                old_tx = float(_rw["taxable"] or 0.0)
                new_tx = round2(sd["taxable"])
                if old_tx > new_tx:
                    _rw["discount"] = round2(_rw.get("discount", 0.0) + (old_tx - new_tx))
                _rw["taxable"] = new_tx
                if float(sd.get("rate") or 0.0) > 0:
                    _rw["gstRate"] = round2(float(sd["rate"]))
                    if str(_rw.get("gstRateSource") or "") in ("", "default_zero"):
                        _rw["gstRateSource"] = "tax_summary_hsn"
                _rw["cgst"] = round2(float(sd.get("cgst") or 0.0))
                _rw["sgst"] = round2(float(sd.get("sgst") or 0.0))
                _rw["igst"] = round2(float(sd.get("igst") or 0.0))
                _rw["lineTotal"] = round2(new_tx + _rw["cgst"] + _rw["sgst"] + _rw["igst"])
            row_lt_sum = round2(sum(r["lineTotal"] for r in rows))
            pre_tax_disc_applied = True
        else:
            pre_tax_disc_applied = False
    else:
        pre_tax_disc_applied = False

    if not pre_tax_disc_applied and pre_tax_disc > 0.0 and rows:
        _existing_row_disc_sum = round2(sum(float(r.get("discount") or 0.0) for r in rows))
        _is_ig_pre = _eff_ig_pre > 0 and _eff_cg_pre == 0 and _eff_sg_pre == 0
        _old_row_tax_sum = round2(sum(r["cgst"] + r["sgst"] + r["igst"] for r in rows))
        _already_balanced_with_row_disc = (
            _existing_row_disc_sum >= pre_tax_disc - 0.15
            and inv_total > 0.0
            and abs(round2(_raw_tx_s + _old_row_tax_sum + round_off) - inv_total) <= 0.50
        )
        _recalc_tax_total = 0.0
        _can_recalc_tax = False
        if not _already_balanced_with_row_disc and _raw_tx_s > pre_tax_disc:
            _rem_chk = pre_tax_disc
            for _ri, _rw in enumerate(rows):
                _d_p = round2(_rem_chk) if _ri == len(rows) - 1 else round2(pre_tax_disc * _rw["taxable"] / _raw_tx_s)
                _rem_chk = round2(_rem_chk - _d_p)
                _ntx = round2(max(0.0, _rw["taxable"] - _d_p))
                if _rw["gstRate"] > 0 and _ntx > 0:
                    _can_recalc_tax = True
                    if _is_ig_pre:
                        _recalc_tax_total = round2(_recalc_tax_total + round2(_ntx * _rw["gstRate"] / 100.0))
                    else:
                        _hf_chk = round2(_ntx * _rw["gstRate"] / 200.0)
                        _recalc_tax_total = round2(_recalc_tax_total + 2.0 * _hf_chk)
            _new_grand_recalc = round2((_raw_tx_s - pre_tax_disc) + _recalc_tax_total + round_off)
            _old_grand_recalc = round2(_raw_tx_s + (_sum_tax_s if _sum_tax_s > 0 else _old_row_tax_sum) + round_off)
            _matches_summary = (
                inv_total > 0.0
                and _sum_tax_s > 0.0
                and abs(round2((_raw_tx_s - pre_tax_disc) + _sum_tax_s + round_off) - inv_total) <= 1.50
            )
            _matches_recalc = (
                inv_total > 0.0
                and _can_recalc_tax
                and abs(_new_grand_recalc - inv_total) <= 1.50
                and abs(_new_grand_recalc - inv_total) + 0.50 < abs(_old_grand_recalc - inv_total)
            )
            if _matches_summary or _matches_recalc:
                _rem_d = pre_tax_disc
                for _ri, _rw in enumerate(rows):
                    if _ri == len(rows) - 1:
                        _d_part = round2(_rem_d)
                    else:
                        _d_part = round2(pre_tax_disc * _rw["taxable"] / _raw_tx_s)
                        _rem_d = round2(_rem_d - _d_part)
                    _rw["discount"] = round2(_rw.get("discount", 0.0) + _d_part)
                    _rw["taxable"] = round2(max(0.0, _rw["taxable"] - _d_part))
                    _rw["cgst"] = 0.0
                    _rw["sgst"] = 0.0
                    _rw["igst"] = 0.0
                    if _rw["gstRate"] > 0 and _rw["taxable"] > 0:
                        if _is_ig_pre:
                            _rw["igst"] = round2(_rw["taxable"] * _rw["gstRate"] / 100.0)
                        else:
                            _hf = round2(_rw["taxable"] * _rw["gstRate"] / 200.0)
                            _rw["cgst"] = _hf
                            _rw["sgst"] = _hf
                    _rw["lineTotal"] = round2(_rw["taxable"] + _rw["cgst"] + _rw["sgst"] + _rw["igst"])
                row_lt_sum = round2(sum(r["lineTotal"] for r in rows))

    # SK Agencies: reconcile integer-rounded SalVal cells against exact HSN/slab Tax Summary
    if (
        rows
        and summary_slabs_detail
        and summary_taxable > 0.0
        and inv_total > 0.0
        and abs(round2(summary_taxable + _sum_tax_s + round_off) - inv_total) <= 1.50
    ):
        _cur_tx_s = round2(sum(r["taxable"] for r in rows))
        _all_int_sal = all(abs(r["taxable"] - round(r["taxable"])) <= 1e-6 for r in rows if r["taxable"] > 0)
        if _all_int_sal and 0.25 < abs(_cur_tx_s - summary_taxable) <= max(2.0, 0.55 * len(rows)):
            for sd in summary_slabs_detail:
                rt_sd = float(sd.get("rate") or 0.0)
                sd_rows = [r for r in rows if abs(r["gstRate"] - rt_sd) <= 0.05 and r["taxable"] > 0]
                if not sd_rows:
                    continue
                d_sd_tx = round2(float(sd.get("taxable") or 0.0) - sum(r["taxable"] for r in sd_rows))
                if 0.0 < abs(d_sd_tx) <= max(1.5, 0.55 * len(sd_rows)):
                    sd_rows[-1]["taxable"] = round2(sd_rows[-1]["taxable"] + d_sd_tx)
                    sd_rows[-1]["lineTotal"] = round2(sd_rows[-1]["taxable"] + sd_rows[-1]["cgst"] + sd_rows[-1]["sgst"] + sd_rows[-1]["igst"])
                d_sd_cg = round2(float(sd.get("cgst") or 0.0) - sum(r["cgst"] for r in sd_rows))
                if 0.0 < abs(d_sd_cg) <= 0.60:
                    sd_rows[-1]["cgst"] = round2(sd_rows[-1]["cgst"] + d_sd_cg)
                    sd_rows[-1]["sgst"] = round2(float(sd.get("sgst") or 0.0) - sum(r["sgst"] for r in sd_rows[:-1]))
                    sd_rows[-1]["lineTotal"] = round2(sd_rows[-1]["taxable"] + sd_rows[-1]["cgst"] + sd_rows[-1]["sgst"] + sd_rows[-1]["igst"])
            row_lt_sum = round2(sum(r["lineTotal"] for r in rows))

    if inv_total > 0.0 and rows and (_eff_cg_pre + _eff_sg_pre + _eff_ig_pre) > 0.0:
        _gap_lt = round2(inv_total - row_lt_sum)
        _sum_all_tax = round2(_eff_cg_pre + _eff_sg_pre + _eff_ig_pre + summary_cess)
        if 0.50 <= abs(_gap_lt) <= max(50.0, inv_total * 0.05) and abs((summary_taxable + _sum_all_tax + round_off) - inv_total) <= 1.50:
            _off_cands = []
            for _rw in rows:
                if _rw["quantity"] > 0 and _rw["rate"] > 0 and _rw["lineTotal"] > 0:
                    _exp_qr = round2(_rw["quantity"] * _rw["rate"] - _rw.get("discount", 0.0))
                    if abs(_exp_qr - round2(_rw["lineTotal"] + _gap_lt)) <= 0.15:
                        _off_cands.append((_rw, _exp_qr))
            if len(_off_cands) == 1:
                _others_ok = all(
                    (_o is _off_cands[0][0]) or (_o["quantity"] <= 0 or _o["rate"] <= 0)
                    or abs(round2(_o["quantity"] * _o["rate"] - _o.get("discount", 0.0)) - _o["lineTotal"]) <= max(0.50, _o["lineTotal"] * 0.02)
                    for _o in rows
                )
                if _others_ok:
                    _rw0, _exp0 = _off_cands[0]
                    _rw0["lineTotal"] = _exp0
                    if _rw0["cgst"] + _rw0["sgst"] + _rw0["igst"] == 0.0:
                        _rw0["taxable"] = _exp0
                    row_lt_sum = round2(sum(r["lineTotal"] for r in rows))

    taxable_total = round2(sum(r["taxable"] for r in rows)) if rows else round2(summary_taxable)
    discount_total = round2(sum(r.get("discount", 0.0) for r in rows)) if rows else 0.0
    # v2.10.28: Accounting Pre-Tax Discount Reconciliation — when line-wise Qty*Rate - Taxable reconciles
    # to the printed total pre-tax discount (or repairs missing/corrupted line discounts), populate each row's discount.
    if rows:
        _printed_pre_disc = round2(summary_pre_tax_disc_total or float(footer_hints.get("preTaxDiscount") or 0.0))
        if _printed_pre_disc == 0.0 and summary_discount_kv > 0.0 and credit_note == 0.0 and post_tax_disc == 0.0:
            _printed_pre_disc = round2(summary_discount_kv)
        _implied_discs: List[float] = []
        _implied_eligible = 0
        for _rd in rows:
            _rq = float(_rd.get("quantity") or 0.0)
            _rr = float(_rd.get("rate") or 0.0)
            _rt = float(_rd.get("taxable") or 0.0)
            _rc = float(_rd.get("discount") or 0.0)
            if _rq > 0.0 and _rr > 0.0 and _rt > 0.0 and (_rq * _rr) > _rt + 0.01:
                _imp = round2(_rq * _rr - _rt)
                if 0.0 < _imp < (_rq * _rr) * 0.90:
                    _implied_discs.append(_imp)
                    _implied_eligible += 1
                    continue
            _implied_discs.append(round2(_rc if (0.0 <= _rc < max(_rt, _rq * _rr) * 0.95) else 0.0))
        _implied_sum = round2(sum(_implied_discs))
        _disc_tol = max(0.75, 0.08 * len(rows))
        _matches_printed_pre = (
            _printed_pre_disc > 0.0
            and _implied_eligible > 0
            and abs(_implied_sum - _printed_pre_disc) <= _disc_tol
            and abs(discount_total - _printed_pre_disc) > abs(_implied_sum - _printed_pre_disc) + 0.10
        )
        _repairs_corrupted_disc = (
            _implied_eligible > 0
            and _implied_sum > 0.0
            and discount_total > taxable_total * 0.95
            and _implied_sum < taxable_total * 0.90
        )
        if _matches_printed_pre or _repairs_corrupted_disc:
            for _ri_d, _rd in enumerate(rows):
                _cur_d = float(_rd.get("discount") or 0.0)
                if _cur_d == 0.0 or abs(_implied_discs[_ri_d] - _cur_d) > 0.10 or _repairs_corrupted_disc:
                    _rd["discount"] = _implied_discs[_ri_d]
            discount_total = round2(sum(r.get("discount", 0.0) for r in rows))
        elif _printed_pre_disc > 0.0 and abs(_printed_pre_disc - discount_total) > 0.15:
            _disc_gap = round2(_printed_pre_disc - discount_total)
            _single_hits = [
                _ri_d
                for _ri_d, _rd in enumerate(rows)
                if _implied_discs[_ri_d] > 0.0
                and abs(round2(_implied_discs[_ri_d] - float(_rd.get("discount") or 0.0)) - _disc_gap) <= 0.15
            ]
            if len(_single_hits) == 1:
                _hi = _single_hits[0]
                rows[_hi]["discount"] = round2(float(rows[_hi].get("discount") or 0.0) + _disc_gap)
                discount_total = round2(sum(r.get("discount", 0.0) for r in rows))
    cgst_total = round2(summary_cgst or footer_hints.get("cgstTotal", 0.0) or plain_footer_cg or (sum(r["cgst"] for r in rows) if rows else 0.0))
    sgst_total = round2(summary_sgst or footer_hints.get("sgstTotal", 0.0) or plain_footer_sg or (sum(r["sgst"] for r in rows) if rows else 0.0))
    igst_total = round2(summary_igst or footer_hints.get("igstTotal", 0.0) or plain_footer_ig or (sum(r["igst"] for r in rows) if rows else 0.0))
    cess_total = round2(summary_cess or (sum(r["cess"] for r in rows) if rows else 0.0))

    upi_cgst = round2(float((qr_upi_meta or {}).get("cgst") or 0.0))
    upi_sgst = round2(float((qr_upi_meta or {}).get("sgst") or 0.0))
    upi_igst = round2(float((qr_upi_meta or {}).get("igst") or 0.0))
    upi_tax = round2(upi_cgst + upi_sgst + upi_igst)
    _sum_summary_tax = round2(summary_cgst + summary_sgst + summary_igst)
    if upi_tax > 0.50 and upi_tax > (cgst_total + sgst_total + igst_total) + 2.0:
        if upi_igst > 0.0 and upi_cgst == 0.0 and upi_sgst == 0.0:
            igst_total = upi_igst
            cgst_total = 0.0
            sgst_total = 0.0
        else:
            cgst_total = upi_cgst if upi_cgst > 0.0 else round2(upi_tax / 2.0)
            sgst_total = upi_sgst if upi_sgst > 0.0 else round2(upi_tax - cgst_total)
            igst_total = upi_igst
    _sum_tx_excl_now = round2(taxable_total + cgst_total + sgst_total + igst_total + cess_total - credit_note - post_tax_disc + round_off)
    _excl_balanced_now = inv_total > 0.0 and abs(_sum_tx_excl_now - inv_total) <= 2.0
    tax_summary_truncated = bool(
        (upi_tax > 0.50 and upi_tax > _sum_summary_tax + 2.0)
        or (not _excl_balanced_now and summary_taxable > 0.0 and row_lt_sum > 0.0 and summary_taxable < row_lt_sum * 0.65)
    )
    if is_interstate and (
        igst_total > 0.0
        or (
            "igst" in plain.lower()
            and not re.search(r"\b(?:cgst|sgst)\s*[:\-@]?\s*(?:₹|rs\.?|inr)?\s*[0-9,]+\.\d{2}", plain, re.IGNORECASE)
        )
    ):
        for r_ig in rows:
            if (r_ig.get("cgst", 0.0) > 0.0 or r_ig.get("sgst", 0.0) > 0.0) and r_ig.get("igst", 0.0) == 0.0:
                r_ig["igst"] = round2(r_ig.get("cgst", 0.0) + r_ig.get("sgst", 0.0))
                r_ig["cgst"] = 0.0
                r_ig["sgst"] = 0.0
        if igst_total == 0.0 and (cgst_total + sgst_total) > 0.0:
            igst_total = round2(cgst_total + sgst_total)
        cgst_total = 0.0
        sgst_total = 0.0

    _sum_tx_excl_chk = round2(taxable_total + cgst_total + sgst_total + igst_total + cess_total - credit_note - post_tax_disc + round_off)
    _raw_base_sum = round2(sum(float(r.get("ocrBaseAmount") or r["taxable"] or 0.0) for r in rows)) if rows else 0.0
    _raw_excl_chk = round2((_raw_base_sum - pre_tax_disc) + cgst_total + sgst_total + igst_total + cess_total - credit_note - post_tax_disc + round_off)
    _exclusive_raw_proven = (
        inv_total > 0
        and (cgst_total + sgst_total + igst_total) > 0
        and _raw_base_sum > 0
        and abs(_raw_excl_chk - inv_total) <= 2.0
    )
    table_is_inclusive = bool(footer_hints.get("_explicit_table_is_incl") or footer_hints.get("_table_is_incl")) or (
        bool(footer_hints.get("_learned_table_is_incl")) and not _exclusive_raw_proven
    ) or (
        inv_total > 0
        and (cgst_total + sgst_total + igst_total) > 0
        and abs(row_lt_sum - inv_total) <= max(2.0, inv_total * 0.015)
        and abs((row_lt_sum + cgst_total + sgst_total + igst_total + round_off) - inv_total) > 2.0
        and abs(_sum_tx_excl_chk - inv_total) > 2.0
        and not _exclusive_raw_proven
    )

    # Single-row invoice where header tax is known (e.g. Hariisarvothama Output CGST + Output SGST) and single item row has 0 tax
    if (
        len(rows) == 1
        and rows[0]["taxable"] > 0.0
        and rows[0]["gstRate"] == 0.0
        and not rows[0].get("_explicit_zero_rate")
        and (rows[0]["cgst"] + rows[0]["sgst"] + rows[0]["igst"]) == 0.0
        and (cgst_total + sgst_total + igst_total) > 0.0
    ):
        hdr_t_s = round2(cgst_total + sgst_total + igst_total)
        est_s = (hdr_t_s / rows[0]["taxable"]) * 100.0
        for std_s in (3, 5, 12, 18, 28):
            if abs(est_s - std_s) <= 0.6:
                rows[0]["gstRate"] = float(std_s)
                rows[0]["gstRateSource"] = "header_tax_inferred"
                rows[0]["cgst"] = round2(cgst_total)
                rows[0]["sgst"] = round2(sgst_total)
                rows[0]["igst"] = round2(igst_total)
                rows[0]["lineTotal"] = round2(rows[0]["taxable"] + hdr_t_s)
                break

    # Guard against promoting 0%-exempt rows via HSN summary when printed header tax is far lower (e.g. SBAF/1409/26-27 mixed exempt + 5% rice)
    _hdr_tax_guard = round2(cgst_total + sgst_total + igst_total)
    if rows and not inclusive_slab_partitioned and not tax_summary_truncated and _hdr_tax_guard > 0.0:
        _exist_tax_guard = round2(sum(r["cgst"] + r["sgst"] + r["igst"] for r in rows))
        _cand_zero: List[Tuple[int, float, float]] = []
        for _ri_g, _rw_g in enumerate(rows):
            if _rw_g["gstRate"] == 0.0 and not _rw_g.get("_explicit_zero_rate") and _rw_g["taxable"] > 0.0:
                _rt_g = 0.0
                if _rw_g.get("hsnSac") in hsn_rate_map:
                    _rt_g = float(hsn_rate_map[_rw_g["hsnSac"]])
                elif len(summary_slabs) == 1:
                    _rt_g = float(next(iter(summary_slabs.keys())))
                if _rt_g > 0.0:
                    _ptax = round2(_rw_g["taxable"] * _rt_g / 100.0)
                    _cand_zero.append((_ri_g, _rt_g, _ptax))
        if _cand_zero:
            _proj_all_tax = round2(_exist_tax_guard + sum(p[2] for p in _cand_zero))
            _exist_already_matches_hdr = _exist_tax_guard > 0.0 and abs(_exist_tax_guard - _hdr_tax_guard) <= max(0.50, _hdr_tax_guard * 0.01)
            if _proj_all_tax > _hdr_tax_guard + max(2.0, _hdr_tax_guard * 0.15) or (
                _exist_already_matches_hdr and _proj_all_tax > _hdr_tax_guard + 0.50
            ):
                _rem_t_g = round2(_hdr_tax_guard - _exist_tax_guard)
                _keep_set: set[int] = set()
                if _rem_t_g > 0.10:
                    _match_idx = _subset_match_indices(
                        [p[2] for p in _cand_zero],
                        _rem_t_g,
                        tol=max(0.50, 0.02 * _rem_t_g),
                    )
                    if _match_idx:
                        _keep_set = {_cand_zero[k][0] for k in _match_idx}
                    elif summary_taxable > 0.0:
                        _tx_match = _subset_match_indices(
                            [float(rows[p[0]]["taxable"]) for p in _cand_zero],
                            summary_taxable,
                            tol=max(1.0, 0.01 * summary_taxable),
                        )
                        if _tx_match:
                            _keep_set = {_cand_zero[k][0] for k in _tx_match}
                for _ri_g, _, _ in _cand_zero:
                    if _ri_g not in _keep_set:
                        rows[_ri_g]["_explicit_zero_rate"] = True
                        rows[_ri_g]["lockGstRate"] = True
                        rows[_ri_g]["gstRateSource"] = "exempt_header_tax_guard"

    for row_item in rows:
        if not inclusive_slab_partitioned and not row_item.get("_explicit_zero_rate"):
            if row_item["gstRate"] == 0.0 and row_item.get("hsnSac") in hsn_rate_map:
                row_item["gstRate"] = hsn_rate_map[row_item["hsnSac"]]
                row_item["gstRateSource"] = "tax_summary_hsn"
            elif row_item["gstRate"] == 0.0 and len(summary_slabs) == 1 and not tax_summary_truncated:
                row_item["gstRate"] = next(iter(summary_slabs.keys()))
                row_item["gstRateSource"] = "slab_fallback"
        if row_item["taxable"] > 0 and row_item["gstRate"] > 0 and (row_item["cgst"] + row_item["sgst"] + row_item["igst"]) == 0.0:
            if table_is_inclusive:
                lt_v = float(row_item["lineTotal"] or row_item["taxable"])
                _incl_cess_r = 0.0
                if cess_total > 0.05 and summary_taxable > 0.0:
                    _est_cr = (cess_total / summary_taxable) * 100.0
                    if 0.5 <= _est_cr <= 60.0:
                        _incl_cess_r = round2(_est_cr)
                tx_v = round2(lt_v / (1.0 + (row_item["gstRate"] + _incl_cess_r) / 100.0))
                row_item["taxable"] = tx_v
                row_item["lineTotal"] = round2(lt_v)
                _cs_v = round2(tx_v * _incl_cess_r / 100.0) if _incl_cess_r > 0.0 else 0.0
                if _cs_v > 0.0:
                    row_item["cess"] = _cs_v
                _gst_rem = round2(lt_v - tx_v - _cs_v)
                if igst_total > 0 and cgst_total == 0 and sgst_total == 0:
                    row_item["igst"] = _gst_rem
                else:
                    half = _equal_local_tax_half(tx_v, row_item["gstRate"], _gst_rem)
                    row_item["cgst"] = half
                    row_item["sgst"] = half
            elif igst_total > 0 and cgst_total == 0 and sgst_total == 0:
                tax_amt = round2(row_item["taxable"] * row_item["gstRate"] / 100.0)
                row_item["igst"] = tax_amt
                row_item["lineTotal"] = round2(row_item["taxable"] + tax_amt)
            else:
                half = round2(row_item["taxable"] * row_item["gstRate"] / 200.0)
                row_item["cgst"] = half
                row_item["sgst"] = half
                row_item["lineTotal"] = round2(row_item["taxable"] + 2.0 * half)

    # Reconcile partial/overprinted Tax Summary on tax-inclusive invoices (e.g. METRO stamped footer "Scan for 14749.04")
    if table_is_inclusive and rows and not inclusive_slab_partitioned:
        uncovered = [r for r in rows if r["gstRate"] == 0.0 and (r["cgst"] + r["sgst"] + r["igst"]) == 0.0 and r["lineTotal"] > 0]
        if uncovered and summary_taxable > 0 and summary_taxable < row_lt_sum - 10.0:
            cov_tx = round2(sum(r["taxable"] for r in rows if r not in uncovered))
            m_ftx = re.findall(r"(?:Scan\s+for|Total(?:\s+Taxable)?)\s*[:\|]?\s*([0-9,]+\.\d{2})", rev_plain_clean, re.IGNORECASE)
            printed_ftx = 0.0
            for raw_ftx in m_ftx:
                cand_ftx = clean_num(raw_ftx)
                if summary_taxable < cand_ftx < row_lt_sum:
                    printed_ftx = cand_ftx
                    break
            if printed_ftx > cov_tx + 1.0:
                target_uncov_tx = round2(printed_ftx - cov_tx)
                for cand_r in (5.0, 12.0, 18.0, 3.0, 28.0):
                    calc_uncov_tx = round2(sum(round2(r["lineTotal"] / (1.0 + cand_r / 100.0)) for r in uncovered))
                    if abs(calc_uncov_tx - target_uncov_tx) <= max(0.50, 0.05 * len(uncovered)):
                        is_ig_doc = igst_total > 0 and cgst_total == 0 and sgst_total == 0
                        for r in uncovered:
                            lt_u = float(r["lineTotal"])
                            tx_u = round2(lt_u / (1.0 + cand_r / 100.0))
                            r["gstRate"] = cand_r
                            r["taxable"] = tx_u
                            if is_ig_doc:
                                r["igst"] = round2(lt_u - tx_u)
                            else:
                                h_u = _equal_local_tax_half(tx_u, cand_r, round2(lt_u - tx_u))
                                r["cgst"] = h_u
                                r["sgst"] = h_u
                        break
        taxable_total = round2(sum(r["taxable"] for r in rows))
        row_cg_now = round2(sum(r["cgst"] for r in rows))
        row_sg_now = round2(sum(r["sgst"] for r in rows))
        row_ig_now = round2(sum(r["igst"] for r in rows))
        if (row_cg_now + row_sg_now + row_ig_now) > (cgst_total + sgst_total + igst_total):
            cgst_total, sgst_total, igst_total = row_cg_now, row_sg_now, row_ig_now
    elif table_is_inclusive and rows:
        taxable_total = round2(sum(r["taxable"] for r in rows))

    # Below-table taxed Freight / Packing / Shipping / Courier charges: if header/summary taxable exceeds item row sum
    # by the exact printed freight amount, append a clean GST charge row so rows, taxable, tax slabs & grand total reconcile!
    if freight_charge_hint and rows:
        _frt_lbl, _frt_amt, _frt_rate = freight_charge_hint
        _cur_r_tx = round2(sum(r["taxable"] for r in rows))
        _cur_r_tax = round2(sum(r["cgst"] + r["sgst"] + r["igst"] for r in rows))
        _hdr_tx_ref = round2(summary_taxable or footer_hints.get("taxableTotal", 0.0) or plain_footer_tx or taxable_total)
        _hdr_tax_ref = round2(cgst_total + sgst_total + igst_total)
        _tx_gap = round2(_hdr_tx_ref - _cur_r_tx)
        _tax_gap = round2(_hdr_tax_ref - _cur_r_tax)
        _eff_ptd_chk = post_tax_disc if post_tax_disc > 0.0 else summary_cash_disc_kv
        _already_has_frt = any(
            re.search(r"\b(?:freight|packing|shipping|delivery|handling|forwarding|courier|transport)\b", str(r.get("description") or ""), re.IGNORECASE)
            and abs(float(r.get("taxable") or 0.0) - _frt_amt) <= 1.0
            for r in rows
        )
        if not _already_has_frt and _frt_amt > 0.0 and (
            abs(_tx_gap - _frt_amt) <= 1.0
            or (inv_total > 0.0 and _tax_gap >= -0.10 and abs(round2(_cur_r_tx + _frt_amt + _hdr_tax_ref + cess_total + other_charges - credit_note - _eff_ptd_chk + round_off) - inv_total) <= 2.0)
        ):
            if _frt_rate <= 0.0 and _tax_gap > 0.05:
                _est_fr = (_tax_gap / _frt_amt) * 100.0
                for _sr in (0.0, 5.0, 12.0, 18.0, 28.0):
                    if abs(_est_fr - _sr) <= 0.6:
                        _frt_rate = _sr
                        break
            _is_ig_frt = bool(igst_total > 0.0 and cgst_total == 0.0 and sgst_total == 0.0) or bool(is_interstate)
            if _is_ig_frt:
                _fr_ig = round2(_frt_amt * _frt_rate / 100.0)
                _fr_cg = _fr_sg = 0.0
            else:
                _fr_cg = round2(_frt_amt * (_frt_rate / 2.0) / 100.0)
                _fr_sg = _fr_cg
                _fr_ig = 0.0
            rows.append({
                "slNo": str(len(rows) + 1),
                "description": _frt_lbl,
                "hsnSac": "996511",
                "quantity": 1.0,
                "unit": "NOS",
                "rate": _frt_amt,
                "discount": 0.0,
                "taxable": _frt_amt,
                "gstRate": _frt_rate,
                "cgst": _fr_cg,
                "sgst": _fr_sg,
                "igst": _fr_ig,
                "cess": 0.0,
                "lineTotal": round2(_frt_amt + _fr_cg + _fr_sg + _fr_ig),
                "ocrBaseAmount": _frt_amt,
                "ocrRawGstRate": _frt_rate,
                "gstRateSource": "freight_charge_line",
                "rowKind": "Charge",
                "lockGstRate": True,
                "_explicit_zero_rate": (_frt_rate == 0.0),
            })
            taxable_total = round2(sum(r["taxable"] for r in rows))
            row_lt_sum = round2(sum(r["lineTotal"] for r in rows))

    # Distribute Cess to rows when table has no Cess column but row lineTotal already includes Cess (e.g. 0% GST + 5% Cess)
    if cess_total > 0.05 and rows and round2(sum(r.get("cess", 0.0) for r in rows)) <= 0.01:
        for _ri_c, _rc in enumerate(rows):
            _tx_c = float(_rc.get("taxable") or 0.0)
            _lt_c = float(_rc.get("lineTotal") or 0.0)
            _base_c = round2(_tx_c + float(_rc.get("cgst") or 0.0) + float(_rc.get("sgst") or 0.0) + float(_rc.get("igst") or 0.0))
            _g_c = round2(_lt_c - _base_c)
            if _tx_c > 0.0 and _lt_c > 0.0 and 0.05 < _g_c <= cess_total + 0.50 and (_g_c / _tx_c) <= 0.65:
                rows[_ri_c]["cess"] = _g_c

    if post_tax_disc == 0.0 and summary_cash_disc_kv > 0.0 and taxable_total > 0.0:
        _tgt_cd = inv_total if inv_total > 0 else summary_net_payable
        if _tgt_cd > 0.0:
            _row_cg_cd = round2(sum(r["cgst"] for r in rows)) or cgst_total
            _row_sg_cd = round2(sum(r["sgst"] for r in rows)) or sgst_total
            _row_ig_cd = round2(sum(r["igst"] for r in rows)) or igst_total
            _row_cs_cd = round2(sum(r["cess"] for r in rows)) or cess_total
            _base_cd = round2(taxable_total + _row_cg_cd + _row_sg_cd + _row_ig_cd + _row_cs_cd + other_charges - credit_note + round_off)
            if abs((_base_cd - summary_cash_disc_kv) - _tgt_cd) <= 1.50 and abs((_base_cd - summary_cash_disc_kv) - _tgt_cd) + 1.0 < abs(_base_cd - _tgt_cd):
                post_tax_disc = round2(summary_cash_disc_kv)

    if credit_note == 0.0 and summary_discount_kv > 0 and taxable_total > 0:
        _tgt_tot = inv_total if inv_total > 0 else summary_net_payable
        if _tgt_tot > 0:
            _row_cg_f = round2(sum(r["cgst"] for r in rows)) or cgst_total
            _row_sg_f = round2(sum(r["sgst"] for r in rows)) or sgst_total
            _row_ig_f = round2(sum(r["igst"] for r in rows)) or igst_total
            _row_cs_f = round2(sum(r["cess"] for r in rows)) or cess_total
            _base_sum = round2(taxable_total + _row_cg_f + _row_sg_f + _row_ig_f + _row_cs_f + other_charges + round_off)
            if abs((_base_sum - summary_discount_kv) - _tgt_tot) <= 1.50 and abs((_base_sum - summary_discount_kv) - _tgt_tot) + 1.0 < abs(_base_sum - _tgt_tot):
                credit_note = round2(summary_discount_kv)

    # Guard against double-counting other_charges (TCS) if grand total already balances without it
    if other_charges > 0.0 and inv_total > 0.0 and taxable_total > 0.0:
        _g_no_oc = round2(taxable_total + cgst_total + sgst_total + igst_total + cess_total - credit_note - post_tax_disc + round_off)
        _g_with_oc = round2(_g_no_oc + other_charges)
        if abs(_g_no_oc - inv_total) <= 1.0 and abs(_g_with_oc - inv_total) > abs(_g_no_oc - inv_total) + 0.50:
            other_charges = 0.0

    printed_total_found = inv_total > 0.0 or summary_net_payable > 0.0 or (qr_einvoice is not None and clean_num((qr_einvoice or {}).get("TotInvVal")) > 0.0)
    expected_grand = round2(taxable_total + cgst_total + sgst_total + igst_total + cess_total + other_charges - credit_note - post_tax_disc) if taxable_total > 0 else 0.0
    if expected_grand > 10.0 and (inv_total == 0.0 or inv_total < expected_grand * 0.25):
        if summary_net_payable > 0 and abs(summary_net_payable - expected_grand) <= 2.0:
            inv_total = round2(summary_net_payable)
        elif footer_hints.get("table_total_last", 0.0) > 0 and abs(footer_hints["table_total_last"] - expected_grand) <= 2.0:
            inv_total = round2(footer_hints["table_total_last"])
        elif amount_in_words and amount_in_words > 10.0 and abs(amount_in_words - expected_grand) <= 1.00:
            inv_total = round2(amount_in_words)
            if round_off == 0.0:
                round_off = round2(inv_total - expected_grand)

    if inv_total == 0.0 and taxable_total > 0:
        inv_total = round2(taxable_total + cgst_total + sgst_total + igst_total + cess_total + other_charges - credit_note - post_tax_disc + round_off)
    elif inv_total > 0 and taxable_total > 0:
        computed_no_ro = round2(taxable_total + cgst_total + sgst_total + igst_total + cess_total + other_charges - credit_note - post_tax_disc)
        if (
            amount_in_words
            and amount_in_words > 0.0
            and abs(round_off) > 0.005
            and abs(inv_total - computed_no_ro) <= 0.02
            and abs((computed_no_ro + round_off) - amount_in_words) <= 0.02
        ):
            inv_total = round2(amount_in_words)
        rs_int_tot = round2(float(footer_hints.get("_table_total_rs_int") or 0.0))
        if round_off == 0.0 and rs_int_tot > 0.0 and abs(rs_int_tot - computed_no_ro) <= 0.005 and 0.0 < abs(inv_total - rs_int_tot) <= 0.09:
            inv_total = rs_int_tot
        residual = round2(inv_total - computed_no_ro)
        if round_off == 0.0:
            if 0.0 < abs(residual) <= 1.00:
                round_off = residual
        elif abs(round_off) > 1.00 and abs((computed_no_ro + round_off) - inv_total) > 1.00 and abs(residual) <= 1.00:
            # Recover OCR-misread Round Off (e.g. "0.12" read as "8.12" on TSUN15852) when exact residual fits +/-1.00
            round_off = residual
        elif abs((computed_no_ro + round_off) - inv_total) > 0.25 and abs((computed_no_ro - round_off) - inv_total) <= 0.25:
            round_off = -round_off

    einv_details = extract_einvoice_details(raw_text, qr_einvoice)
    detected_doc_type = detect_document_type(first_page_lines if len(page_texts) > 1 else plain_lines, qr_einvoice)
    if (cgst_total + sgst_total + igst_total) > 0.01 and detected_doc_type.strip().lower() in (
        "",
        "bill of supply",
        "invoice",
        "tax invoice / bill of supply",
    ):
        detected_doc_type = "Tax Invoice"
    if (
        (cgst_total + sgst_total + igst_total) == 0.0
        and rows
        and all(rw.get("gstRate", 0.0) == 0.0 and (rw.get("cgst", 0.0) + rw.get("sgst", 0.0) + rw.get("igst", 0.0)) == 0.0 for rw in rows)
        and not re.search(r"\b(?:cgst|sgst|igst|utgst)\b", plain, re.IGNORECASE)
        and (
            "commercial credit note" in plain.lower()
            or "damage goods return" in plain.lower()
            or "bill of supply" in detected_doc_type.lower()
        )
    ):
        for rw in rows:
            rw["_explicit_zero_rate"] = True
            rw["lockGstRate"] = True
            rw["gstRateSource"] = "exempt_no_gst_document"
    _resolved_pos = extract_place_of_supply(header_scope_lines)
    if not _resolved_pos:
        _b_st_code = buyer_gstin[:2] if len(buyer_gstin) >= 2 and buyer_gstin[:2].isdigit() else ""
        _cbic_states = {
            "01": "Jammu and Kashmir", "02": "Himachal Pradesh", "03": "Punjab", "04": "Chandigarh",
            "05": "Uttarakhand", "06": "Haryana", "07": "Delhi", "08": "Rajasthan", "09": "Uttar Pradesh",
            "10": "Bihar", "11": "Sikkim", "12": "Arunachal Pradesh", "13": "Nagaland", "14": "Manipur",
            "15": "Mizoram", "16": "Tripura", "17": "Meghalaya", "18": "Assam", "19": "West Bengal",
            "20": "Jharkhand", "21": "Odisha", "22": "Chhattisgarh", "23": "Madhya Pradesh", "24": "Gujarat",
            "26": "Dadra and Nagar Haveli and Daman and Diu", "27": "Maharashtra", "28": "Andhra Pradesh",
            "29": "Karnataka", "30": "Goa", "31": "Lakshadweep", "32": "Kerala", "33": "Tamil Nadu",
            "34": "Puducherry", "35": "Andaman and Nicobar Islands", "36": "Telangana", "37": "Andhra Pradesh",
            "38": "Ladakh", "97": "Other Territory",
        }
        _b_st_name = _cbic_states.get(_b_st_code, "")
        if _b_st_name:
            _resolved_pos = f"{_b_st_name} ({_b_st_code})"
    raw_dict = {
        "seller": {"name": seller_name, "gstin": seller_gstin, "address": seller_address, "pan": seller_pan, "pincode": seller_pincode},
        "buyer": {"name": buyer_name, "gstin": buyer_gstin, "address": buyer_address, "pan": buyer_pan, "pincode": buyer_pincode},
        "invoiceNumber": inv_no,
        "invoiceDate": inv_date,
        "documentType": detected_doc_type,
        "placeOfSupply": _resolved_pos,
        "irn": einv_details["irn"],
        "ackNo": einv_details["ackNo"],
        "ackDate": einv_details["ackDate"],
        "reverseCharge": bool(re.search(r"Reverse\s+Charge\s*[:\-]?\s*Yes\b", plain, re.IGNORECASE)),
        "taxBasis": "Inclusive" if table_is_inclusive else "Exclusive",
        "invoiceDiscount": round2(post_tax_disc if (post_tax_disc > 0.0 and pre_tax_disc == 0.0) else pre_tax_disc),
        "postTaxDiscountTotal": round2(post_tax_disc),
        "discountMode": "PostTax" if (post_tax_disc > 0.0 and pre_tax_disc == 0.0) else "PreTax",
        "taxableTotal": taxable_total,
        "discountTotal": discount_total,
        "cgstTotal": cgst_total,
        "sgstTotal": sgst_total,
        "igstTotal": igst_total,
        "cessTotal": cess_total,
        "creditNoteTotal": credit_note,
        "otherCharges": round2(other_charges),
        "roundOff": round_off,
        "invoiceTotal": inv_total,
        "rows": rows,
        "rawTablesHtml": extract_html_tables(raw_text),
        "_meta": {
            "raw_text": raw_text,
            "amount_in_words": amount_in_words,
            "printed_total_found": printed_total_found,
            "printed_round_off_found": printed_round_off_found,
            "summary_slabs_detail": summary_slabs_detail,
            "summary_pre_tax_disc": round2(summary_pre_tax_disc_total),
            "table_is_incl": bool(table_is_inclusive),
            "_explicit_table_is_incl": bool(footer_hints.get("_explicit_table_is_incl")),
            "_discoveredColumnAliases": dict(footer_hints.get("_discoveredColumnAliases") or {}),
            "qr_upi_meta": dict(qr_upi_meta) if isinstance(qr_upi_meta, dict) else None,
        },
    }
    return normalize_canonical_dict(
        raw_dict,
        raw_text,
        qr_einvoice,
        qr_upi_meta=qr_upi_meta,
        known_client_gstin=known_client_gstin or "",
        direction_hint=direction_hint,
        known_client_name=known_client_name,
        memory_db=memory_db,
    )


def normalize_canonical_dict(
    obj: Dict[str, Any],
    raw_text: str = "",
    qr_einvoice: Optional[Dict[str, Any]] = None,
    qr_upi_meta: Optional[Dict[str, Any]] = None,
    known_client_gstin: str = "",
    direction_hint: str = "Auto",
    known_client_name: str = "",
    memory_db: str = "",
) -> Dict[str, Any]:
    seller_obj = obj.get("seller") if isinstance(obj.get("seller"), dict) else {}
    buyer_obj = obj.get("buyer") if isinstance(obj.get("buyer"), dict) else {}
    s_gstin_raw = seller_obj.get("gstin") or obj.get("sellerGstin") or ""
    b_gstin_raw = buyer_obj.get("gstin") or obj.get("buyerGstin") or ""
    pan_hints = re.findall(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b", (raw_text or "").upper())
    s_gstin, _, _ = repair_gstin(s_gstin_raw, pan_hints=pan_hints)
    b_gstin, _, _ = repair_gstin(b_gstin_raw, pan_hints=pan_hints)

    inv_no = str(obj.get("invoiceNumber") or obj.get("invoiceNo") or "").strip()
    inv_date = normalize_date(str(obj.get("invoiceDate") or ""))

    norm_rows: List[Dict[str, Any]] = []
    for r in (obj.get("rows") or []):
        if not isinstance(r, dict):
            continue
        desc = str(r.get("description") or r.get("productName") or "").strip()
        raw_hsn_s = str(r.get("hsnSac") or r.get("hsn") or "").strip()
        if re.fullmatch(r"\d{4,6}\.0{1,2}", raw_hsn_s):
            raw_hsn_s = raw_hsn_s.split(".", 1)[0]
        hsn = re.sub(r"[^0-9]", "", raw_hsn_s)
        qty = clean_num(r.get("quantity") or r.get("qty"))
        unit = str(r.get("unit") or "").strip()
        if unit.lower() == "packel":
            unit = "Packet"
        rate_price = clean_num(r.get("rate") or r.get("unitPrice"))
        disc = clean_num(r.get("discount"))
        taxable = clean_num(r.get("taxable") or r.get("taxableAmount"))
        gst_rate = clean_num(r.get("gstRate") or r.get("gstPercent"))
        cgst = clean_num(r.get("cgst"))
        sgst = clean_num(r.get("sgst"))
        igst = clean_num(r.get("igst"))
        cess = clean_num(r.get("cess"))
        lt = clean_num(r.get("lineTotal") or r.get("netAmount"))

        # Drop barcode / EAN-number pseudo-rows (e.g. 13-digit EAN "8901030843754" parsed as Taxable ₹8.9e11)
        if taxable >= 1e8 or lt >= 1e8 or rate_price >= 1e8:
            continue
        # Drop Scheme-Discount / heading / amount-in-words pseudo-rows emitted by VLM on multi-page scans
        if desc and re.match(r"^(?:rupees|rs\.?|inr)\s+[a-z\s\-]+(?:only|paise)\b", desc, re.IGNORECASE):
            continue
        if taxable == 0.0 and lt == 0.0 and rate_price == 0.0 and qty == 0.0:
            if (cgst + sgst + igst) > 0.0 or re.match(r"^hsn(?:/sac)?\s*[:\-]?\s*[\d.\s]{4,14}$", desc, re.IGNORECASE):
                continue

        if taxable == 0.0 and lt > 0 and (cgst + sgst + igst) > 0:
            taxable = round2(lt - (cgst + sgst + igst + cess))
        elif taxable == 0.0 and lt > 0 and gst_rate > 0:
            taxable = round2(lt / (1.0 + gst_rate / 100.0))
        elif taxable > 0 and lt > 0 and (cgst + sgst + igst) > 0:
            row_tax_chk = round2(cgst + sgst + igst + cess)
            if (taxable + row_tax_chk) > lt + 0.50:
                cand_net_tx = round2(lt - row_tax_chk)
                net_tax_only = round2(cgst + sgst + igst)
                full_rate_match = (gst_rate == 0.0 or abs(cand_net_tx * (gst_rate / 100.0) - net_tax_only) <= max(0.30, cand_net_tx * 0.005))
                half_rate_match = (
                    gst_rate > 0.0
                    and igst == 0.0
                    and cgst > 0.0
                    and sgst > 0.0
                    and abs(cgst - sgst) <= 0.15
                    and abs(cand_net_tx * (gst_rate * 2.0 / 100.0) - net_tax_only) <= max(0.30, cand_net_tx * 0.005)
                )
                if 0.0 < cand_net_tx < taxable and (full_rate_match or half_rate_match):
                    if disc == 0.0 and abs(taxable - lt) > 0.15:
                        disc = round2(taxable - cand_net_tx)
                    taxable = cand_net_tx
                    if half_rate_match and not full_rate_match:
                        gst_rate = round2(gst_rate * 2.0)
        qty = _repair_single_digit_qty_slip(qty, rate_price, disc, taxable)
        if taxable > 0 and gst_rate > 0 and (cgst + sgst + igst) == 0.0:
            half = round2(taxable * gst_rate / 200.0)
            cgst = half
            sgst = half
        if igst == 0.0 and (cgst > 0.0 or sgst > 0.0) and abs(cgst - sgst) > 0.005:
            old_sum = round2(cgst + sgst)
            chosen: Optional[float] = None
            if taxable > 0.0 and gst_rate > 0.0:
                exp_half = round2(taxable * gst_rate / 200.0)
                if abs(cgst - exp_half) <= 0.05 and abs(sgst - exp_half) <= 0.05:
                    chosen = exp_half
                elif abs(cgst - exp_half) <= 0.05 or abs(sgst - exp_half) <= 0.05:
                    chosen = cgst if abs(cgst - exp_half) <= abs(sgst - exp_half) else sgst
                elif abs(cgst - sgst) <= 0.25:
                    chosen = exp_half
            elif abs(cgst - sgst) <= 0.15:
                chosen = round2((cgst + sgst) / 2.0)
            if chosen is not None:
                cgst = round2(chosen)
                sgst = round2(chosen)
                if lt > 0.0 and abs((taxable + old_sum + cess) - lt) <= 0.25:
                    lt = round2(taxable + cgst + sgst + igst + cess)
        if lt == 0.0 and taxable > 0:
            lt = round2(taxable + cgst + sgst + igst + cess)
        if (
            igst == 0.0
            and taxable > 0
            and gst_rate in (3, 5, 12, 18, 28)
            and cgst > 0
            and sgst > 0
            and abs(cgst - sgst) <= 0.15
            and abs(cgst - round2(taxable * gst_rate / 100.0)) <= max(0.35, taxable * 0.005)
            and (gst_rate * 2) not in (0, 3, 5, 12, 18, 28)
        ):
            half = round2(taxable * gst_rate / 200.0)
            old_cg, old_sg = cgst, sgst
            cgst = half
            sgst = half
            if lt > 0.0 and (abs((taxable + old_cg + old_sg + cess) - lt) <= 0.50 or abs((taxable + old_cg + cess) - lt) <= 0.50):
                lt = round2(taxable + 2.0 * half + cess)
        if taxable > 0 and (cgst + sgst + igst) > 0:
            row_tax_v = round2(cgst + sgst + igst)
            est = (row_tax_v / taxable) * 100.0
            _cur_rate_matches = gst_rate > 0.0 and abs(est - gst_rate) <= (0.08 if gst_rate < 2.0 else 0.45)
            if not _cur_rate_matches and (gst_rate == 0.0 or abs(est - gst_rate * 2.0) <= (0.08 if gst_rate < 1.0 else 0.6)):
                for std in (0.1, 0.25, 1.0, 1.5, 3.0, 5.0, 6.0, 7.5, 12.0, 18.0, 28.0, 40.0):
                    tol_s = 0.08 if std < 2.0 else 0.6
                    if abs(est - std) <= tol_s:
                        gst_rate = float(std)
                        break
            elif gst_rate > 0 and not _cur_rate_matches and (lt <= 0.0 or abs((taxable + row_tax_v + cess) - lt) <= 0.25):
                # Recover single-cell GST% OCR typos (e.g. '9%' misread as '0.5%'/'2.5%') when tax & lineTotal agree on an exact standard slab
                exp_cur_tax = round2(taxable * gst_rate / 100.0)
                if abs(exp_cur_tax - row_tax_v) > max(1.0, taxable * 0.01):
                    for std in (0.1, 0.25, 1.0, 1.5, 3.0, 5.0, 6.0, 7.5, 12.0, 18.0, 28.0, 40.0):
                        if abs(round2(taxable * std / 100.0) - row_tax_v) <= 0.15:
                            gst_rate = float(std)
                            break

        if desc or hsn or taxable > 0 or lt > 0:
            ocr_base = round2(clean_num(r.get("ocrBaseAmount")))
            if ocr_base <= 0:
                ocr_base = round2(taxable if taxable > 0 else lt)
            norm_rows.append({
                "description": desc,
                "hsnSac": hsn,
                "quantity": round2(qty),
                "unit": unit,
                "rate": round2(rate_price),
                "discount": round2(disc),
                "taxable": round2(taxable),
                "gstRate": round2(gst_rate),
                "cgst": round2(cgst),
                "sgst": round2(sgst),
                "igst": round2(igst),
                "cess": round2(cess),
                "lineTotal": round2(lt),
                "ocrBaseAmount": ocr_base,
                "ocrRawGstRate": round2(clean_num(r.get("ocrRawGstRate") if r.get("ocrRawGstRate") is not None else gst_rate)),
                "gstRateSource": str(r.get("gstRateSource") or ("ocr_column" if gst_rate > 0 else "default_zero")),
                "rowKind": str(r.get("rowKind") or ("FreeZeroValue" if taxable == 0.0 and lt == 0.0 else "Item")),
                "lockGstRate": bool(r.get("lockGstRate") or r.get("_explicit_zero_rate")),
                "_explicit_zero_rate": bool(r.get("_explicit_zero_rate")),
            })

    taxable_total = round2(clean_num(obj.get("taxableTotal")))
    discount_total = round2(clean_num(obj.get("discountTotal")))
    post_tax_disc_hdr = round2(abs(clean_num(obj.get("postTaxDiscountTotal"))))
    if post_tax_disc_hdr <= 0.0 and str(obj.get("discountMode") or "").strip().lower() == "posttax":
        post_tax_disc_hdr = round2(abs(clean_num(obj.get("invoiceDiscount"))))
    cgst_total = round2(clean_num(obj.get("cgstTotal")))
    sgst_total = round2(clean_num(obj.get("sgstTotal")))
    igst_total = round2(clean_num(obj.get("igstTotal")))
    cess_total = round2(clean_num(obj.get("cessTotal")))
    credit_note = round2(abs(clean_num(obj.get("creditNoteTotal"))))
    other_charges_hdr = round2(clean_num(obj.get("otherCharges")))
    round_off = round2(clean_num(obj.get("roundOff")))
    inv_total = round2(clean_num(obj.get("invoiceTotal")))

    if taxable_total == 0.0 and norm_rows:
        taxable_total = round2(sum(r["taxable"] for r in norm_rows))
    # Guard against invoiceTotal/grand total accidentally copied into taxableTotal when GST tax > 0
    _hdr_tax_sum = round2(cgst_total + sgst_total + igst_total + cess_total)
    # Guard against "Total Tax Value (Rs.)" (e.g. Metro summary page 2139.30) accidentally picked as invoiceTotal
    # while taxableTotal (24649.23) + tax (2139.30) == 26788.53.
    if (
        _hdr_tax_sum > 0.05
        and inv_total > 0.0
        and abs(inv_total - _hdr_tax_sum) <= 0.50
        and taxable_total > inv_total * 2.0
    ):
        inv_total = round2(taxable_total + _hdr_tax_sum - credit_note - post_tax_disc_hdr + round_off)
    if (
        _hdr_tax_sum > 0.05
        and inv_total > _hdr_tax_sum
        and credit_note == 0.0
        and post_tax_disc_hdr <= 0.05
        and abs(taxable_total - inv_total) <= 1.0
    ):
        if norm_rows:
            _row_tx_cand = round2(sum(r["taxable"] for r in norm_rows))
            if 0.0 < _row_tx_cand < inv_total - _hdr_tax_sum * 0.5:
                taxable_total = _row_tx_cand
            else:
                taxable_total = round2(inv_total - _hdr_tax_sum - round_off)
        else:
            taxable_total = round2(inv_total - _hdr_tax_sum - round_off)
    if discount_total == 0.0 and norm_rows:
        discount_total = round2(sum(r["discount"] for r in norm_rows))
    if igst_total == 0.0 and norm_rows and any((r["cgst"] > 0.0 or r["sgst"] > 0.0) for r in norm_rows):
        row_cg_sum = round2(sum(r["cgst"] for r in norm_rows))
        row_sg_sum = round2(sum(r["sgst"] for r in norm_rows))
        if cgst_total == 0.0 or sgst_total == 0.0 or abs(cgst_total - sgst_total) > 0.005:
            cgst_total = row_cg_sum
            sgst_total = row_sg_sum
    if igst_total == 0.0 and (cgst_total > 0.0 or sgst_total > 0.0) and 0.005 < abs(cgst_total - sgst_total) <= 0.15:
        avg_half = round2((cgst_total + sgst_total) / 2.0)
        cgst_total = avg_half
        sgst_total = avg_half
    # Prefer verified item-row totals when an incomplete HSN Tax Summary omitted one or more items/HSNs
    if norm_rows and inv_total > 0.0:
        r_tx = round2(sum(r["taxable"] for r in norm_rows))
        r_cg = round2(sum(r["cgst"] for r in norm_rows))
        r_sg = round2(sum(r["sgst"] for r in norm_rows))
        r_ig = round2(sum(r["igst"] for r in norm_rows))
        r_cs = round2(sum(r["cess"] for r in norm_rows))
        all_rows_math_ok = all(
            r["taxable"] == 0.0
            or (
                r["gstRate"] >= 0.0
                and abs(round2(r["taxable"] * r["gstRate"] / 100.0) - round2(r["cgst"] + r["sgst"] + r["igst"])) <= max(0.50, r["taxable"] * 0.006)
            )
            for r in norm_rows
        )
        if (
            all_rows_math_ok
            and (r_cg + r_sg + r_ig) > (cgst_total + sgst_total + igst_total) + 0.50
            and abs(round2(r_tx + r_cg + r_sg + r_ig + r_cs - credit_note - post_tax_disc_hdr) - inv_total) <= 1.00
        ):
            taxable_total = r_tx
            cgst_total = r_cg
            sgst_total = r_sg
            igst_total = r_ig
            cess_total = r_cs
    if inv_total > 0.0 and taxable_total > 0.0:
        # Guard 1 (v2.10.37): False creditNoteTotal equal to Net Payable / Invoice Total when gross ALREADY matches invoiceTotal (e.g. ABTMK-26-I020521)
        if credit_note > 0.0 and abs(credit_note - inv_total) <= 1.50:
            _gross_no_cn = round2(taxable_total + cgst_total + sgst_total + igst_total + cess_total - post_tax_disc_hdr)
            if abs(_gross_no_cn - inv_total) <= 1.50 and abs((_gross_no_cn - credit_note) - inv_total) > 2.0:
                credit_note = 0.0
                if abs(inv_total - _gross_no_cn) <= 1.00:
                    round_off = round2(inv_total - _gross_no_cn)

        # Guard 2 (v2.10.37): Bogus tiny invoiceTotal (< 25% of expected gross, e.g. grabbed Credit Note ₹160 or discount ₹171 instead of ₹14,262 / ₹17,890)
        _eff_row_tx_g = round2(sum(r["taxable"] for r in norm_rows)) if norm_rows else taxable_total
        _eff_row_tax_g = round2(sum(r["cgst"] + r["sgst"] + r["igst"] for r in norm_rows)) if norm_rows else round2(cgst_total + sgst_total + igst_total)
        _hdr_tax_g = round2(cgst_total + sgst_total + igst_total)
        _rows_clean_gst = bool(norm_rows) and all(
            r["taxable"] <= 0.0
            or abs(round2(r["taxable"] * r["gstRate"] / 100.0) - round2(r["cgst"] + r["sgst"] + r["igst"])) <= max(0.50, r["taxable"] * 0.008)
            for r in norm_rows
        )
        _best_tx_g = _eff_row_tx_g if (_rows_clean_gst and _eff_row_tx_g > 0.0) else taxable_total
        _best_tax_g = _eff_row_tax_g if (_rows_clean_gst and _eff_row_tax_g > _hdr_tax_g + 1.0) else _hdr_tax_g
        _exp_gross_g = round2(_best_tx_g + _best_tax_g + cess_total - post_tax_disc_hdr)
        _exp_net_g = round2(_exp_gross_g - credit_note)
        if _exp_gross_g > 100.0 and inv_total < _exp_gross_g * 0.25:
            _raw_search_txt = raw_text or str((obj.get("_meta") or {}).get("raw_text") or "")
            _printed_match = 0.0
            if _raw_search_txt:
                for _m_num in re.findall(r"(?<![A-Za-z0-9/])([0-9][0-9,]{1,10}(?:\.\d{1,2})?)(?![A-Za-z0-9/])", _raw_search_txt):
                    _cv = clean_num(_m_num)
                    if _cv > 100.0 and (abs(_cv - _exp_net_g) <= 1.50 or abs(_cv - _exp_gross_g) <= 1.50):
                        _printed_match = round2(_cv)
                        if abs(_cv - _exp_net_g) <= 1.50:
                            break
            if _printed_match > 0.0:
                if _rows_clean_gst and _eff_row_tax_g > _hdr_tax_g + 1.0:
                    taxable_total = _eff_row_tx_g
                    cgst_total = round2(sum(r["cgst"] for r in norm_rows))
                    sgst_total = round2(sum(r["sgst"] for r in norm_rows))
                    igst_total = round2(sum(r["igst"] for r in norm_rows))
                inv_total = _printed_match
                if abs(_printed_match - _exp_gross_g) <= 1.50 and abs(_printed_match - _exp_net_g) > 2.0:
                    credit_note = 0.0
                _recomp_g = round2(taxable_total + cgst_total + sgst_total + igst_total + cess_total - credit_note - post_tax_disc_hdr)
                if abs(inv_total - _recomp_g) <= 1.00:
                    round_off = round2(inv_total - _recomp_g)

        # Guard 3 (v2.10.37): Single-row taxable vs invoiceTotal confusion (e.g. Metro 29M31G0003141841 where Qwen put taxable 4303.63 into invoiceTotal instead of 5078.29, or genuine tax-inclusive row)
        if len(norm_rows) == 1 and abs(norm_rows[0]["taxable"] - inv_total) <= 0.50:
            _r0 = norm_rows[0]
            _r0_tx = float(_r0["taxable"])
            _r0_rt = float(_r0["gstRate"])
            _r0_tax = round2(_r0["cgst"] + _r0["sgst"] + _r0["igst"])
            _hdr_tax_3 = round2(cgst_total + sgst_total + igst_total)
            _tol_3 = max(0.50, _r0_tx * 0.008)
            _r0_tax_matches_r0 = _r0_rt > 0.0 and _r0_tax > 0.01 and abs(_r0_tx * _r0_rt / 100.0 - _r0_tax) <= _tol_3
            _hdr_tax_matches_tx = _r0_rt > 0.0 and _hdr_tax_3 > 0.01 and abs(taxable_total * _r0_rt / 100.0 - _hdr_tax_3) <= max(0.50, taxable_total * 0.008)
            _exp_tot_3 = round2(_r0_tx + _r0_tax + _r0["cess"] - credit_note - post_tax_disc_hdr)
            if _r0_tax_matches_r0 and not _hdr_tax_matches_tx and abs(_r0["lineTotal"] - _exp_tot_3) <= 0.50:
                taxable_total = _r0_tx
                cgst_total = _r0["cgst"]
                sgst_total = _r0["sgst"]
                igst_total = _r0["igst"]
                cess_total = _r0["cess"]
                inv_total = _exp_tot_3
                round_off = 0.0
            elif (
                _hdr_tax_matches_tx
                and 0.0 < taxable_total < inv_total - 0.50
                and abs(round2(taxable_total + cgst_total + sgst_total + igst_total + cess_total + round_off - credit_note - post_tax_disc_hdr) - inv_total) <= 1.05
            ):
                _r0["taxable"] = taxable_total
                _r0["lineTotal"] = inv_total

        # Guard 3B (v2.10.38): Single-row severely corrupted tiny taxableTotal (e.g. Metro 29M31G0003141841
        # where OCR put '16.0' into taxableTotal while header tax=774.66 and Amount-in-Words=5078.29
        # reconcile to exact 18% GST: 5078.29 - 774.66 = 4303.63, 4303.63 * 18% = 774.66!)
        if len(norm_rows) == 1:
            _raw_3b = raw_text or str((obj.get("_meta") or {}).get("raw_text") or "")
            _words_3b = float((obj.get("_meta") or {}).get("amount_in_words") or 0.0)
            if _words_3b <= 0.0 and _raw_3b:
                _words_3b = float(extract_amount_in_words(_raw_3b) or 0.0)
            _r0b = norm_rows[0]
            _hdr_tax_3b = round2(cgst_total + sgst_total + igst_total)
            _r0b_rt = float(_r0b["gstRate"])
            if _words_3b > 100.0 and _hdr_tax_3b > 0.01 and _r0b_rt > 0.0 and (taxable_total <= 0.0 or _hdr_tax_3b > taxable_total * 0.42):
                _cand_tx_3b = round2(_words_3b - _hdr_tax_3b - cess_total + credit_note + post_tax_disc_hdr)
                if _cand_tx_3b > 50.0 and abs(_cand_tx_3b * _r0b_rt / 100.0 - _hdr_tax_3b) <= max(0.50, _cand_tx_3b * 0.008):
                    taxable_total = _cand_tx_3b
                    inv_total = round2(_words_3b)
                    round_off = 0.0
                    _r0b["taxable"] = _cand_tx_3b
                    _r0b["cgst"] = cgst_total
                    _r0b["sgst"] = sgst_total
                    _r0b["igst"] = igst_total
                    _r0b["cess"] = cess_total
                    _r0b["lineTotal"] = inv_total

        # Guard 4 (v2.10.37): OCR 3% -> 5% (or single-row GST slab typo) auto-snap when header totals are exact & unique standard slab reconciles row tax sum to <= 0.10 (e.g. Intelligent Retail G768726013523)
        if norm_rows:
            _hdr_tax_now = round2(cgst_total + sgst_total + igst_total)
            _row_tx_now = round2(sum(r["taxable"] for r in norm_rows))
            _row_tax_now = round2(sum(r["cgst"] + r["sgst"] + r["igst"] for r in norm_rows))
            _hdr_bal_now = abs(round2(taxable_total + _hdr_tax_now + cess_total + round_off - credit_note - post_tax_disc_hdr) - inv_total) <= 1.05
            if (
                _hdr_bal_now
                and _hdr_tax_now > 0.0
                and abs(_row_tx_now - taxable_total) <= 0.50
                and abs(_row_tax_now - _hdr_tax_now) > 0.50
            ):
                _is_igst_doc_n = igst_total > 0.01 and cgst_total <= 0.01 and sgst_total <= 0.01
                _bullion_kw = ("gold", "silver", "jewel", "bullion", "diamond", "ornament", "7113", "7108", "7106")
                _snap_matches: List[Tuple[int, float, float]] = []
                for _ri, _rw in enumerate(norm_rows):
                    _rtx = float(_rw["taxable"])
                    if _rtx <= 0.0 or bool(_rw.get("lockGstRate")):
                        continue
                    _cur_rt = float(_rw["gstRate"])
                    _cur_rtax = round2(_rw["cgst"] + _rw["sgst"] + _rw["igst"])
                    _desc_l = (str(_rw.get("description") or "") + " " + str(_rw.get("hsnSac") or "")).lower()
                    if _cur_rt == 3.0 and any(bk in _desc_l for bk in _bullion_kw):
                        continue
                    for _cand_std in (0.0, 5.0, 12.0, 18.0, 28.0):
                        if abs(_cand_std - _cur_rt) <= 0.05:
                            continue
                        _new_rtax = round2(_rtx * _cand_std / 100.0) if _is_igst_doc_n else round2(2.0 * round2(_rtx * _cand_std / 200.0))
                        if abs((_row_tax_now - _cur_rtax + _new_rtax) - _hdr_tax_now) <= 0.12:
                            _snap_matches.append((_ri, _cand_std, _new_rtax))
                if len(_snap_matches) == 1:
                    _si, _srate, _stax = _snap_matches[0]
                    _srw = norm_rows[_si]
                    _srw["gstRate"] = _srate
                    if _is_igst_doc_n:
                        _srw["igst"] = _stax
                        _srw["cgst"] = 0.0
                        _srw["sgst"] = 0.0
                    else:
                        _shalf = round2(_stax / 2.0)
                        _srw["cgst"] = _shalf
                        _srw["sgst"] = _shalf
                        _srw["igst"] = 0.0
                    _srw["lineTotal"] = round2(_srw["taxable"] + _srw["cgst"] + _srw["sgst"] + _srw["igst"] + _srw["cess"])

        computed_no_ro = round2(taxable_total + cgst_total + sgst_total + igst_total + cess_total - credit_note - post_tax_disc_hdr)
        if abs((computed_no_ro + round_off) - inv_total) > 0.005:
            cand_ro = round2(inv_total - computed_no_ro)
            _obj_meta = obj.get("_meta")
            _printed_ro = bool(_obj_meta.get("printed_round_off_found")) if isinstance(_obj_meta, dict) else False
            if abs(cand_ro) <= 1.00:
                if not _printed_ro or round_off == 0.0:
                    round_off = cand_ro
                elif abs(cand_ro - round_off) <= 0.03 or abs(cand_ro + round_off) <= 0.02:
                    # Allow 1-3 paisa rounding drift or exact printed sign flip,
                    # but NEVER fabricate a fake Round Off to swallow a real tax/slab mismatch!
                    round_off = cand_ro
    if igst_total == 0.0 and norm_rows:
        igst_total = round2(sum(r["igst"] for r in norm_rows))
    if cess_total == 0.0 and norm_rows:
        cess_total = round2(sum(r["cess"] for r in norm_rows))

    # Single-row 1-digit OCR slip repair on lineTotal after CGST/SGST mirroring & header reconciliation (e.g. 832.54 -> 837.54)
    if norm_rows:
        _sum_tx_all = round2(sum(r["taxable"] for r in norm_rows))
        _sum_tax_all = round2(sum(r["cgst"] + r["sgst"] + r["igst"] + r["cess"] for r in norm_rows))
        _mismatched = [
            r for r in norm_rows
            if r["lineTotal"] > 0 and abs((r["taxable"] + r["cgst"] + r["sgst"] + r["igst"] + r["cess"]) - r["lineTotal"]) > 0.25
        ]
        if len(_mismatched) == 1:
            r0 = _mismatched[0]
            _calc_lt = round2(r0["taxable"] + r0["cgst"] + r0["sgst"] + r0["igst"] + r0["cess"])
            _row_tax0 = round2(r0["cgst"] + r0["sgst"] + r0["igst"])
            _rate_ok0 = r0["gstRate"] == 0.0 or (r0["taxable"] > 0 and abs(r0["taxable"] * (r0["gstRate"] / 100.0) - _row_tax0) <= max(0.35, r0["taxable"] * 0.005))
            _s_cur, _s_exp = f"{r0['lineTotal']:.2f}", f"{_calc_lt:.2f}"
            _ham = sum(1 for a, b in zip(_s_cur, _s_exp) if a != b) if len(_s_cur) == len(_s_exp) else 99
            _hdr_ok = (taxable_total <= 0 or abs(_sum_tx_all - taxable_total) <= 0.50) and (
                inv_total <= 0 or abs(round2(_sum_tx_all + _sum_tax_all + round_off - credit_note - post_tax_disc_hdr) - inv_total) <= 1.05
            )
            if _rate_ok0 and _ham == 1 and _hdr_ok:
                r0["lineTotal"] = _calc_lt

    # Snapshot OCR values before QR Priority Authority so we can build explicit QR-vs-OCR comparison
    ocr_pre_qr = {
        "sellerGstin": s_gstin,
        "buyerGstin": b_gstin,
        "invoiceNumber": inv_no,
        "invoiceDate": inv_date,
        "invoiceTotal": inv_total,
        "cgstTotal": cgst_total,
        "sgstTotal": sgst_total,
        "igstTotal": igst_total,
        "cessTotal": cess_total,
    }
    qr_evidence_out: Optional[Dict[str, Any]] = None
    qr_comparison: Dict[str, Any] = {}
    qr_item_cnt = 0
    qr_main_hsn = ""

    if qr_einvoice:
        qr_ev: Dict[str, Any] = {"source": "NIC_EINVOICE_QR", "verified": True}
        if qr_einvoice.get("SellerGstin"):
            qg, qok, _ = repair_gstin(qr_einvoice["SellerGstin"])
            if qok:
                qr_ev["sellerGstin"] = qg
                qr_comparison["sellerGstin"] = {"ocr": s_gstin, "qr": qg, "match": (s_gstin == qg)}
                s_gstin = qg
        if qr_einvoice.get("BuyerGstin"):
            qg, qok, _ = repair_gstin(qr_einvoice["BuyerGstin"])
            if qok:
                qr_ev["buyerGstin"] = qg
                qr_comparison["buyerGstin"] = {"ocr": b_gstin, "qr": qg, "match": (b_gstin == qg)}
                b_gstin = qg
        if qr_einvoice.get("DocNo"):
            q_doc = str(qr_einvoice["DocNo"]).strip()
            qr_ev["docNo"] = q_doc
            qr_comparison["invoiceNumber"] = {"ocr": inv_no, "qr": q_doc, "match": (inv_no.upper() == q_doc.upper())}
            inv_no = q_doc
        if qr_einvoice.get("DocDt"):
            q_dt = normalize_date(str(qr_einvoice["DocDt"]))
            qr_ev["docDt"] = q_dt
            qr_comparison["invoiceDate"] = {"ocr": inv_date, "qr": q_dt, "match": (inv_date == q_dt)}
            if q_dt:
                inv_date = q_dt
        if qr_einvoice.get("DocTyp"):
            qr_ev["docTyp"] = str(qr_einvoice["DocTyp"]).strip()
        if qr_einvoice.get("Irn"):
            qr_ev["irn"] = str(qr_einvoice["Irn"]).strip()
        if qr_einvoice.get("IrnDt"):
            qr_ev["irnDt"] = str(qr_einvoice["IrnDt"]).strip()
        if qr_einvoice.get("TotInvVal"):
            q_tot = round2(clean_num(qr_einvoice["TotInvVal"]))
            qr_ev["totInvVal"] = q_tot
            if q_tot > 0.0:
                # Respect printed post-tax Credit Note / Post-Tax Discount when Net Payable + Deductions == QR TotInvVal
                ded_sum = round2(credit_note + post_tax_disc_hdr)
                net_plus_ded = round2(inv_total + ded_sum) if inv_total > 0.0 else 0.0
                if ded_sum > 0.50 and inv_total > 0.0 and abs(net_plus_ded - q_tot) <= 1.05:
                    qr_comparison["invoiceTotal"] = {
                        "ocr": inv_total,
                        "qr": q_tot,
                        "deductions": ded_sum,
                        "match": True,
                        "note": "NetPayable + CreditNote/PostTaxDiscount == QR TotInvVal",
                    }
                else:
                    qr_comparison["invoiceTotal"] = {"ocr": inv_total, "qr": q_tot, "match": (abs(inv_total - q_tot) <= 1.05)}
                    inv_total = q_tot
        try:
            qr_item_cnt = int(clean_num(qr_einvoice.get("ItemCnt")))
        except Exception:
            qr_item_cnt = 0
        if qr_item_cnt > 0:
            qr_ev["itemCnt"] = qr_item_cnt
            qr_comparison["itemCount"] = {
                "ocr": len(norm_rows),
                "qr": qr_item_cnt,
                "match": (len(norm_rows) >= qr_item_cnt),
            }
        qr_main_hsn = re.sub(r"\D", "", str(qr_einvoice.get("MainHsnCode") or ""))[:8]
        if len(qr_main_hsn) >= 4:
            qr_ev["mainHsnCode"] = qr_main_hsn
            # Heal rows with missing/invalid HSN when invoice has single item or uniform HSN
            missing_hsn_rows = [r for r in norm_rows if len(re.sub(r"\D", "", str(r.get("hsnSac") or ""))) < 4 and r.get("taxable", 0.0) > 0.0]
            if missing_hsn_rows and (qr_item_cnt == 1 or len(norm_rows) == 1):
                for mr in missing_hsn_rows:
                    mr["hsnSac"] = qr_main_hsn
        qr_evidence_out = qr_ev

    seller_name_raw = str(seller_obj.get("name") or obj.get("sellerName") or "").strip()
    seller_name_val = _clean_party_name(seller_name_raw) or seller_name_raw
    if qr_upi_meta:
        upi_g = str(qr_upi_meta.get("sellerGstin") or "").strip().upper()
        if upi_g and is_valid_gstin(upi_g) and not qr_einvoice:
            qr_comparison.setdefault("sellerGstin", {"ocr": s_gstin, "qr": upi_g, "match": (s_gstin == upi_g), "source": "UPI_QR"})
            if not is_valid_gstin(s_gstin) and upi_g != b_gstin:
                s_gstin = upi_g
        upi_inv = str(qr_upi_meta.get("invoiceNo") or "").strip()
        if upi_inv and not (qr_einvoice and qr_einvoice.get("DocNo")):
            qr_comparison.setdefault("invoiceNumber", {"ocr": inv_no, "qr": upi_inv, "match": (inv_no.upper() == upi_inv.upper()), "source": "UPI_QR"})
            if not inv_no or (len(upi_inv) >= 5 and upi_inv.upper() != inv_no.upper() and sum(1 for a, b in zip(upi_inv.upper(), inv_no.upper()) if a != b) <= 2 and len(upi_inv) == len(inv_no)):
                inv_no = upi_inv
        upi_dt = normalize_date(str(qr_upi_meta.get("invoiceDate") or ""))
        if upi_dt and not (qr_einvoice and qr_einvoice.get("DocDt")):
            qr_comparison.setdefault("invoiceDate", {"ocr": inv_date, "qr": upi_dt, "match": (inv_date == upi_dt), "source": "UPI_QR"})
            if not inv_date:
                inv_date = upi_dt
        upi_amt = round2(clean_num(qr_upi_meta.get("amount")))
        if upi_amt > 0.0 and not (qr_einvoice and qr_einvoice.get("TotInvVal")):
            qr_comparison.setdefault("invoiceTotal", {"ocr": inv_total, "qr": upi_amt, "match": (abs(inv_total - upi_amt) <= 1.05), "source": "UPI_QR"})
            if inv_total <= 0.0:
                inv_total = upi_amt
        if not seller_name_val or not _clean_party_name(seller_name_val):
            upi_payee = str(qr_upi_meta.get("payeeName") or "").strip()
            if upi_payee:
                seller_name_val = _clean_party_name(upi_payee) or upi_payee
        if qr_evidence_out is None and (upi_g or upi_inv or upi_amt > 0.0):
            qr_evidence_out = {
                "source": "UPI_GST_QR",
                "verified": True,
                "sellerGstin": upi_g,
                "docNo": upi_inv,
                "docDt": upi_dt,
                "totInvVal": upi_amt,
                "cgst": round2(clean_num(qr_upi_meta.get("cgst"))),
                "sgst": round2(clean_num(qr_upi_meta.get("sgst"))),
                "igst": round2(clean_num(qr_upi_meta.get("igst"))),
                "cess": round2(clean_num(qr_upi_meta.get("cess"))),
            }

    buyer_name_raw = str(buyer_obj.get("name") or obj.get("buyerName") or "").strip()
    buyer_name_val = _clean_party_name(buyer_name_raw) or buyer_name_raw

    raw_meta = dict(obj.get("_meta")) if isinstance(obj.get("_meta"), dict) else {}
    if isinstance(qr_upi_meta, dict) and qr_upi_meta and not raw_meta.get("qr_upi_meta"):
        raw_meta["qr_upi_meta"] = dict(qr_upi_meta)
    if qr_comparison:
        raw_meta["qrComparison"] = qr_comparison
    if qr_item_cnt > 0:
        raw_meta["qrItemCount"] = qr_item_cnt
    if qr_main_hsn:
        raw_meta["qrMainHsnCode"] = qr_main_hsn
    eff_raw_text = raw_text or str(raw_meta.get("raw_text") or "")

    def _clean_addr(val: Any) -> str:
        s = re.sub(r"\s+", " ", str(val or "")).strip(" ,")
        return s[:240]

    s_addr = _clean_addr(seller_obj.get("address") or obj.get("sellerAddress"))
    b_addr = _clean_addr(buyer_obj.get("address") or obj.get("buyerAddress"))
    s_pin = str(seller_obj.get("pincode") or "").strip()
    if not s_pin and s_addr:
        mp_s = re.search(r"\b([1-9]\d{5})\b", s_addr)
        s_pin = mp_s.group(1) if mp_s else ""
    b_pin = str(buyer_obj.get("pincode") or "").strip()
    if not b_pin and b_addr:
        mp_b = re.search(r"\b([1-9]\d{5})\b", b_addr)
        b_pin = mp_b.group(1) if mp_b else ""
    s_pan = re.sub(r"[^A-Z0-9]", "", str(seller_obj.get("pan") or obj.get("sellerPan") or "").upper())
    if is_valid_gstin(s_gstin):
        s_pan = s_gstin[2:12]
    b_pan = re.sub(r"[^A-Z0-9]", "", str(buyer_obj.get("pan") or obj.get("buyerPan") or "").upper())
    if is_valid_gstin(b_gstin):
        b_pan = b_gstin[2:12]
    elif b_pan and b_pan == s_pan:
        b_pan = ""

    einv_norm = extract_einvoice_details(eff_raw_text, qr_einvoice)
    obj_irn = re.sub(r"[^0-9a-fA-F]", "", str(obj.get("irn") or "")).lower()
    norm_irn = str(einv_norm.get("irn") or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", obj_irn):
        irn_val = obj_irn
    elif re.fullmatch(r"[0-9a-f]{64}", norm_irn):
        irn_val = norm_irn
    elif norm_irn:
        irn_val = norm_irn
    elif 58 <= len(obj_irn) <= 65 and re.search(r"[0-9]", obj_irn) and re.search(r"[a-f]", obj_irn):
        irn_val = obj_irn
    else:
        irn_val = ""
    ack_no_val = str(obj.get("ackNo") or "").strip() or einv_norm["ackNo"]
    ack_dt_raw = str(obj.get("ackDate") or "").strip()
    ack_dt_val = normalize_date(ack_dt_raw) if ack_dt_raw else einv_norm["ackDate"]

    doc_type_val = str(obj.get("documentType") or "Tax Invoice").strip() or "Tax Invoice"
    if (cgst_total + sgst_total + igst_total) > 0.01 and doc_type_val.strip().lower() in (
        "",
        "bill of supply",
        "invoice",
        "tax invoice / bill of supply",
    ):
        doc_type_val = "Tax Invoice"

    tax_basis_val = str(obj.get("taxBasis") or ("Inclusive" if raw_meta.get("table_is_incl") else "Exclusive"))
    if (
        tax_basis_val.lower() == "inclusive"
        and not raw_meta.get("_explicit_table_is_incl")
        and not re.search(r"incl\.?\s*(?:of\s*)?tax|rate\s*\(\s*incl", eff_raw_text, re.IGNORECASE)
        and taxable_total > 0.0
        and (cgst_total + sgst_total + igst_total) > 0.50
        and inv_total > 0.0
        and taxable_total < inv_total - 0.50
        and abs(round2(taxable_total + cgst_total + sgst_total + igst_total + cess_total - credit_note - post_tax_disc_hdr + round_off) - inv_total) <= 1.50
    ):
        has_excl_row_proof = any(
            rw.get("quantity", 0.0) > 0.0
            and rw.get("rate", 0.0) > 0.0
            and rw.get("taxable", 0.0) > 0.0
            and abs((rw["quantity"] * rw["rate"] - rw.get("discount", 0.0)) - rw["taxable"]) <= max(1.0, rw["taxable"] * 0.015)
            and rw.get("lineTotal", 0.0) > rw["taxable"] + 0.10
            for rw in norm_rows
        )
        if has_excl_row_proof or not any(
            rw.get("quantity", 0.0) > 0.0
            and rw.get("rate", 0.0) > 0.0
            and rw.get("lineTotal", 0.0) > 0.0
            and abs(rw["quantity"] * rw["rate"] - rw["lineTotal"]) <= 1.0
            for rw in norm_rows
        ):
            tax_basis_val = "Exclusive"

    # Unconditional supplier-memory GSTIN/name healing when printed seller GSTIN is missing, invalid, or a lucky-checksum typo unknown to memory
    if memory_db and os.path.isfile(str(memory_db)) and (s_gstin or seller_name_val):
        try:
            import supplier_memory as _sm_heal
            _exact_prof = (
                _sm_heal.lookup_supplier_profile(str(memory_db), s_gstin, "", client_gstin=known_client_gstin)
                if is_valid_gstin(s_gstin)
                else None
            )
            if _exact_prof is None:
                _mg_h, _mn_h, _why_h = _sm_heal.resolve_gstin_from_memory(
                    str(memory_db), s_gstin, seller_name_val, client_gstin=known_client_gstin
                )
                if is_valid_gstin(_mg_h) and (not is_valid_gstin(s_gstin) or _why_h == "fuzzy_gstin_memory"):
                    s_gstin = _mg_h
                    if (not seller_name_val or seller_name_val.upper().startswith("REGISTERED NAME")) and _mn_h:
                        seller_name_val = str(_mn_h).strip()
            _qr_ev_d = qr_evidence_out if isinstance(qr_evidence_out, dict) else (obj.get("qrEvidence") if isinstance(obj.get("qrEvidence"), dict) else {})
            _has_qr_doc = bool(str(_qr_ev_d.get("docNo") or _qr_ev_d.get("DocNo") or "").strip())
            if is_valid_gstin(s_gstin) and inv_no and not _has_qr_doc:
                _rep_inv, _rep_why = _sm_heal.repair_invoice_number_from_memory(
                    str(memory_db), s_gstin, inv_no, document_type=doc_type_val
                )
                if _rep_why and _rep_inv != inv_no:
                    inv_no = _rep_inv
        except Exception:
            pass

    # Verified Accounting-Invoice Tax Summary Reconciliation (v2.10.44):
    # For confirmed "Accounting Invoice" suppliers (e.g. Nandi Marketing, Amazon Distributors, Metro) where
    # item-row OCR missed 1-2 rows or shifted a row column, if the printed GST Tax Summary table has
    # math-verified slabs summing cleanly to the printed Grand Total, reconcile to 1 clean row per GST slab
    # so the bill goes Green directly in Stage 3 without burning 100s on Qwen!
    if (
        memory_db
        and os.path.isfile(str(memory_db))
        and len(str(inv_no or "").strip()) >= 2
        and isinstance(raw_meta.get("summary_slabs_detail"), list)
        and len(raw_meta["summary_slabs_detail"]) >= 1
    ):
        try:
            import supplier_memory as _sm_rec

            _rec_g = s_gstin
            _rec_prof = None
            if not is_valid_gstin(_rec_g) and seller_name_val:
                _mg, _mn, _ = _sm_rec.resolve_gstin_from_memory(
                    str(memory_db), _rec_g, seller_name_val, client_gstin=known_client_gstin
                )
                if is_valid_gstin(_mg):
                    _rec_g = _mg
            if is_valid_gstin(_rec_g):
                _rec_prof = _sm_rec.lookup_supplier_profile(
                    str(memory_db), _rec_g, seller_name_val, client_gstin=known_client_gstin
                )
            elif seller_name_val:
                _rec_prof = _sm_rec.lookup_supplier_profile(
                    str(memory_db), "", seller_name_val, client_gstin=known_client_gstin
                )
                if _rec_prof and is_valid_gstin(str(_rec_prof.get("gstin") or "")):
                    _rec_g = str(_rec_prof["gstin"]).strip().upper()
            _pref_mode_rec = str((_rec_prof or {}).get("preferredRecognitionMode") or "").strip().lower()
            _conf_cnt_rec = int((_rec_prof or {}).get("confirmedCount") or 0)
            if _rec_prof and _conf_cnt_rec >= 1 and is_valid_gstin(_rec_g) and _pref_mode_rec == "accounting invoice":
                _cur_r_tx = round2(sum(r["taxable"] for r in norm_rows)) if norm_rows else 0.0
                _cur_r_tax = round2(sum(r["cgst"] + r["sgst"] + r["igst"] for r in norm_rows)) if norm_rows else 0.0
                _cur_h_tax = round2(cgst_total + sgst_total + igst_total)
                _cur_exp_g = round2(taxable_total + _cur_h_tax + cess_total + round_off - credit_note - post_tax_disc_hdr)
                _any_bad_r = any(
                    r["taxable"] > 0.0
                    and (r["cgst"] + r["sgst"] + r["igst"]) > max(1.0, r["taxable"] * 0.42 + 1.0)
                    for r in norm_rows
                )
                _rows_already_ok = (
                    bool(norm_rows)
                    and not _any_bad_r
                    and inv_total > 10.0
                    and abs(_cur_r_tx - taxable_total) <= 0.50
                    and abs(_cur_r_tax - _cur_h_tax) <= 0.50
                    and abs(_cur_exp_g - inv_total) <= 1.05
                )
                if not _rows_already_ok:
                    _by_rt: Dict[float, Dict[str, float]] = {}
                    _slabs_ok = True
                    for _sd in raw_meta["summary_slabs_detail"]:
                        _rt = round2(float(_sd.get("rate") or 0.0))
                        _tx = round2(float(_sd.get("taxable") or 0.0))
                        _cg = round2(float(_sd.get("cgst") or 0.0))
                        _sg = round2(float(_sd.get("sgst") or 0.0))
                        _ig = round2(float(_sd.get("igst") or 0.0))
                        _cs = round2(float(_sd.get("cess") or 0.0))
                        if _tx <= 0.0:
                            continue
                        if _ig == 0.0 and (_cg > 0.0 or _sg > 0.0) and abs(_cg - _sg) <= 0.15:
                            _hf_avg = round2((_cg + _sg) / 2.0)
                            _cg, _sg = _hf_avg, _hf_avg
                        elif _rt > 0.0 and (_cg + _sg + _ig) == 0.0:
                            _exp_t = round2(_tx * _rt / 100.0)
                            if igst_total > 0.0 and cgst_total == 0.0 and sgst_total == 0.0:
                                _ig = _exp_t
                            else:
                                _hf_e = round2(_tx * _rt / 200.0)
                                _cg, _sg = _hf_e, _hf_e
                        _bkt = _by_rt.setdefault(_rt, {"taxable": 0.0, "cgst": 0.0, "sgst": 0.0, "igst": 0.0, "cess": 0.0})
                        _bkt["taxable"] = round2(_bkt["taxable"] + _tx)
                        _bkt["cgst"] = round2(_bkt["cgst"] + _cg)
                        _bkt["sgst"] = round2(_bkt["sgst"] + _sg)
                        _bkt["igst"] = round2(_bkt["igst"] + _ig)
                        _bkt["cess"] = round2(_bkt["cess"] + _cs)
                    for _rt, _bkt in _by_rt.items():
                        _btax = round2(_bkt["cgst"] + _bkt["sgst"] + _bkt["igst"])
                        if _rt == 0.0:
                            if _btax > 0.05:
                                _slabs_ok = False
                                break
                        elif _rt in (3.0, 5.0, 12.0, 18.0, 28.0):
                            if abs(_bkt["taxable"] * _rt / 100.0 - _btax) > max(1.0, _bkt["taxable"] * 0.012):
                                _slabs_ok = False
                                break
                            if _bkt["igst"] == 0.0 and abs(_bkt["cgst"] - _bkt["sgst"]) > 0.20:
                                _slabs_ok = False
                                break
                        else:
                            _slabs_ok = False
                            break
                    if _slabs_ok and len(_by_rt) >= 1:
                        _s_tx = round2(sum(b["taxable"] for b in _by_rt.values()))
                        _s_cg = round2(sum(b["cgst"] for b in _by_rt.values()))
                        _s_sg = round2(sum(b["sgst"] for b in _by_rt.values()))
                        _s_ig = round2(sum(b["igst"] for b in _by_rt.values()))
                        _s_cs = round2(sum(b["cess"] for b in _by_rt.values()))
                        _words_rec = float(raw_meta.get("amount_in_words") or 0.0)
                        _grounded_tot = bool(raw_meta.get("printed_total_found")) or _words_rec > 10.0
                        _eff_tot = inv_total
                        _cn_rec = credit_note
                        _cand_net = round2(_s_tx + _s_cg + _s_sg + _s_ig + _s_cs - _cn_rec - post_tax_disc_hdr)
                        if _words_rec > 10.0 and (_eff_tot <= 10.0 or abs(_eff_tot - _words_rec) > 2.0):
                            if abs(_cand_net - _words_rec) <= 1.50:
                                _eff_tot = round2(_words_rec)
                            else:
                                _slabs_ok = False
                        if _slabs_ok and _grounded_tot and _eff_tot > 10.0:
                            if _cn_rec > 0.0 and abs(_cand_net - _eff_tot) > 1.50 and abs((_cand_net + _cn_rec) - _eff_tot) <= 1.05:
                                _cn_rec = 0.0
                                _cand_net = round2(_s_tx + _s_cg + _s_sg + _s_ig + _s_cs - post_tax_disc_hdr)
                            if abs(_eff_tot - _cand_net) <= 1.05:
                                s_gstin = _rec_g
                                if not seller_name_val and _rec_prof.get("canonicalName"):
                                    seller_name_val = str(_rec_prof["canonicalName"]).strip()
                                taxable_total = _s_tx
                                cgst_total = _s_cg
                                sgst_total = _s_sg
                                igst_total = _s_ig
                                cess_total = _s_cs
                                credit_note = _cn_rec
                                inv_total = round2(_eff_tot)
                                round_off = round2(_eff_tot - _cand_net)
                                raw_meta["printed_total_found"] = True
                                raw_meta["accountingSummaryReconciled"] = True
                                _sum_pre_d = round2(float(raw_meta.get("summary_pre_tax_disc") or 0.0))
                                if _sum_pre_d > 0.0 and (discount_total <= 0.0 or discount_total > _s_tx):
                                    discount_total = _sum_pre_d
                                norm_rows = []
                                for _rt_k in sorted(_by_rt.keys()):
                                    _bkt = _by_rt[_rt_k]
                                    _rt_lbl = int(_rt_k) if _rt_k == int(_rt_k) else _rt_k
                                    _lt_s = round2(_bkt["taxable"] + _bkt["cgst"] + _bkt["sgst"] + _bkt["igst"] + _bkt["cess"])
                                    norm_rows.append({
                                        "description": f"GST {_rt_lbl}% Slab Summary",
                                        "hsnSac": "",
                                        "quantity": 1.0,
                                        "unit": "",
                                        "rate": _bkt["taxable"],
                                        "discount": 0.0,
                                        "taxable": _bkt["taxable"],
                                        "gstRate": _rt_k,
                                        "cgst": _bkt["cgst"],
                                        "sgst": _bkt["sgst"],
                                        "igst": _bkt["igst"],
                                        "cess": _bkt["cess"],
                                        "lineTotal": _lt_s,
                                        "ocrBaseAmount": _bkt["taxable"],
                                        "ocrRawGstRate": _rt_k,
                                        "gstRateSource": "tax_summary_slab",
                                        "rowKind": "AccountingSlabSummary",
                                        "lockGstRate": True,
                                        "_explicit_zero_rate": (_rt_k == 0.0),
                                    })
        except Exception:
            pass

    canon = {
        "seller": {"name": seller_name_val, "gstin": s_gstin, "address": s_addr, "pan": s_pan, "pincode": s_pin},
        "buyer": {"name": buyer_name_val, "gstin": b_gstin, "address": b_addr, "pan": b_pan, "pincode": b_pin},
        "invoiceNumber": inv_no,
        "invoiceDate": inv_date,
        "documentType": doc_type_val,
        "placeOfSupply": str(obj.get("placeOfSupply") or "").strip(),
        "irn": irn_val,
        "ackNo": ack_no_val,
        "ackDate": ack_dt_val,
        "reverseCharge": bool(obj.get("reverseCharge", False)),
        "taxBasis": tax_basis_val,
        "invoiceDiscount": round2(clean_num(obj.get("invoiceDiscount"))),
        "postTaxDiscountTotal": post_tax_disc_hdr,
        "discountMode": str(obj.get("discountMode") or "PreTax"),
        "taxableTotal": taxable_total,
        "discountTotal": discount_total,
        "cgstTotal": cgst_total,
        "sgstTotal": sgst_total,
        "igstTotal": igst_total,
        "cessTotal": cess_total,
        "creditNoteTotal": credit_note,
        "otherCharges": other_charges_hdr,
        "roundOff": round_off,
        "invoiceTotal": inv_total,
        "rows": norm_rows,
        "gstSlabs": [],
        "rawTablesHtml": list(obj.get("rawTablesHtml") or []),
    }
    if qr_evidence_out is not None:
        canon["qrEvidence"] = qr_evidence_out
    elif isinstance(obj.get("qrEvidence"), dict) and obj.get("qrEvidence"):
        canon["qrEvidence"] = dict(obj["qrEvidence"])
    if raw_meta:
        canon["_meta"] = raw_meta
    enforce_post_extraction_ground_rules(
        canon,
        raw_text=eff_raw_text,
        known_client_gstin=known_client_gstin,
        known_client_name=known_client_name,
        direction_hint=direction_hint,
        memory_db=memory_db,
    )
    from gst_math import normalize_half_gst_rates
    normalize_half_gst_rates(canon)
    canon["gstSlabs"] = build_gst_slabs(canon.get("rows") or [])
    if not canon["gstSlabs"] and raw_meta.get("summary_slabs_detail"):
        by_rate: Dict[float, Dict[str, float]] = {}
        for sd in raw_meta["summary_slabs_detail"]:
            rt = round2(float(sd.get("rate") or 0.0))
            tx = round2(float(sd.get("taxable") or 0.0))
            if rt <= 0.0 and tx <= 0.0:
                continue
            bucket = by_rate.setdefault(rt, {"gstRate": rt, "taxable": 0.0, "cgst": 0.0, "sgst": 0.0, "igst": 0.0, "cess": 0.0, "combinedTax": 0.0})
            bucket["taxable"] = round2(bucket["taxable"] + tx)
            bucket["cgst"] = round2(bucket["cgst"] + float(sd.get("cgst") or 0.0))
            bucket["sgst"] = round2(bucket["sgst"] + float(sd.get("sgst") or 0.0))
            bucket["igst"] = round2(bucket["igst"] + float(sd.get("igst") or 0.0))
            bucket["cess"] = round2(bucket["cess"] + float(sd.get("cess") or 0.0))
            bucket["combinedTax"] = round2(bucket["cgst"] + bucket["sgst"] + bucket["igst"] + bucket["cess"])
        canon["gstSlabs"] = [by_rate[k] for k in sorted(by_rate.keys())]
    normalize_half_gst_rates(canon)
    canon["_audit"] = audit_invoice_math(
        canon,
        raw_text=eff_raw_text,
        amount_in_words=raw_meta.get("amount_in_words"),
        qr_einvoice=qr_einvoice,
        printed_total_found=raw_meta.get("printed_total_found"),
        known_client_gstin=known_client_gstin,
        direction_hint=direction_hint,
        known_client_name=known_client_name,
        qr_upi_meta=qr_upi_meta,
    )
    return canon
