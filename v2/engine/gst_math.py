from __future__ import annotations

import difflib
import re
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

GSTIN_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"

VALID_STATE_CODES = {
    "01", "02", "03", "04", "05", "06", "07", "08", "09", "10",
    "11", "12", "13", "14", "15", "16", "17", "18", "19", "20",
    "21", "22", "23", "24", "26", "27", "28", "29", "30", "31",
    "32", "33", "34", "35", "36", "37", "38", "97", "99",
}

SUPPORTED_GST_RATES = (0.0, 0.1, 0.25, 1.0, 1.5, 3.0, 5.0, 6.0, 7.5, 12.0, 18.0, 28.0, 40.0)

L2D = {"O": "0", "Q": "0", "D": "0", "I": "1", "L": "1", "Z": "2", "S": "5", "B": "8", "G": "6", "T": "7"}
D2L = {"0": "O", "1": "I", "2": "Z", "5": "S", "8": "B", "6": "G", "4": "A"}
DIGIT_CONFUSIONS = {
    "3": ["8", "5", "2"], "8": ["3", "6", "0", "B"], "5": ["6", "3", "S"], "6": ["5", "8", "0"],
    "0": ["8", "6", "9"], "1": ["7", "4"], "7": ["1", "2"], "2": ["7", "3"], "4": ["9", "1"], "9": ["4", "0"],
}
LETTER_CONFUSIONS = {
    "I": ["L", "T", "1"], "L": ["I", "E"], "O": ["Q", "D", "0"], "B": ["R", "P", "E"],
    "E": ["F", "B", "L"], "F": ["E", "P"], "G": ["C", "6"], "C": ["G", "O"],
    "S": ["5", "8"], "Z": ["2", "7"], "V": ["U", "Y"], "U": ["V"], "K": ["X", "R"],
}


def compute_gstin_check_char(first14: str) -> str:
    total = 0
    for idx, ch in enumerate(first14):
        code = GSTIN_ALPHABET.index(ch)
        prod = code * (1 if idx % 2 == 0 else 2)
        total += (prod // 36) + (prod % 36)
    return GSTIN_ALPHABET[(36 - (total % 36)) % 36]


def is_valid_gstin(gstin: str | None) -> bool:
    if not gstin:
        return False
    s = re.sub(r"[^A-Za-z0-9]", "", gstin).upper()
    if len(s) != 15 or s[:2] not in VALID_STATE_CODES:
        return False
    if not re.match(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$", s):
        return False
    return compute_gstin_check_char(s[:14]) == s[14]


def repair_gstin(raw: str | None, pan_hints: List[str] | None = None) -> Tuple[str, bool, str]:
    """Repair common OCR confusions in a 15-char Indian GSTIN while verifying Mod-36 checksum."""
    if not raw:
        return "", False, "empty"
    s = re.sub(r"[^A-Za-z0-9]", "", raw).upper()
    if len(s) == 16:
        for del_i in range(15, -1, -1):
            sub15 = s[:del_i] + s[del_i + 1:]
            if is_valid_gstin(sub15):
                return sub15, True, f"len16_drop_{del_i}"
        for del_i in (15, 14, 13, 12, 11):
            sub15 = s[:del_i] + s[del_i + 1:]
            if not sub15.isdigit() and sum(1 for ch in sub15[2:7] if ch.isalpha()) >= 2:
                fixed15, ok15, why15 = repair_gstin(sub15, pan_hints=pan_hints)
                if ok15:
                    return fixed15, True, f"len16_drop_{del_i}_{why15}"
    if len(s) != 15:
        return s, False, f"bad_len_{len(s)}"
    if is_valid_gstin(s):
        return s, True, "exact"
    # Reject purely numeric 15-digit IDs (e.g. e-Invoice Ack No / phone / barcode) so D2L never fabricates fake GSTINs
    if s.isdigit() or sum(1 for ch in s[2:7] if ch.isalpha()) < 2:
        return s, False, "not_gstin_pattern"

    chars = list(s)
    for i in (0, 1, 7, 8, 9, 10):
        if chars[i] in L2D:
            chars[i] = L2D[chars[i]]
    for i in (2, 3, 4, 5, 6, 11):
        if chars[i] in D2L:
            chars[i] = D2L[chars[i]]
    if chars[13] in ("2", "7", "S"):
        chars[13] = "Z"

    struct_fixed = "".join(chars)
    if is_valid_gstin(struct_fixed):
        return struct_fixed, True, "structural_fix"

    # Try printed PAN hints (characters 2..12 of GSTIN == 10-char PAN)
    for pan in (pan_hints or []):
        p = re.sub(r"[^A-Za-z0-9]", "", pan or "").upper()
        if len(p) == 10 and re.match(r"^[A-Z]{5}[0-9]{4}[A-Z]$", p):
            # Only apply if PAN shares >= 7 characters with the OCR'd GSTIN PAN slice
            matches = sum(1 for a, b in zip(struct_fixed[2:12], p) if a == b)
            if matches >= 7:
                cand_with_pan = struct_fixed[:2] + p + struct_fixed[12:]
                if is_valid_gstin(cand_with_pan):
                    return cand_with_pan, True, "pan_hint_fix"
                # Repair entity char OCR confusion (e.g. 'Z'->'2', 'I'->'1') before mutating check char
                if cand_with_pan[12] in L2D:
                    cand_ent_fix = cand_with_pan[:12] + L2D[cand_with_pan[12]] + cand_with_pan[13:]
                    if is_valid_gstin(cand_ent_fix):
                        return cand_ent_fix, True, "pan_hint_entity_l2d"
                # Also try check digit at pos 14 computed directly if first 14 chars are clean
                if re.match(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z$", cand_with_pan[:14]):
                    cand_chk = cand_with_pan[:14] + compute_gstin_check_char(cand_with_pan[:14])
                    if is_valid_gstin(cand_chk):
                        return cand_chk, True, "pan_hint_check"

    for idx in range(15):
        alts: List[str] = []
        ch = struct_fixed[idx]
        if ch in L2D:
            alts.append(L2D[ch])
        if ch in D2L:
            alts.append(D2L[ch])
        if ch in DIGIT_CONFUSIONS:
            alts.extend(DIGIT_CONFUSIONS[ch])
        if ch in LETTER_CONFUSIONS:
            alts.extend(LETTER_CONFUSIONS[ch])
        for alt in alts:
            cand = list(struct_fixed)
            cand[idx] = alt
            cs = "".join(cand)
            if is_valid_gstin(cs):
                return cs, True, f"single_char_pos_{idx}"

    return struct_fixed, False, "invalid_checksum"


def round2(x: float) -> float:
    return round(float(x) + 1e-9, 2) if x >= 0 else round(float(x) - 1e-9, 2)


def is_supported_gst_rate(rate: float) -> bool:
    return any(abs(rate - r) <= 0.05 for r in SUPPORTED_GST_RATES)


def normalize_half_gst_rates(inv: Dict[str, Any]) -> bool:
    """Auto-double split CGST/SGST half-rates (e.g. 2.5% -> 5%, 6% -> 12%, 9% -> 18%, 14% -> 28%)
    when the doubled rate is a valid Indian GST slab and matches the extracted CGST+SGST tax."""
    changed = False
    for r in (inv.get("rows") or []):
        if not isinstance(r, dict):
            continue
        tx = float(r.get("taxable") or 0.0)
        rate = float(r.get("gstRate") or 0.0)
        cg = float(r.get("cgst") or 0.0)
        sg = float(r.get("sgst") or 0.0)
        ig = float(r.get("igst") or 0.0)
        tax = cg + sg + ig
        if tx <= 0.0 or rate <= 0.0 or tax <= 0.01:
            continue
        doubled = round2(rate * 2.0)
        if not is_supported_gst_rate(doubled):
            continue
        exp_cur = tx * (rate / 100.0)
        exp_dbl = tx * (doubled / 100.0)
        tol = max(0.50, tx * 0.008)
        is_split_local = (ig <= 0.01 and cg > 0.0 and sg > 0.0 and abs(cg - sg) <= 0.25)
        if (not is_supported_gst_rate(rate) or is_split_local) and abs(exp_dbl - tax) <= tol and abs(exp_dbl - tax) + 0.15 < abs(exp_cur - tax):
            r["gstRate"] = doubled
            changed = True

    slabs = inv.get("gstSlabs")
    if isinstance(slabs, list) and slabs:
        merged: Dict[float, Dict[str, float]] = {}
        slab_changed = False
        for s in slabs:
            if not isinstance(s, dict):
                continue
            s_tx = float(s.get("taxable") or 0.0)
            s_rate = float(s.get("gstRate") or 0.0)
            s_cg = float(s.get("cgst") or 0.0)
            s_sg = float(s.get("sgst") or 0.0)
            s_ig = float(s.get("igst") or 0.0)
            s_cs = float(s.get("cess") or 0.0)
            s_tax = s_cg + s_sg + s_ig
            eff_rate = round2(s_rate)
            if s_tx > 0.0 and s_rate > 0.0 and s_tax > 0.01:
                doubled = round2(s_rate * 2.0)
                if is_supported_gst_rate(doubled):
                    exp_cur = s_tx * (s_rate / 100.0)
                    exp_dbl = s_tx * (doubled / 100.0)
                    tol = max(0.50, s_tx * 0.008)
                    is_split_local = (s_ig <= 0.01 and s_cg > 0.0 and s_sg > 0.0 and abs(s_cg - s_sg) <= 0.25)
                    if (not is_supported_gst_rate(s_rate) or is_split_local) and abs(exp_dbl - s_tax) <= tol and abs(exp_dbl - s_tax) + 0.15 < abs(exp_cur - s_tax):
                        eff_rate = doubled
                        slab_changed = True
                        changed = True
            b = merged.setdefault(
                eff_rate,
                {"gstRate": eff_rate, "taxable": 0.0, "cgst": 0.0, "sgst": 0.0, "igst": 0.0, "cess": 0.0, "combinedTax": 0.0},
            )
            b["taxable"] = round2(b["taxable"] + s_tx)
            b["cgst"] = round2(b["cgst"] + s_cg)
            b["sgst"] = round2(b["sgst"] + s_sg)
            b["igst"] = round2(b["igst"] + s_ig)
            b["cess"] = round2(b["cess"] + s_cs)
            b["combinedTax"] = round2(b["cgst"] + b["sgst"] + b["igst"] + b["cess"])
        if slab_changed:
            inv["gstSlabs"] = [merged[k] for k in sorted(merged.keys())]
    return changed


PARTY_NOISE_PREFIX_RE = re.compile(
    r"^(?:page\s*(?:no\.?)?\s*\d*|print\s+copy|pan(?:\s+no)?|fssai(?:\s+(?:no|lic|exp))?|food\s+license|essai(?:\s+lic)?|"
    r"gst(?:\s*(?:no|num|number))?|gstin(?:/uin)?|gstn(?:\s+no)?|state(?:\s+name|\s+code)?|"
    r"(?:seller|buyer)'?s?\s*state|'s\s+state|"
    r"(?:ka|mh|tn|ap|kl|ts|dl|gj|rj|up)-\d{2}\b|"
    r"phone(?:\s+no)?|ph(?:\s+no)?|mob(?:ile)?(?:\s+no)?|dist\s*ph|contact|email|e-?mail|tel\.?\s*/\s*email|cin|van|"
    r"beat(?:\s+name)?|route(?:\s*(?:no|name))?|salesman|salesrep|dse\s+(?:name|sector)|"
    r"order\s*(?:no|number)|customer\s+order|vehicle(?:\s*(?:no|num|number))?|"
    r"ud(?:ay|y)?am(?:\s*(?:no|num|number|reg))?|msme(?:\s*(?:no|num|number))?|khatha\s+(?:no|number)|pid|mkt|"
    r"eway|e-?way|irn|tkn|ack\.?\s*(?:no|date)|e-?inv|from|to|buyer(?:\s*\(bill\s*to\))?|"
    r"sn\.?|sl\.?\s*no|sr\.?\s*no|product(?:\s+name)?|particulars|description\s+of\s+goods|item\s+name|hsn(?:/sac)?|qty|quantity|mrp|amount|"
    r"bill\s*to(?:\s+gstin)?|billed\s*to|ship\s*to(?:\s+gstin)?|shipped\s*to|shipping\s+(?:address|date)|"
    r"supplier\s+address|registered\s+address|billing\s+address|customer\s+(?:address|details)|"
    r"(?:cust|ret|rtr|urc)\.?\s*(?:code|tin)|party\s+(?:mobile|gstin)|branch\s+name|channel|tax\s+type|place\s+of\s+(?:sale|supply)|mode\s+of\s+payment|"
    r"cn\s+(?:number|date)|sdp\s+id|number\s+of\s+totes|ids?\s+of\s+totes|scan\s+this\s+qr|"
    r"date|dated|del(?:ivery)?\s*(?:date|dt|note|challan)|shipping\s*date|inv(?:oice)?\s*(?:no|number|date|dt|details)|bill\s*(?:no|number|date|dt)|doc(?:ument)?\s*(?:no|number|date)|voucher\s*(?:no|number)|"
    r"po\s*(?:no|number|date)|food\s*lic(?:ense)?|"
    r"sm\s+name|rt\s+name|retailer\s*name|all\s+taxes\s+are|claim|tal\s*%?|credit\s+customer|"
    r"gst\s+invoice(?:/cash)?|tax\s+invoice(?:\s*\(credit\))?|bill\s+of\s+supply|original(?:\s+for\s+recipient)?|"
    r"duplicate|triplicate|reverse\s+charge|for)(?:$|\b|[:.\s\-])",
    re.IGNORECASE,
)

ADDRESS_HINT_RE = re.compile(
    r"\b(?:main\b|cross|road|rd\b|street|st\b|yard|apmc\w*|a\s*p\s*m\s*c|ayard|nagar|puram|phase|plot|industrial|layout|extension|ddpi|d\.?d\.?p\.?i|circle|enclave|survey|"
    r"ward\s+no|pin\s*code|near|beside|opp\.?|bengaluru|bangalore|tumkur|thumkur|tumakur|tumakuru|mysuru|mysore|karnataka|kamataka|india|"
    r"k(?:ha|at|ath)a\s+no|bata?wadi|balawadi|mandipet|belagumba)\b",
    re.IGNORECASE,
)

BUSINESS_KEYWORD_RE = re.compile(
    r"\b(?:enterprises?|traders|treding|trading|marketing|distributors|agenc(?:y|ies)|textiles?|agro|foods|pvt\s+ltd|private\s+limited|llp|limited|ltd\.?|inc\.?|corp\.?|company|wholesale|retail|cash\s+and\s+carry|stores|industries)\b",
    re.IGNORECASE,
)

_SIGNATORY_NOISE_RE = re.compile(
    r"\b(?:authorised|authorized|signatory|signature|proprietor|partner|director|manager|receiver|recipient|duplicate|triplicate|original|tax\s+invoice)\b",
    re.IGNORECASE,
)


def _strip_party_md(s: str) -> str:
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", s or "")
    s = re.sub(r"[*#`\\]+", "", s)
    return re.sub(r"\s+", " ", s).strip()


def clean_party_name_candidate(s: str) -> str:
    """Normalize and reject obvious noise/label/address-only party name strings."""
    s_orig = str(s or "").strip()
    if "{" in s_orig or "}" in s_orig or re.search(r'"\s*:', s_orig):
        return ""
    s = _strip_party_md(s)
    s = re.sub(r"^\(\s*(?:registered\s+as\s+)?(.+?)\s*\)$", r"\1", s, flags=re.IGNORECASE)
    s = re.sub(
        r"^(?:registered\s*name|retailer\s*name|party\s*name|customer\s*name|buyer\s*name|supplier\s*name|seller\s*name|"
        r"company\s+known\s+as|formerly\s+known\s+as|registered\s+as|bill(?:ed)?\s*to|ship(?:ped)?\s*to|m/s\.?)\s*[:\-]?\s+",
        "",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"^(?:buyer(?:'s)?\s+)?name\s*[:\-]\s+", "", s, flags=re.IGNORECASE)
    m_to = re.match(r"^(?:to|from)\.?\s*[:\-]?\s+(.{3,})$", s, re.IGNORECASE)
    if m_to:
        s = m_to.group(1)
    s = re.sub(r"^[A-Za-z]-\d{1,3}-(?=[A-Za-z])", "", s)
    s = re.sub(r"\s+\d{10}(?:\s+[A-Z])?\s*$", "", s)
    s = re.sub(r"\s+20\d{2}-20\d{2}\s*(?:\([^)]*\))?\s*$", "", s)
    s = s.strip(" :-|,'\"")
    if len(s) < 3 or s.startswith("&") or s.lower() in ("address", "name & address", "invoice details", "billing address", "shipping address"):
        return ""
    if re.fullmatch(r"(?:rate|mrp|unit|units|uom|taxable|discount|cgst|sgst|igst|utgst|cess|total|value|amount|price|qty|quantity|hsn|sac)", s, re.IGNORECASE):
        return ""
    if PARTY_NOISE_PREFIX_RE.match(s):
        return ""
    if re.match(r"^(?:ka|mh|tn|ap|kl|ts|dl)-\d{2}(?:\b|[\-\s])", s, re.IGNORECASE):
        return ""
    if re.search(r"(?:karnataka|kamataka)\s*$", s, re.IGNORECASE) and len(s.split()) <= 3 and not BUSINESS_KEYWORD_RE.search(s):
        return ""
    if ADDRESS_HINT_RE.search(s) and not BUSINESS_KEYWORD_RE.search(s):
        return ""
    if re.fullmatch(r"[\d\W]+", s) or re.match(r"^[0-9]{6,}", s):
        return ""
    if " " not in s and re.search(r"[/-]", s) and re.search(r"\d{3,}", s):
        return ""
    ascii_letters = sum(1 for ch in s if ch.isascii() and ch.isalpha())
    non_ascii_letters = sum(1 for ch in s if not ch.isascii() and ch.isalpha())
    if ascii_letters < 3 or non_ascii_letters > ascii_letters:
        return ""
    return s[:120]


def is_suspicious_party_name(s: str) -> Tuple[bool, str]:
    """Return (is_suspicious, reason) for an extracted Seller/Buyer firm name."""
    s_orig = str(s or "").strip()
    if "{" in s_orig or "}" in s_orig or re.search(r'"\s*:', s_orig) or re.match(r'^\s*"?(?:seller|buyer|name|gstin)"?\s*:', s_orig, re.IGNORECASE):
        return True, "json_syntax_artifact"
    raw = _strip_party_md(s).strip(" :-|,'\"")
    if not raw:
        return True, "empty"
    if len(raw) < 3:
        return True, "too_short"
    if PARTY_NOISE_PREFIX_RE.match(raw):
        return True, "noise_label_prefix"
    if re.match(r"^(?:ka|mh|tn|ap|kl|ts|dl)-\d{2}(?:\b|[\-\s])", raw, re.IGNORECASE):
        return True, "state_code_noise"
    if re.search(r"\broute\s*(?:name|no)\b|\burc\s*code\b|\bretailer\s*name\b", raw, re.IGNORECASE):
        return True, "noise_metadata"
    if ADDRESS_HINT_RE.search(raw) and not BUSINESS_KEYWORD_RE.search(raw):
        return True, "address_or_city_only"
    if re.fullmatch(r"[\d\W]+", raw) or re.match(r"^[0-9]{6,}", raw):
        return True, "numeric_noise"
    ascii_letters = sum(1 for ch in raw if ch.isascii() and ch.isalpha())
    non_ascii_letters = sum(1 for ch in raw if not ch.isascii() and ch.isalpha())
    if ascii_letters < 3:
        return True, "insufficient_letters"
    if non_ascii_letters > ascii_letters:
        return True, "non_latin_script_majority"
    if re.fullmatch(r"(?:unknown|n/?a|nil|none|cash|self)", raw, re.IGNORECASE):
        return True, "placeholder"
    if re.fullmatch(r"(?:rate|mrp|unit|units|uom|taxable|discount|cgst|sgst|igst|utgst|cess|total|value|amount|price|qty|quantity|hsn|sac)", raw, re.IGNORECASE):
        return True, "table_column_header"
    return False, ""


def _canon_client_compare(s: str) -> str:
    """Normalize a firm name for Client vs Counterparty collision checks."""
    txt = _strip_party_md(s).upper()
    txt = re.sub(r"\([^)]*\)", " ", txt)
    txt = re.sub(r"\b[A-Z]-\d{1,3}-", " ", txt)
    txt = re.sub(r"\b\d{6,}\b", " ", txt)
    txt = re.sub(
        r"^(?:M/S\.?|MESSRS\.?|RETAILER\s*NAME|PARTY\s*NAME|BUYER\s*NAME|CUSTOMER\s*NAME|TO\.?|FROM\.?)\s*[:\-]?\s*",
        "",
        txt,
    )
    txt = re.sub(r"[^A-Z0-9]+", " ", txt).strip()
    tokens = []
    drop = {"M", "S", "N", "TUMKUR", "TUMAKURU", "THUMKUR", "APMC", "YARD", "BATAWADI", "M", "P", "C", "MPC"}
    for t in txt.split():
        if t in drop:
            continue
        if t in ("TREDING", "TRADNG", "TR"):
            t = "TRADING"
        elif t == "BALAGI":
            t = "BALAJI"
        tokens.append(t)
    # Remove trailing CO/LTD/PVT modifiers only when comparing core tokens separately
    return " ".join(tokens)


def names_match_client(name: str, client_names: List[str]) -> bool:
    """Return True if candidate party name refers to the client's own firm (prevents Client Name in Counterparty)."""
    if not name or not client_names:
        return False
    na = _canon_client_compare(name)
    if len(na) < 4:
        return False
    core_drop = {"CO", "COMPANY", "TRADERS", "TRADING", "ENTERPRISES", "PVT", "PRIVATE", "LTD", "LIMITED", "AND"}
    ta_all = set(na.split())
    ta_core = {t for t in ta_all if t not in core_drop}
    na_compact = na.replace(" ", "")
    for cn in client_names:
        nb = _canon_client_compare(cn)
        if len(nb) < 4:
            continue
        if na == nb or na_compact == nb.replace(" ", ""):
            return True
        if difflib.SequenceMatcher(None, na_compact, nb.replace(" ", "")).ratio() >= 0.80:
            return True
        tb_all = set(nb.split())
        tb_core = {t for t in tb_all if t not in core_drop}
        if ta_core and tb_core and (ta_core == tb_core or (len(ta_core & tb_core) >= len(tb_core) and "TRADING" in ta_all and "TRADING" in tb_all)):
            return True
        inter = len(ta_all & tb_all)
        if inter >= 2 and inter / max(1, min(len(ta_all), len(tb_all))) >= 0.80:
            return True
    return False


_QWEN_APPENDIX_RE = re.compile(r"\n*={3,}\s*QWEN3-VL-4B VERIFICATION\s*={3,}[\s\S]*$", re.IGNORECASE)


def _strip_qwen_verification_appendix(raw_text: str) -> str:
    """Remove appended Qwen JSON verification blocks before regex/line-based OCR inspection."""
    if not raw_text:
        return ""
    return _QWEN_APPENDIX_RE.sub("", raw_text)


def _infer_client_names_from_raw(raw_text: str, client_gstin: str, known_client_name: str = "", buyer_name: str = "") -> List[str]:
    raw_text = _strip_qwen_verification_appendix(raw_text)
    names: List[str] = []
    if known_client_name and known_client_name.strip():
        names.append(known_client_name.strip())
    lines = _html_to_logical_lines(raw_text) if raw_text else []
    cg = re.sub(r"[^A-Z0-9]", "", (client_gstin or "").upper())
    if cg and lines:
        cg_pan = cg[2:12] if len(cg) == 15 else cg
        for idx, ln in enumerate(lines[:80]):
            norm_ln = re.sub(r"[^A-Z0-9]", "", ln.upper())
            if cg in norm_ln or (len(cg_pan) == 10 and cg_pan in norm_ln):
                for off in range(1, 8):
                    if idx - off < 0:
                        break
                    prev = lines[idx - off]
                    if re.search(r"\b(?:seller|from|supplier)\b", prev, re.IGNORECASE):
                        break
                    c = clean_party_name_candidate(prev)
                    if c and ("BALAJI" in c.upper() or re.search(r"\b(?:bill\s*to|billed\s*to|buyer|ship\s*to|retailer)\b", " ".join(lines[max(0, idx - off - 2):idx - off + 1]), re.IGNORECASE)):
                        names.append(c)
                        break
    for b_cand in (buyer_name,):
        if b_cand and not is_suspicious_party_name(b_cand)[0]:
            if any("BALAJI" in n.upper() for n in names) or "BALAJI" in b_cand.upper():
                names.append(b_cand)
    # Deduplicate preserving order
    out: List[str] = []
    seen = set()
    for n in names:
        k = _canon_client_compare(n)
        if k and k not in seen:
            seen.add(k)
            out.append(n)
    return out


def _get_post_tax_discount(inv: Dict[str, Any]) -> float:
    explicit = round2(abs(float(inv.get("postTaxDiscountTotal") or 0.0)))
    if explicit > 0.0:
        return explicit
    if str(inv.get("discountMode") or "").strip().lower() == "posttax":
        return round2(abs(float(inv.get("invoiceDiscount") or 0.0)))
    return 0.0


def enforce_post_extraction_ground_rules(
    inv: Dict[str, Any],
    raw_text: str = "",
    known_client_gstin: str = "",
    known_client_name: str = "",
    direction_hint: str = "Auto",
    memory_db: str = "",
) -> List[str]:
    """
    Apply deterministic post-extraction Ground Rules on canonical invoice dict:
      Rule 1: Strict GSTIN regex + Mod-36 validation (clear garbage like phone numbers).
      Rule 2: Client GSTIN lock + Counterparty Name != Client Name + Junk Name cleanup.
      Rule 3: Saved Supplier GSTIN -> Canonical Name lookup from supplier_memory.db.
      Rule 4: Credit note always non-negative + header taxable != grand-total copy guard + small round-off snap.
    """
    repairs: List[str] = []
    meta = inv.get("_meta") if isinstance(inv.get("_meta"), dict) else {}
    if known_client_gstin and not meta.get("known_client_gstin"):
        meta["known_client_gstin"] = known_client_gstin
    if known_client_name and not meta.get("known_client_name"):
        meta["known_client_name"] = known_client_name
    if direction_hint and direction_hint != "Auto" and not meta.get("direction_hint"):
        meta["direction_hint"] = direction_hint
    if meta:
        inv["_meta"] = meta

    raw = _strip_qwen_verification_appendix(raw_text or str(meta.get("raw_text") or ""))
    eff_cg_raw = known_client_gstin or str(meta.get("known_client_gstin") or "")
    eff_cn_raw = known_client_name or str(meta.get("known_client_name") or "")
    eff_dir_hint = direction_hint if direction_hint != "Auto" else str(meta.get("direction_hint") or "Auto")

    seller = dict(inv.get("seller") or {"name": "", "gstin": ""})
    buyer = dict(inv.get("buyer") or {"name": "", "gstin": ""})

    cg, cg_ok, _ = repair_gstin(eff_cg_raw) if eff_cg_raw else ("", False, "")
    pan_hints = re.findall(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b", raw.upper()) if raw else []

    # Rule 1: Normalize & validate both GSTINs strictly; discard phone/invalid numbers
    for role, party in (("seller", seller), ("buyer", buyer)):
        raw_g = str(party.get("gstin") or "").strip()
        if not raw_g:
            party["gstin"] = ""
            continue
        rep_g, ok_g, _ = repair_gstin(raw_g, pan_hints=pan_hints)
        if ok_g:
            party["gstin"] = rep_g
        else:
            # Reject invalid GSTIN strings (e.g. phone number 9731329698D)
            repairs.append(f"Rule1: cleared invalid {role}.gstin '{raw_g}'")
            party["gstin"] = ""

    # Collect valid GSTINs from raw text (preserving document order) for swap/rescue
    raw_valid_gstins: List[str] = []
    if raw:
        for m_g in re.finditer(r"\b([0-9A-Za-z]{14,16})\b", re.sub(r"[^A-Za-z0-9\s]", " ", raw)):
            tok = m_g.group(1)
            if tok.isdigit():
                continue
            rg, rok, _ = repair_gstin(tok, pan_hints=pan_hints)
            if rok and rg not in raw_valid_gstins:
                raw_valid_gstins.append(rg)

    # Rule 2A: Determine effective Purchase vs Sales direction and lock Client GSTIN
    s_g = seller["gstin"]
    b_g = buyer["gstin"]
    s_name = str(seller.get("name") or "").strip()
    b_name = str(buyer.get("name") or "").strip()
    # v2.10.40: Never let a colliding buyer.name (copied from seller.name) poison client_names and wipe seller.name!
    _safe_bname_for_client = b_name
    if s_name and b_name and _party_similarity(s_name, b_name) >= 0.85:
        if not (eff_cn_raw and names_match_client(b_name, [eff_cn_raw])):
            _safe_bname_for_client = ""
    client_names = _infer_client_names_from_raw(raw, cg if cg_ok else "", eff_cn_raw, _safe_bname_for_client)

    def _is_sales_doc() -> bool:
        h = (eff_dir_hint or "Auto").strip().lower()
        if h == "sales":
            return True
        if h == "purchase":
            return False
        if cg_ok and s_g == cg:
            other_raw = [g for g in raw_valid_gstins if g != cg]
            # 1. Explicit "For <ClientName>" signature at bottom
            sig_lines = _html_to_logical_lines(raw)[-20:] if raw else []
            for ln in reversed(sig_lines):
                m_f = re.search(r"\bfor\s+(.+)$", ln, re.IGNORECASE)
                if m_f and names_match_client(m_f.group(1), client_names):
                    return True
            # 2. Check raw header context: if client GSTIN is in top Seller position (NOT under Buyer/Billed To)
            # and either (a) the other GSTIN is explicitly under Buyer/Billed To, OR (b) B2C/URP with a distinct
            # non-client Buyer name printed under Billed To / Buyer / Customer!
            if raw:
                hdr_lns = _html_to_logical_lines(raw)[:50]
                _buyer_m = ("buyer", "bill to", "billed to", "ship to", "shipped to", "recipient", "consignee", "customer", "sold to")
                _cg_in_buyer = False
                _cg_idx = -1
                _other_in_buyer = False
                for _i_h, _hl in enumerate(hdr_lns):
                    _hl_n = re.sub(r"[^A-Za-z0-9]", "", _hl).upper()
                    _ctx_h = " | ".join(hdr_lns[max(0, _i_h - 3):_i_h + 1]).lower()
                    if _cg_idx < 0 and (cg in _hl_n or cg[2:12] in _hl_n):
                        _cg_idx = _i_h
                        if any(m in _ctx_h for m in _buyer_m):
                            _cg_in_buyer = True
                    if other_raw and any(og in _hl_n for og in other_raw):
                        if any(m in _ctx_h for m in _buyer_m):
                            _other_in_buyer = True
                if _cg_idx >= 0 and _cg_idx <= 12 and not _cg_in_buyer:
                    if other_raw and _other_in_buyer and b_g in other_raw:
                        return True
                    if not other_raw and b_name and not names_match_client(b_name, client_names):
                        return True
        return False

    is_sales = _is_sales_doc()
    if cg_ok:
        if not is_sales:
            # Purchase: Client GSTIN MUST NEVER stay in Seller!
            if s_g == cg:
                other_cand = b_g if (b_g and b_g != cg) else next((g for g in raw_valid_gstins if g != cg), "")
                if other_cand:
                    repairs.append(f"Rule2: swapped Client GSTIN out of seller.gstin ({cg} -> buyer, supplier {other_cand} -> seller)")
                    seller["gstin"] = other_cand
                    buyer["gstin"] = cg
                else:
                    repairs.append(f"Rule2: moved Client GSTIN {cg} from seller.gstin to buyer.gstin")
                    seller["gstin"] = ""
                    buyer["gstin"] = cg
            elif not buyer["gstin"] and (cg in raw_valid_gstins or (cg[2:12] in re.sub(r"[^A-Z0-9]", "", raw.upper()) if raw else False)):
                buyer["gstin"] = cg
                repairs.append(f"Rule2: restored buyer.gstin = Client GSTIN {cg}")
        else:
            if b_g == cg:
                other_cand = s_g if (s_g and s_g != cg) else next((g for g in raw_valid_gstins if g != cg), "")
                buyer["gstin"] = other_cand
                seller["gstin"] = cg
                repairs.append(f"Rule2: swapped Client GSTIN to seller.gstin ({cg}) on Sales bill")

    # Deduplicate identical Seller & Buyer GSTIN
    if seller["gstin"] and seller["gstin"] == buyer["gstin"]:
        if cg_ok and seller["gstin"] == cg and not is_sales:
            seller["gstin"] = ""
        else:
            buyer["gstin"] = ""
        repairs.append("Rule1: cleared duplicate identical GSTIN across seller/buyer")

    # Rule 2B: Junk name filter on both sides
    for role, party in (("seller", seller), ("buyer", buyer)):
        cur_n = str(party.get("name") or "").strip()
        if cur_n:
            bad_n, why_n = is_suspicious_party_name(cur_n)
            if bad_n:
                repairs.append(f"Rule2: cleared junk {role}.name '{cur_n}' ({why_n})")
                party["name"] = ""
            else:
                cleaned_c = clean_party_name_candidate(cur_n)
                if cleaned_c and cleaned_c != cur_n:
                    party["name"] = cleaned_c

    # Rule 2C: Counterparty Name cannot match Client Name!
    cp_role = "buyer" if is_sales else "seller"
    own_role = "seller" if is_sales else "buyer"
    cp_party = buyer if is_sales else seller
    own_party = seller if is_sales else buyer
    if cp_party.get("name") and client_names and names_match_client(cp_party["name"], client_names):
        misplaced = cp_party["name"]
        if not own_party.get("name"):
            own_party["name"] = misplaced
        cp_party["name"] = ""
        repairs.append(f"Rule2: stripped Client name '{misplaced}' from counterparty ({cp_role}.name)")

    # Rule 3: Saved Supplier Memory resolution (fuzzy GSTIN repair + name->GSTIN + GSTIN->Canonical Name)
    if memory_db and Path(memory_db).is_file():
        try:
            from supplier_memory import apply_supplier_memory, resolve_gstin_from_memory

            temp_canon = {
                **inv,
                "seller": seller,
                "buyer": buyer,
            }
            if not cp_party.get("gstin"):
                mg, mname, mwhy = resolve_gstin_from_memory(
                    memory_db,
                    raw_gstin="",
                    candidate_name=str(cp_party.get("name") or ""),
                    client_gstin=cg if cg_ok else "",
                )
                if mg and (not cg_ok or mg != cg):
                    cp_party["gstin"] = mg
                    repairs.append(f"Rule3: filled {cp_role}.gstin={mg} ({mwhy})")
                    if mname and not cp_party.get("name"):
                        cp_party["name"] = mname

            # Save memory_db snapshot cleanly without recursing into normalize_canonical_dict endlessly
            mem_meta = apply_supplier_memory(temp_canon, memory_db, client_gstin=cg if cg_ok else "")
            if mem_meta.get("appliedRules"):
                repairs.extend(f"Rule3: {ar}" for ar in mem_meta["appliedRules"])
                seller = dict(temp_canon.get("seller") or seller)
                buyer = dict(temp_canon.get("buyer") or buyer)
                for k_upd in ("rows", "invoiceNumber", "taxableTotal", "cgstTotal", "sgstTotal", "igstTotal", "invoiceTotal"):
                    if k_upd in temp_canon:
                        inv[k_upd] = temp_canon[k_upd]
        except Exception:
            pass

    # If counterparty name is still empty on Purchase while we have raw text & valid supplier GSTIN, try independent cross-verify extraction
    if raw and not str(seller.get("name") or "").strip():
        ind_tmp = independent_cross_verify_invoice({"seller": seller, "buyer": buyer, "rows": inv.get("rows") or []}, raw_text=raw)
        ind_s = clean_party_name_candidate(ind_tmp.get("independentSellerName") or "")
        if ind_s and not (client_names and names_match_client(ind_s, client_names)):
            seller["name"] = ind_s
            repairs.append(f"Rule2: recovered seller.name '{ind_s}' from independent masthead/signature")

    # Recover/normalize buyer.name from known client name when buyer.gstin == Client GSTIN
    # v2.10.40: Also immediately auto-heal Seller/Buyer name collision (e.g. G788728613623 where buyer.name
    # copied Seller's 'INTELLIGENT RETAIL PRIVATE LIMITED' even though buyer.gstin == Client GSTIN) in 0ms
    # instead of escalating to 144s of chained Qwen calls!
    if cg_ok and not is_sales and buyer.get("gstin") == cg:
        cur_bname = str(buyer.get("name") or "").strip()
        cur_sname = str(seller.get("name") or "").strip()
        collides_with_seller = bool(cur_sname and cur_bname and _party_similarity(cur_sname, cur_bname) >= 0.85)
        non_colliding_cnames = [
            cn for cn in client_names
            if cn and (not cur_sname or _party_similarity(cur_sname, cn) < 0.85)
        ]
        if collides_with_seller:
            if known_client_name and known_client_name.strip() and (not cur_sname or _party_similarity(cur_sname, known_client_name.strip()) < 0.85):
                buyer["name"] = known_client_name.strip()
                repairs.append(f"Rule2: healed colliding client buyer.name '{cur_bname}' -> '{buyer['name']}'")
            elif non_colliding_cnames:
                buyer["name"] = non_colliding_cnames[0]
                repairs.append(f"Rule2: healed colliding client buyer.name '{cur_bname}' -> '{buyer['name']}'")
            else:
                buyer["name"] = ""
                repairs.append(f"Rule2: cleared colliding client buyer.name '{cur_bname}' (matched seller)")
        elif not cur_bname and non_colliding_cnames:
            buyer["name"] = non_colliding_cnames[0]
            repairs.append(f"Rule2: filled client buyer.name '{buyer['name']}'")
        elif cur_bname and known_client_name and known_client_name.strip():
            kc = known_client_name.strip()
            b_comp = re.sub(r"[^a-z0-9]", "", cur_bname.lower())
            k_comp = re.sub(r"[^a-z0-9]", "", kc.lower())
            if b_comp != k_comp:
                sim = difflib.SequenceMatcher(None, b_comp, k_comp).ratio() if (b_comp and k_comp) else 0.0
                b_toks = {t for t in re.findall(r"[a-z0-9]{3,}", cur_bname.lower())}
                k_toks = {t for t in re.findall(r"[a-z0-9]{3,}", kc.lower())}
                if names_match_client(cur_bname, [kc]) or sim >= 0.50 or bool(b_toks & k_toks):
                    buyer["name"] = kc
                    repairs.append(f"Rule2: normalized client buyer.name '{cur_bname}' -> '{kc}'")
    elif cg_ok and is_sales and seller.get("gstin") == cg:
        cur_sname = str(seller.get("name") or "").strip()
        cur_bname = str(buyer.get("name") or "").strip()
        if cur_sname and cur_bname and _party_similarity(cur_sname, cur_bname) >= 0.85:
            if known_client_name and known_client_name.strip() and _party_similarity(cur_bname, known_client_name.strip()) < 0.85:
                seller["name"] = known_client_name.strip()
                repairs.append(f"Rule2: healed colliding client seller.name '{cur_sname}' -> '{seller['name']}'")

    # Keep Seller/Buyer PAN synchronized with validated 15-char GSTINs and never leak Seller PAN onto URP Buyer
    if is_valid_gstin(seller.get("gstin")):
        seller["pan"] = str(seller["gstin"])[2:12]
    if is_valid_gstin(buyer.get("gstin")):
        buyer["pan"] = str(buyer["gstin"])[2:12]
    elif seller.get("pan") and str(buyer.get("pan") or "").strip().upper() == str(seller.get("pan") or "").strip().upper():
        buyer["pan"] = ""

    inv["seller"] = seller
    inv["buyer"] = buyer

    # Drop hallucinated amount-in-words rows (e.g. Qwen reading "Rupees Two Thousand..." as an item row)
    rows_raw = list(inv.get("rows") or [])
    if rows_raw:
        kept_rows_w: List[Dict[str, Any]] = []
        for rw in rows_raw:
            d_txt = str(rw.get("description") or "").strip()
            if d_txt and re.match(r"^(?:rupees|rs\.?|inr)\s+[a-z\s\-]+(?:only|paise)\b", d_txt, re.IGNORECASE):
                repairs.append(f"Rule4: dropped amount-in-words pseudo-row '{d_txt[:40]}'")
                continue
            kept_rows_w.append(rw)
        if len(kept_rows_w) != len(rows_raw):
            inv["rows"] = kept_rows_w

    # Helper to rebuild gstSlabs from rows consistently after any row cleanup
    def _rebuild_slabs_local(r_list: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        by_r: Dict[float, Dict[str, Any]] = {}
        for r in r_list:
            tx_v = float(r.get("taxable") or 0.0)
            cg_v = float(r.get("cgst") or 0.0)
            sg_v = float(r.get("sgst") or 0.0)
            ig_v = float(r.get("igst") or 0.0)
            cs_v = float(r.get("cess") or 0.0)
            if tx_v <= 0.0 and cg_v <= 0.0 and sg_v <= 0.0 and ig_v <= 0.0:
                continue
            rt = round2(float(r.get("gstRate") or 0.0))
            b = by_r.setdefault(rt, {"gstRate": rt, "taxable": 0.0, "cgst": 0.0, "sgst": 0.0, "igst": 0.0, "cess": 0.0, "combinedTax": 0.0})
            b["taxable"] = round2(b["taxable"] + tx_v)
            b["cgst"] = round2(b["cgst"] + cg_v)
            b["sgst"] = round2(b["sgst"] + sg_v)
            b["igst"] = round2(b["igst"] + ig_v)
            b["cess"] = round2(b["cess"] + cs_v)
            b["combinedTax"] = round2(b["cgst"] + b["sgst"] + b["igst"] + b["cess"])
        return [by_r[k] for k in sorted(by_r)]

    # Guard 10x decimal slip on invoiceTotal when Amount-in-Words explicitly confirms the true total (e.g. 2997 vs 299.7)
    amt_words_meta = float(meta.get("amount_in_words") or 0.0)
    hdr_tot_pre = float(inv.get("invoiceTotal") or 0.0)
    if amt_words_meta > 0.0 and hdr_tot_pre > 0.0 and abs(hdr_tot_pre * 10.0 - amt_words_meta) <= 2.0:
        inv["invoiceTotal"] = round2(amt_words_meta)
        repairs.append(f"Rule4: repaired 10x decimal slip on invoiceTotal ({hdr_tot_pre} -> {inv['invoiceTotal']} via amount_in_words)")

    # Rule 4: Credit note must always be non-negative; header taxable cannot copy invoiceTotal when tax > 0; snap <=0.99 round-off
    cn_val = float(inv.get("creditNoteTotal") or 0.0)
    if cn_val < 0.0:
        inv["creditNoteTotal"] = round2(abs(cn_val))
        repairs.append(f"Rule4: normalized negative creditNoteTotal ({cn_val} -> {inv['creditNoteTotal']})")

    hdr_tx = float(inv.get("taxableTotal") or 0.0)
    hdr_tax = float(inv.get("cgstTotal") or 0.0) + float(inv.get("sgstTotal") or 0.0) + float(inv.get("igstTotal") or 0.0)
    hdr_cess = float(inv.get("cessTotal") or 0.0)
    hdr_tot = float(inv.get("invoiceTotal") or 0.0)
    hdr_cn = float(inv.get("creditNoteTotal") or 0.0)
    hdr_ro = float(inv.get("roundOff") or 0.0)
    rows_list = inv.get("rows") or []

    # Exact duplicate row dedup when header totals prove only one copy belongs (e.g. Qwen duplicating single item row 2x)
    if len(rows_list) >= 2 and hdr_tx > 0.0:
        row_tx_all = round2(sum(float(r.get("taxable") or 0.0) for r in rows_list))
        row_tax_all = round2(sum(float(r.get("cgst") or 0.0) + float(r.get("sgst") or 0.0) + float(r.get("igst") or 0.0) for r in rows_list))
        if row_tx_all > hdr_tx + 1.0:
            dedup_rows: List[Dict[str, Any]] = []
            seen_dup_keys: set = set()
            for rw in rows_list:
                dn_k = re.sub(r"[^a-z0-9]", "", str(rw.get("description") or "").lower())
                hk_k = re.sub(r"[^0-9]", "", str(rw.get("hsnSac") or ""))
                tx_k = round2(float(rw.get("taxable") or 0.0))
                rt_k = round2(float(rw.get("gstRate") or 0.0))
                sig_k = (dn_k, hk_k, tx_k, rt_k)
                if tx_k > 0.0 and sig_k in seen_dup_keys:
                    continue
                seen_dup_keys.add(sig_k)
                dedup_rows.append(rw)
            if len(dedup_rows) < len(rows_list):
                d_tx = round2(sum(float(r.get("taxable") or 0.0) for r in dedup_rows))
                d_tax = round2(sum(float(r.get("cgst") or 0.0) + float(r.get("sgst") or 0.0) + float(r.get("igst") or 0.0) for r in dedup_rows))
                if abs(d_tx - hdr_tx) <= 1.00 and (hdr_tax <= 0.05 or abs(d_tax - hdr_tax) <= 1.00):
                    repairs.append(f"Rule4: deduplicated {len(rows_list) - len(dedup_rows)} identical item row(s) matching header taxable {hdr_tx}")
                    inv["rows"] = dedup_rows
                    inv["gstSlabs"] = _rebuild_slabs_local(dedup_rows)
                    rows_list = dedup_rows

    # Drop spurious promo/scheme rows (e.g. Amazon Page-2 "worth Rs.300 get 11% off") when remaining rows cleanly balance invoice total
    if len(rows_list) >= 3 and hdr_tot > 0.0:
        r_tx_s = round2(sum(float(r.get("taxable") or 0.0) for r in rows_list))
        r_tax_s = round2(sum(float(r.get("cgst") or 0.0) + float(r.get("sgst") or 0.0) + float(r.get("igst") or 0.0) for r in rows_list))
        if abs((r_tx_s + r_tax_s + hdr_cess + hdr_ro - hdr_cn) - hdr_tot) > 1.50:
            promo_suspects = [
                i for i, rw in enumerate(rows_list)
                if (
                    float(rw.get("taxable") or 0.0) > 0.0
                    and (float(rw.get("cgst") or 0.0) + float(rw.get("sgst") or 0.0) + float(rw.get("igst") or 0.0)) > float(rw.get("taxable") or 0.0) * 0.42
                )
                or bool(re.search(r"\bworth\s+rs\.?.*\bget\b.*\boff\b|\bscheme\b.*\bpromo\b", str(rw.get("description") or ""), re.IGNORECASE))
            ]
            if 1 <= len(promo_suspects) <= 2:
                rem_rows = [rw for i, rw in enumerate(rows_list) if i not in promo_suspects]
                if rem_rows:
                    rem_tx = round2(sum(float(r.get("taxable") or 0.0) for r in rem_rows))
                    rem_cg = round2(sum(float(r.get("cgst") or 0.0) for r in rem_rows))
                    rem_sg = round2(sum(float(r.get("sgst") or 0.0) for r in rem_rows))
                    rem_ig = round2(sum(float(r.get("igst") or 0.0) for r in rem_rows))
                    rem_tax = round2(rem_cg + rem_sg + rem_ig)
                    hdr_post_disc = _get_post_tax_discount(inv)
                    split_ok = rem_ig > 0.0 or abs(rem_cg - rem_sg) <= 0.15
                    if split_ok and abs((rem_tx + rem_tax + hdr_cess - hdr_cn - hdr_post_disc) - hdr_tot) <= 1.05:
                        repairs.append(f"Rule4: dropped {len(promo_suspects)} spurious promo row(s) so remaining rows reconcile to {hdr_tot}")
                        inv["rows"] = rem_rows
                        inv["taxableTotal"] = rem_tx
                        inv["cgstTotal"] = rem_cg
                        inv["sgstTotal"] = rem_sg
                        inv["igstTotal"] = rem_ig
                        inv["gstSlabs"] = _rebuild_slabs_local(rem_rows)
                        rows_list = rem_rows
                        hdr_tx = rem_tx
                        hdr_tax = rem_tax

    hdr_post_disc = _get_post_tax_discount(inv)
    row_tx_sum = round2(sum(float(r.get("taxable") or 0.0) for r in rows_list))
    if hdr_tot > 0 and hdr_tax > 0.05 and hdr_cn <= 0.05 and hdr_post_disc <= 0.05 and abs(hdr_tx - hdr_tot) <= 0.50:
        if row_tx_sum > 0 and abs((row_tx_sum + hdr_tax + hdr_cess) - hdr_tot) <= 1.05:
            inv["taxableTotal"] = row_tx_sum
            repairs.append(f"Rule4: replaced header taxableTotal ({hdr_tx} -> {row_tx_sum}) so Taxable != Grand Total")
        elif hdr_tot > hdr_tax + hdr_cess:
            cand_hdr_tx = round2(hdr_tot - hdr_tax - hdr_cess)
            if cand_hdr_tx > 0:
                inv["taxableTotal"] = cand_hdr_tx
                repairs.append(f"Rule4: derived header taxableTotal ({hdr_tx} -> {cand_hdr_tx}) from Total - Tax")

    hdr_tx = float(inv.get("taxableTotal") or 0.0)
    hdr_ro = float(inv.get("roundOff") or 0.0)
    if hdr_cess > 0.0 and hdr_tot > 0.0 and hdr_tx > 0.0:
        row_cess_sum = round2(sum(float(r.get("cess") or 0.0) for r in rows_list))
        slabs_list = inv.get("gstSlabs") or []
        slab_cess_sum = round2(sum(float(s.get("cess") or 0.0) for s in slabs_list))
        if row_cess_sum <= 0.01 and slab_cess_sum <= 0.01:
            without_cess = round2(hdr_tx + hdr_tax - hdr_cn - hdr_post_disc + hdr_ro)
            with_cess = round2(without_cess + hdr_cess)
            if abs(without_cess - hdr_tot) <= 2.00 and abs(with_cess - hdr_tot) > 2.00:
                inv["cessTotal"] = 0.0
                repairs.append(f"Rule4: cleared spurious cessTotal ({hdr_cess} -> 0.0; rows/slabs have 0 cess and total already balances)")
                hdr_cess = 0.0

    if hdr_ro == 0.0 and hdr_tot > 0 and hdr_tx > 0:
        exp_no_ro = round2(hdr_tx + hdr_tax + hdr_cess - hdr_cn - hdr_post_disc)
        diff_ro = round2(hdr_tot - exp_no_ro)
        if 0.01 <= abs(diff_ro) <= 0.99:
            inv["roundOff"] = diff_ro
            repairs.append(f"Rule4: absorbed small roundOff ({diff_ro})")

    return repairs


def _norm_party_tokens(s: str) -> List[str]:
    clean = re.sub(r"\b(?:m/s|pvt|private|ltd|limited|co|llp|and)\b", " ", (s or "").lower())
    return [t for t in re.findall(r"[a-z0-9]+", clean) if len(t) >= 2]


def _party_similarity(a: str, b: str) -> float:
    ta, tb = set(_norm_party_tokens(a)), set(_norm_party_tokens(b))
    if not ta or not tb:
        sa, sb = re.sub(r"[^a-z0-9]", "", (a or "").lower()), re.sub(r"[^a-z0-9]", "", (b or "").lower())
        if not sa or not sb:
            return 0.0
        return 1.0 if (sa in sb or sb in sa) else 0.0
    inter = len(ta & tb)
    return inter / max(1, min(len(ta), len(tb)))


def _html_to_logical_lines(raw_text: str) -> List[str]:
    if not raw_text:
        return []
    txt = re.sub(r"<br\s*/?>", "\n", raw_text, flags=re.IGNORECASE)
    txt = re.sub(r"</(?:tr|td|th|p|div|li|h\d)>", "\n", txt, flags=re.IGNORECASE)
    txt = re.sub(r"<[^>]+>", " ", txt)
    out: List[str] = []
    for ln in txt.splitlines():
        s = _strip_party_md(ln)
        if s:
            out.append(s)
    return out


_AUDIT_INV_NO_STOPWORDS = {
    "dated", "date", "no", "num", "number", "ref", "reference", "delivery",
    "note", "mode", "terms", "buyer", "supplier", "order", "dispatch", "doc",
    "document", "details", "invoice", "bill", "gstin", "state", "code", "eway",
    "e-way", "vehicle", "ack", "irn", "particulars", "description", "amount",
    "total", "page", "original", "duplicate", "triplicate", "recipient",
    "copy", "tax", "gst", "cash", "credit", "debit", "memo",
}
_AUDIT_INV_LABEL_RE = re.compile(
    r"(?:invoice|inv\.?|bill|doc(?:ument)?)\s*(?:no\.?|num(?:ber)?|#)\b",
    re.IGNORECASE,
)
_AUDIT_NON_INV_PREFIX_RE = re.compile(
    r"(?:e-?way|buyer'?s?\s*order|order|dispatch|delivery|vehicle|ack|irn|batch|po|lr|gr|challan|transporter|mobile|phone|tel|contact)\s*$",
    re.IGNORECASE,
)
_AUDIT_NEXT_FIELD_LABEL_RE = re.compile(
    r"\b(?:e-?way|buyer'?s?\s*order|order\s*no|dispatch|delivery|vehicle|ack|irn|batch|po\s*no|lr\s*no|gr\s*no|state\s*name|gstin)\b",
    re.IGNORECASE,
)
_AUDIT_DATE_TOKEN_RE = re.compile(
    r"^(?:\d{1,2}[-/.](?:[A-Za-z]{3,9}|\d{1,2})[-/.]\d{2,4}|\d{4}[-/.]\d{1,2}[-/.]\d{1,2})$"
)


def _is_valid_independent_invoice_number(tok: str) -> bool:
    s = (tok or "").strip(" :;,|()[]")
    if len(s) < 2 or len(s) > 28:
        return False
    if s.lower() in _AUDIT_INV_NO_STOPWORDS:
        return False
    if not any(ch.isdigit() for ch in s):
        return False
    if re.search(r"\b(?:e-?way|order|vehicle|ack|irn)\b", s, re.IGNORECASE):
        return False
    if _AUDIT_DATE_TOKEN_RE.match(s):
        return False
    if is_valid_gstin(s):
        return False
    return True


def _extract_independent_invoice_number_from_header(header_lines: List[str]) -> str:
    limit = min(len(header_lines), 24)
    for idx in range(limit):
        ln = header_lines[idx]
        for m_lbl in _AUDIT_INV_LABEL_RE.finditer(ln):
            prefix = ln[: m_lbl.start()]
            if _AUDIT_NON_INV_PREFIX_RE.search(prefix):
                continue
            tail = ln[m_lbl.end() :]
            stop_m = _AUDIT_NEXT_FIELD_LABEL_RE.search(tail)
            tail_segment = tail[: stop_m.start()] if stop_m else tail
            for m_tok in re.finditer(r"([A-Z0-9][A-Z0-9/\-]{1,28})\b", tail_segment, re.IGNORECASE):
                cand = m_tok.group(1).strip(" :;,|()[]")
                if _is_valid_independent_invoice_number(cand):
                    return cand

            # Paired column header like "Invoice No. Dated" followed on the next line by "5866 29-Aug-26"
            if idx + 1 < len(header_lines):
                next_ln = header_lines[idx + 1].strip()
                if next_ln and not _AUDIT_NEXT_FIELD_LABEL_RE.match(next_ln):
                    parts = [p.strip(" :;,|()[]") for p in re.split(r"\s+|\|", next_ln) if p.strip(" :;,|()[]")]
                    for cand in parts[:3]:
                        if _AUDIT_DATE_TOKEN_RE.match(cand):
                            break
                        if _is_valid_independent_invoice_number(cand):
                            return cand
    return ""


def independent_cross_verify_invoice(
    inv: Dict[str, Any],
    raw_text: str = "",
    qr_einvoice: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Stage-1 Audit Agent independent extraction & cross-verification directly from raw_text.
    Independently extracts Seller/Buyer/Invoice#/Total anchors and checks party-name hygiene
    to catch label prefixes ('VEHICLE No.', 'UDAYAM NO'), city-only strings ('TUMAKUR'),
    party collisions, or mismatches even when GSTIN + math checksums balance.
    """
    seller_obj = inv.get("seller") or {}
    buyer_obj = inv.get("buyer") or {}
    seller_name = str(seller_obj.get("name") or "").strip()
    buyer_name = str(buyer_obj.get("name") or "").strip()
    seller_gstin = str(seller_obj.get("gstin") or "").strip().upper()
    buyer_gstin = str(buyer_obj.get("gstin") or "").strip().upper()
    inv_no = str(inv.get("invoiceNumber") or "").strip()
    inv_total = float(inv.get("invoiceTotal") or 0.0)

    raw_text = _strip_qwen_verification_appendix(raw_text)
    has_raw = bool((raw_text or "").strip())
    lines = _html_to_logical_lines(raw_text) if has_raw else []
    tbl_split = len(lines)
    for idx, ln in enumerate(lines):
        if re.search(r"\b(?:hsn(?:/sac)?|particulars|description\s+of\s+goods|sl\.?\s*no|sr\.?\s*no)\b", ln, re.I):
            tbl_split = max(4, idx)
            break
    header_lines = lines[: min(len(lines), max(tbl_split, 28))]
    footer_lines = lines[max(0, len(lines) - 28) :]

    # Independent Seller extraction: (1) bottom "For <Firm>" signature, (2) top masthead before Buyer/Bill To
    ind_seller = ""
    sig_seller = ""
    for ln in reversed(footer_lines):
        m_sig = re.search(r"\bfor\s+([A-Za-z0-9&.,'\-\s]{3,80})$", ln, re.IGNORECASE)
        if m_sig:
            cand_raw = m_sig.group(1).strip()
            if not _SIGNATORY_NOISE_RE.search(cand_raw):
                cand = clean_party_name_candidate(cand_raw)
                if cand:
                    sig_seller = cand
                    break

    masthead_seller = ""
    for idx, ln in enumerate(header_lines[:15]):
        if re.search(r"\b(?:bill\s*to|billed\s*to|buyer|ship\s*to|sold\s*to|party\s*name)\b", ln, re.IGNORECASE):
            break
        cand = clean_party_name_candidate(ln)
        if cand and (BUSINESS_KEYWORD_RE.search(cand) or (idx <= 5 and len(cand.split()) >= 2)):
            masthead_seller = cand
            break
    ind_seller = sig_seller or masthead_seller
    if sig_seller and masthead_seller and _party_similarity(sig_seller, masthead_seller) >= 0.45:
        ind_seller = masthead_seller if len(masthead_seller) >= len(sig_seller) else sig_seller

    # Independent Buyer extraction: anchor lines around Bill To / Buyer / To
    _COMPOUND_BUYER_HDR_SUFFIX_RE = re.compile(
        r"^(?:[/&,\-]\s*)?(?:place\s+of\s+supply|ship\s*to|shipped\s*to|consignee|delivery\s*(?:address|to)?|billing\s*address|buyer\s*details|customer\s*details|details)(?:\s*[:.\-/].*)?$",
        re.IGNORECASE,
    )
    ind_buyer = ""
    for idx, ln in enumerate(header_lines):
        m_b = re.match(
            r"^(?:bill\s*to|billed\s*to|buyer(?:\s*\(bill\s*to\))?|sold\s*to|party(?:\s*name)?|customer(?:\s*name)?|m/s\.?|to\.?)\s*[:.\-]?\s*(.*)$",
            ln,
            re.IGNORECASE,
        )
        if not m_b:
            continue
        rest = m_b.group(1).strip()
        if rest and _COMPOUND_BUYER_HDR_SUFFIX_RE.match(rest):
            rest = ""
        if rest:
            cand = clean_party_name_candidate(rest)
            if cand and _party_similarity(cand, ind_seller) < 0.75:
                ind_buyer = cand
                break
        for off in range(1, 4):
            if idx + off < len(header_lines):
                cand = clean_party_name_candidate(header_lines[idx + off])
                if cand and _party_similarity(cand, ind_seller) < 0.75:
                    ind_buyer = cand
                    break
        if ind_buyer:
            break

    # Independent Invoice Number & Grand Total from raw OCR
    ind_inv_no = _extract_independent_invoice_number_from_header(header_lines)

    ind_total = 0.0
    for ln in reversed(footer_lines):
        if re.search(r"\b(?:net\s*payable|grand\s*total|invoice\s*total|bill\s*amount|payable\s*amount)\b", ln, re.IGNORECASE):
            nums = re.findall(r"([0-9][0-9,]*\.\d{2}|[0-9][0-9,]{2,})", ln)
            if nums:
                try:
                    ind_total = float(nums[-1].replace(",", ""))
                    break
                except Exception:
                    pass

    suspect_fields: List[str] = []
    mismatches: List[str] = []
    cross_blocking: List[str] = []

    if seller_name:
        s_bad, s_why = is_suspicious_party_name(seller_name)
        if s_bad:
            suspect_fields.append("seller.name")
            msg = f"Seller name '{seller_name}' failed Audit hygiene ({s_why})."
            mismatches.append(msg)
            cross_blocking.append(msg)
    elif has_raw and (inv.get("rows") or []):
        suspect_fields.append("seller.name")
        msg = "Seller name missing despite OCR text present."
        mismatches.append(msg)
        cross_blocking.append(msg)

    if buyer_name:
        b_bad, b_why = is_suspicious_party_name(buyer_name)
        if b_bad:
            suspect_fields.append("buyer.name")
            msg = f"Buyer name '{buyer_name}' failed Audit hygiene ({b_why})."
            mismatches.append(msg)
            cross_blocking.append(msg)
    elif has_raw and is_valid_gstin(buyer_gstin) and ind_buyer:
        suspect_fields.append("buyer.name")
        mismatches.append(f"Buyer name missing while Audit independently found '{ind_buyer}'.")

    if seller_name and buyer_name and _party_similarity(seller_name, buyer_name) >= 0.85:
        suspect_fields.extend(["seller.name", "buyer.name"])
        msg = f"Seller and Buyer names collide ('{seller_name}' vs '{buyer_name}')."
        mismatches.append(msg)
        cross_blocking.append(msg)

    if is_valid_gstin(seller_gstin) and is_valid_gstin(buyer_gstin) and seller_gstin == buyer_gstin:
        suspect_fields.extend(["seller.gstin", "buyer.gstin"])
        msg = f"Seller and Buyer GSTIN are identical ({seller_gstin})."
        mismatches.append(msg)
        cross_blocking.append(msg)

    raw_flat = " ".join(lines).lower() if lines else ""
    if has_raw and seller_name and ind_seller:
        sim_s = _party_similarity(seller_name, ind_seller)
        s_toks = _norm_party_tokens(seller_name)
        grounded = bool(s_toks and sum(1 for t in s_toks if t in raw_flat) >= max(1, len(s_toks) // 2))
        if sim_s < 0.45 and (not grounded or BUSINESS_KEYWORD_RE.search(ind_seller)):
            if "seller.name" not in suspect_fields:
                suspect_fields.append("seller.name")
            mismatches.append(f"Seller name '{seller_name}' differs from Audit independent '{ind_seller}'.")

    if has_raw and buyer_name and ind_buyer:
        sim_b = _party_similarity(buyer_name, ind_buyer)
        b_toks = _norm_party_tokens(buyer_name)
        grounded_b = bool(b_toks and sum(1 for t in b_toks if t in raw_flat) >= max(1, len(b_toks) // 2))
        if sim_b < 0.45 and not grounded_b:
            if "buyer.name" not in suspect_fields:
                suspect_fields.append("buyer.name")
            mismatches.append(f"Buyer name '{buyer_name}' differs from Audit independent '{ind_buyer}'.")

    if has_raw and inv_no and ind_inv_no:
        n1 = re.sub(r"[^A-Z0-9]", "", inv_no.upper())
        n2 = re.sub(r"[^A-Z0-9]", "", ind_inv_no.upper())
        _hfold = str.maketrans({"1": "I", "L": "I", "0": "O", "5": "S", "8": "B"})
        if n1 and n2 and n1 != n2 and n1 not in n2 and n2 not in n1 and n1.translate(_hfold) != n2.translate(_hfold):
            suspect_fields.append("invoiceNumber")
            mismatches.append(f"Invoice number '{inv_no}' differs from Audit independent '{ind_inv_no}'.")

    if ind_total > 0 and inv_total > 0 and abs(ind_total - inv_total) > 2.0:
        if not (qr_einvoice and float(qr_einvoice.get("TotInvVal") or 0.0) > 0 and abs(float(qr_einvoice["TotInvVal"]) - inv_total) <= 1.05):
            suspect_fields.append("invoiceTotal")
            mismatches.append(f"Audit footer total ({ind_total:.2f}) differs from extracted ({inv_total:.2f}).")

    dedup_suspects = list(dict.fromkeys(suspect_fields))
    return {
        "stage1Passed": len(cross_blocking) == 0 and len(mismatches) == 0,
        "sellerNameValid": "seller.name" not in dedup_suspects and bool(seller_name),
        "buyerNameValid": "buyer.name" not in dedup_suspects,
        "independentSellerName": ind_seller,
        "independentBuyerName": ind_buyer,
        "independentInvoiceNumber": ind_inv_no,
        "independentInvoiceTotal": round2(ind_total) if ind_total > 0 else 0.0,
        "suspectFields": dedup_suspects,
        "mismatches": mismatches,
        "crossBlocking": cross_blocking,
    }


def audit_invoice_math(
    inv: Dict[str, Any],
    raw_text: str = "",
    truncated: bool = False,
    amount_in_words: Optional[float] = None,
    qr_einvoice: Optional[Dict[str, Any]] = None,
    printed_total_found: Optional[bool] = None,
    known_client_gstin: str = "",
    direction_hint: str = "Auto",
    known_client_name: str = "",
    qr_upi_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = inv.get("rows") or []
    meta = inv.get("_meta") if isinstance(inv.get("_meta"), dict) else {}
    if not raw_text and isinstance(meta.get("raw_text"), str):
        raw_text = meta["raw_text"]
    raw_text = _strip_qwen_verification_appendix(raw_text)
    if not truncated and meta.get("truncated"):
        truncated = True
    if amount_in_words is None and meta.get("amount_in_words"):
        amount_in_words = float(meta["amount_in_words"])
    if printed_total_found is None and "printed_total_found" in meta:
        printed_total_found = bool(meta["printed_total_found"])
    if not known_client_gstin and meta.get("known_client_gstin"):
        known_client_gstin = str(meta["known_client_gstin"])
    if direction_hint == "Auto" and meta.get("direction_hint"):
        direction_hint = str(meta["direction_hint"])
    if not known_client_name and meta.get("known_client_name"):
        known_client_name = str(meta["known_client_name"])

    taxable_total = float(inv.get("taxableTotal") or 0.0)
    cgst_total = float(inv.get("cgstTotal") or 0.0)
    sgst_total = float(inv.get("sgstTotal") or 0.0)
    igst_total = float(inv.get("igstTotal") or 0.0)
    cess_total = float(inv.get("cessTotal") or 0.0)
    round_off = float(inv.get("roundOff") or 0.0)
    credit_note = float(inv.get("creditNoteTotal") or 0.0)
    invoice_total = float(inv.get("invoiceTotal") or 0.0)

    row_taxable_sum = sum(float(r.get("taxable") or 0.0) for r in rows)
    row_cgst_sum = sum(float(r.get("cgst") or 0.0) for r in rows)
    row_sgst_sum = sum(float(r.get("sgst") or 0.0) for r in rows)
    row_igst_sum = sum(float(r.get("igst") or 0.0) for r in rows)
    row_cess_sum = sum(float(r.get("cess") or 0.0) for r in rows)
    row_total_sum = sum(float(r.get("lineTotal") or 0.0) for r in rows)

    bad_rows = []
    row_warnings = []
    max_gst_exceeded_msgs: List[str] = []
    for idx, r in enumerate(rows):
        tx = float(r.get("taxable") or 0.0)
        cg = float(r.get("cgst") or 0.0)
        sg = float(r.get("sgst") or 0.0)
        ig = float(r.get("igst") or 0.0)
        cs = float(r.get("cess") or 0.0)
        lt = float(r.get("lineTotal") or 0.0)
        rate = float(r.get("gstRate") or 0.0)
        issues = []
        row_warns = []
        line_sum_ok = lt <= 0 or abs((tx + cg + sg + ig + cs) - lt) <= 0.25
        if not line_sum_ok:
            issues.append(f"sum_mismatch({tx}+{cg}+{sg}+{ig}+{cs}!={lt})")
        rate_math_ok = True
        got_tax = cg + sg + ig
        if tx > 0 and got_tax > tx * 0.42:
            msg_cap = f"tax_exceeds_max_gst_rate(tax={got_tax:.2f},taxable={tx:.2f})"
            issues.append(msg_cap)
            max_gst_exceeded_msgs.append(f"Row {idx + 1}: GST tax ({got_tax:.2f}) exceeds 42% of taxable ({tx:.2f}).")
            rate_math_ok = False
        if rate == 0 and got_tax > 0.05:
            issues.append(f"tax_on_zero_rate(tax={got_tax:.2f})")
            rate_math_ok = False
        if rate > 0 and tx > 0:
            if not is_supported_gst_rate(rate):
                issues.append(f"non_standard_gst_rate({rate})")
                rate_math_ok = False
            exp_tax = tx * (rate / 100.0)
            if abs(exp_tax - got_tax) > max(0.35, tx * 0.005):
                issues.append(f"gst_rate_mismatch(exp={exp_tax:.2f},got={got_tax:.2f})")
                rate_math_ok = False
        if ig == 0 and (cg > 0 or sg > 0):
            if abs(cg - sg) > 0.005:
                issues.append(f"cgst_sgst_split_mismatch({cg}!={sg})")
                rate_math_ok = False
            if rate == 0:
                issues.append("missing_gst_rate")
                rate_math_ok = False
        if tx <= 0 and lt > 0:
            issues.append("missing_row_taxable")
            rate_math_ok = False
        qty = float(r.get("quantity") or 0.0)
        unit_rate = float(r.get("rate") or 0.0)
        disc = float(r.get("discount") or 0.0)
        if qty > 0 and unit_rate > 0 and tx > 0:
            exp_tx = round2((qty * unit_rate) - disc)
            is_inclusive_unit = (lt > 0 and rate > 0 and abs(exp_tx - lt) <= max(1.50, lt * 0.01))
            if abs(exp_tx - tx) > max(1.50, tx * 0.01) and not is_inclusive_unit:
                msg = f"qty_rate_disc_mismatch(exp={exp_tx:.2f},got={tx:.2f})"
                # If taxable+tax == lineTotal AND GST rate math holds, treat unit-rate difference as non-blocking warning
                if lt > 0 and line_sum_ok and rate_math_ok:
                    row_warns.append(msg)
                else:
                    issues.append(msg)
        if issues:
            bad_rows.append({"row": idx + 1, "issues": issues})
        if row_warns:
            row_warnings.append({"row": idx + 1, "warnings": row_warns})

    eff_tx = taxable_total if taxable_total > 0 else row_taxable_sum
    tax_sum = cgst_total + sgst_total + igst_total
    row_tax_sum = row_cgst_sum + row_sgst_sum + row_igst_sum
    eff_tax = tax_sum if tax_sum > 0 else row_tax_sum
    eff_cess = cess_total if cess_total > 0 else row_cess_sum

    taxable_match = len(rows) > 0 and eff_tx > 0 and abs(row_taxable_sum - eff_tx) <= max(0.50, 0.001 * eff_tx)
    cgst_match = len(rows) > 0 and abs(row_cgst_sum - cgst_total) <= max(0.50, 0.002 * max(cgst_total, 1.0)) if cgst_total > 0 or row_cgst_sum > 0 else True
    sgst_match = len(rows) > 0 and abs(row_sgst_sum - sgst_total) <= max(0.50, 0.002 * max(sgst_total, 1.0)) if sgst_total > 0 or row_sgst_sum > 0 else True
    igst_match = len(rows) > 0 and abs(row_igst_sum - igst_total) <= max(0.50, 0.002 * max(igst_total, 1.0)) if igst_total > 0 or row_igst_sum > 0 else True
    tax_match = len(rows) > 0 and abs(row_tax_sum - eff_tax) <= max(0.50, 0.002 * max(eff_tax, 1.0)) and cgst_match and sgst_match and igst_match

    slabs = inv.get("gstSlabs") or []
    slab_match = True
    slab_rate_errors: List[str] = []
    if slabs and taxable_total > 0:
        slab_tx_sum = sum(float(s.get("taxable") or 0.0) for s in slabs)
        slab_tax_sum = sum(float(s.get("cgst") or 0.0) + float(s.get("sgst") or 0.0) + float(s.get("igst") or 0.0) for s in slabs)
        if abs(slab_tx_sum - taxable_total) > max(0.50, 0.001 * taxable_total):
            slab_match = False
        if abs(slab_tax_sum - tax_sum) > max(0.50, 0.002 * max(tax_sum, 1.0)):
            slab_match = False
    for s in slabs:
        s_tx = float(s.get("taxable") or 0.0)
        s_rate = float(s.get("gstRate") or 0.0)
        s_cg = float(s.get("cgst") or 0.0)
        s_sg = float(s.get("sgst") or 0.0)
        s_ig = float(s.get("igst") or 0.0)
        s_tax = s_cg + s_sg + s_ig
        if s_tx > 0 and s_tax > s_tx * 0.42:
            slab_match = False
            slab_rate_errors.append(f"GST slab {s_rate:g}% tax ({s_tax:.2f}) exceeds 42% of taxable ({s_tx:.2f}).")
        elif s_rate == 0 and s_tax > 0.05:
            slab_match = False
            slab_rate_errors.append(f"GST slab 0% carries non-zero tax ({s_tax:.2f}).")
        elif s_tx > 0 and s_rate > 0:
            if not is_supported_gst_rate(s_rate):
                slab_match = False
                slab_rate_errors.append(f"GST slab rate {s_rate:g}% is not a valid Indian GST rate.")
            else:
                exp_s = s_tx * (s_rate / 100.0)
                if abs(exp_s - s_tax) > max(0.50, s_tx * 0.005):
                    slab_match = False
                    slab_rate_errors.append(
                        f"GST slab {s_rate:g}% tax ({s_tax:.2f}) does not match {s_rate:g}% of taxable ({s_tx:.2f}, expected {exp_s:.2f})."
                    )
        if s_ig == 0 and (s_cg > 0 or s_sg > 0) and abs(s_cg - s_sg) > 0.05:
            slab_match = False
            slab_rate_errors.append(f"GST slab {s_rate:g}% CGST ({s_cg:.2f}) != SGST ({s_sg:.2f}).")

    header_taxable_ok = (invoice_total <= 0) or (taxable_total > 0)
    header_cgst_sgst_ok = (igst_total > 0) or (abs(cgst_total - sgst_total) <= 0.005)
    header_tax_cap_ok = eff_tx <= 0 or eff_tax <= eff_tx * 0.42

    post_tax_disc = _get_post_tax_discount(inv)
    other_charges = float(inv.get("otherCharges") or 0.0)
    round_off_valid = abs(round_off) <= 10.0
    expected_grand_no_ro = eff_tx + eff_tax + eff_cess + other_charges - credit_note - post_tax_disc
    expected_grand = expected_grand_no_ro + round_off
    grand_diff = abs(expected_grand - invoice_total) if invoice_total > 0 else 9999.0
    grand_balanced = invoice_total > 0 and (
        (round_off_valid and grand_diff <= 1.05) or abs(expected_grand_no_ro - invoice_total) <= 1.05
    )

    blocking_issues: List[str] = []
    if not round_off_valid:
        blocking_issues.append(
            f"Abnormal round-off ({round_off:+.2f}) exceeds ±10.00 limit — possible duplicated rows or unmapped deduction."
        )
    if truncated or (raw_text and (raw_text.lower().count("<table") > raw_text.lower().count("</table>") or raw_text.rstrip().endswith("<"))):
        blocking_issues.append("OCR output was truncated mid-table before end of invoice.")
    for m_cap in max_gst_exceeded_msgs:
        blocking_issues.append(m_cap)
    if not header_tax_cap_ok:
        blocking_issues.append(f"Header GST tax ({eff_tax:.2f}) exceeds 42% of taxable ({eff_tx:.2f}).")
    if credit_note < -0.01:
        blocking_issues.append(f"Credit note total ({credit_note:.2f}) must be non-negative.")
    if not str(inv.get("invoiceNumber") or "").strip():
        blocking_issues.append("Invoice number is missing.")
    if not taxable_match and rows:
        blocking_issues.append(f"Row taxable sum ({row_taxable_sum:.2f}) mismatches header taxable total ({eff_tx:.2f}).")
    if not tax_match and rows:
        blocking_issues.append(f"Row tax sum ({row_tax_sum:.2f}) mismatches header tax total ({eff_tax:.2f}).")
    if not slab_match:
        if slab_rate_errors:
            for sre in slab_rate_errors:
                if sre not in blocking_issues:
                    blocking_issues.append(sre)
        else:
            blocking_issues.append("GST slab totals do not reconcile to invoice header taxable/tax totals.")
    if not grand_balanced:
        if post_tax_disc > 0.0:
            blocking_issues.append(f"Taxable + Tax - CreditNote - PostTaxDiscount ({post_tax_disc:.2f}) + RoundOff ({expected_grand:.2f}) != Invoice Total ({invoice_total:.2f}).")
        else:
            blocking_issues.append(f"Taxable + Tax - CreditNote + RoundOff ({expected_grand:.2f}) != Invoice Total ({invoice_total:.2f}).")
    eff_upi_meta = qr_upi_meta if isinstance(qr_upi_meta, dict) else (meta.get("qr_upi_meta") if isinstance(meta.get("qr_upi_meta"), dict) else None)
    # v2.10.53: When UPI QR or NIC e-Invoice QR explicitly verifies invoiceTotal AND Amount-in-Words
    # is an exact trailing-digit suffix (e.g. "4167.97" ends "34167.97" because line-wrap dropped "Thirty"),
    # downgrade to a non-blocking warning instead of blocking a verified invoice!
    _qr_confirms_total = False
    if invoice_total > 0:
        if isinstance(qr_einvoice, dict):
            try:
                _qt_v = float(qr_einvoice.get("TotInvVal") or 0.0)
                if _qt_v > 0 and abs(_qt_v - invoice_total) <= 1.05:
                    _qr_confirms_total = True
            except Exception:
                pass
        if not _qr_confirms_total and isinstance(eff_upi_meta, dict):
            try:
                _ut_v = float(str(eff_upi_meta.get("amount") or "0").replace(",", "") or 0.0)
                if _ut_v > 0 and abs(_ut_v - invoice_total) <= 1.05:
                    _qr_confirms_total = True
            except Exception:
                pass
    _words_prefix_truncated = False
    if (
        _qr_confirms_total
        and amount_in_words
        and 0 < amount_in_words < invoice_total
        and abs(amount_in_words - invoice_total) > 1.05
    ):
        _w_s = f"{amount_in_words:.2f}"
        _t_s = f"{invoice_total:.2f}"
        _w_i = str(int(round(amount_in_words)))
        _t_i = str(int(round(invoice_total)))
        if (len(_w_i) >= 3 and _t_s.endswith(_w_s)) or (len(_w_i) >= 3 and _t_i.endswith(_w_i) and abs((amount_in_words % 1.0) - (invoice_total % 1.0)) <= 0.02):
            _words_prefix_truncated = True
            row_warnings.append(
                f"Amount-in-Words ({amount_in_words:.2f}) appears prefix-truncated across line-wrap; QR confirms Invoice Total ({invoice_total:.2f})."
            )
    if amount_in_words and amount_in_words > 0 and invoice_total > 0 and abs(amount_in_words - invoice_total) > 1.05 and not _words_prefix_truncated:
        blocking_issues.append(f"Printed Amount-in-Words ({amount_in_words:.2f}) mismatches extracted Invoice Total ({invoice_total:.2f}).")
    if printed_total_found is False and invoice_total > 0 and not amount_in_words and not (qr_einvoice and qr_einvoice.get("TotInvVal")):
        blocking_issues.append("Printed grand total was not found directly; total was inferred only.")
    qr_item_count_mismatch = False
    if qr_einvoice:
        qtot = float(qr_einvoice.get("TotInvVal") or 0.0)
        if qtot > 0 and invoice_total > 0 and abs(qtot - invoice_total) > 1.05:
            blocking_issues.append(f"e-Invoice QR total ({qtot:.2f}) mismatches Invoice Total ({invoice_total:.2f}).")
        try:
            qcnt = int(float(qr_einvoice.get("ItemCnt") or 0))
            if qcnt > 0 and len(rows) < qcnt:
                qr_item_count_mismatch = True
                blocking_issues.append(f"e-Invoice QR reports {qcnt} item(s), but only {len(rows)} row(s) were extracted.")
        except Exception:
            pass
    if eff_upi_meta:
        upi_tax = round2(
            float(eff_upi_meta.get("cgst") or 0.0)
            + float(eff_upi_meta.get("sgst") or 0.0)
            + float(eff_upi_meta.get("igst") or 0.0)
        )
        if upi_tax > 0.50 and abs(eff_tax - upi_tax) > max(2.0, upi_tax * 0.02):
            blocking_issues.append(f"Extracted GST ({eff_tax:.2f}) mismatches UPI QR GST breakdown ({upi_tax:.2f}).")

    seller_obj = inv.get("seller") or {}
    buyer_obj = inv.get("buyer") or {}
    seller_gstin = seller_obj.get("gstin")
    buyer_gstin = buyer_obj.get("gstin")
    seller_ok = is_valid_gstin(seller_gstin)
    buyer_ok = is_valid_gstin(buyer_gstin)
    if not seller_ok:
        blocking_issues.append("Seller GSTIN checksum invalid or missing.")

    sg_norm = re.sub(r"[^A-Z0-9]", "", str(seller_gstin or "").upper())
    bg_norm = re.sub(r"[^A-Z0-9]", "", str(buyer_gstin or "").upper())
    if (
        seller_ok
        and buyer_ok
        and len(sg_norm) >= 2
        and len(bg_norm) >= 2
        and sg_norm[:2] != bg_norm[:2]
        and (cgst_total > 0.01 or sgst_total > 0.01)
        and igst_total <= 0.01
    ):
        blocking_issues.append(
            f"Inter-state invoice (Seller state {sg_norm[:2]} != Buyer state {bg_norm[:2]}) cannot book CGST+SGST instead of IGST."
        )

    cg_norm = re.sub(r"[^A-Z0-9]", "", (known_client_gstin or "").upper())
    _dir_h_low = (direction_hint or "Auto").strip().lower()
    is_sales_dir = (_dir_h_low == "sales") or (
        _dir_h_low == "auto" and bool(cg_norm) and sg_norm == cg_norm and bg_norm != cg_norm
    )
    if cg_norm and is_valid_gstin(cg_norm):
        if _dir_h_low == "purchase" and sg_norm == cg_norm:
            blocking_issues.append("Client GSTIN cannot be assigned to Seller on a Purchase invoice.")
        elif _dir_h_low == "sales" and bg_norm == cg_norm:
            blocking_issues.append("Client GSTIN cannot be assigned to Buyer on a Sales invoice.")

    client_names_chk = _infer_client_names_from_raw(raw_text, cg_norm, known_client_name, str((seller_obj if is_sales_dir else buyer_obj).get("name") or ""))
    cp_name_chk = str((buyer_obj if is_sales_dir else seller_obj).get("name") or "").strip()
    if cp_name_chk and client_names_chk and names_match_client(cp_name_chk, client_names_chk):
        blocking_issues.append(f"Counterparty name '{cp_name_chk}' cannot match Client name.")

    if bad_rows and not blocking_issues:
        first_br = bad_rows[0]
        blocking_issues.append(
            f"{len(bad_rows)} row(s) failed line-level arithmetic (e.g. Row {first_br['row']}: {', '.join(first_br['issues'][:2])})."
        )

    cross_verification = independent_cross_verify_invoice(inv, raw_text=raw_text, qr_einvoice=qr_einvoice)
    for c_msg in cross_verification.get("crossBlocking") or []:
        if c_msg not in blocking_issues:
            blocking_issues.append(c_msg)

    missing_invoice_date = not bool(str(inv.get("invoiceDate") or "").strip())
    html_complete = not (truncated or (raw_text and (raw_text.lower().count("<table") > raw_text.lower().count("</table>") or raw_text.rstrip().endswith("<"))))
    words_match = True if (not (amount_in_words and amount_in_words > 0 and invoice_total > 0) or _words_prefix_truncated) else abs(amount_in_words - invoice_total) <= 1.05
    summary_only_balanced = (
        len(rows) == 0
        and len(slabs) > 0
        and taxable_total > 0.0
        and slab_match
        and abs(sum(float(s.get("taxable") or 0.0) for s in slabs) - taxable_total) <= max(0.50, 0.001 * taxable_total)
        and abs(sum(float(s.get("cgst") or 0.0) + float(s.get("sgst") or 0.0) + float(s.get("igst") or 0.0) for s in slabs) - tax_sum) <= max(0.50, 0.002 * max(tax_sum, 1.0))
    )
    fully_balanced_val = (
        ((len(rows) > 0 and len(bad_rows) == 0 and taxable_match and tax_match) or summary_only_balanced)
        and slab_match
        and grand_balanced
        and words_match
        and html_complete
        and len(blocking_issues) == 0
        and header_taxable_ok
        and header_cgst_sgst_ok
        and header_tax_cap_ok
        and seller_ok
    )
    needs_ai_crosscheck = (
        not fully_balanced_val
        or missing_invoice_date
        or not cross_verification.get("stage1Passed", True)
        or (bool(buyer_gstin) and not buyer_ok)
    )

    return {
        "row_count": len(rows),
        "bad_rows": bad_rows,
        "row_warnings": row_warnings,
        "qr_item_count_mismatch": qr_item_count_mismatch,
        "row_taxable_sum": round2(row_taxable_sum),
        "row_cgst_sum": round2(row_cgst_sum),
        "row_sgst_sum": round2(row_sgst_sum),
        "row_igst_sum": round2(row_igst_sum),
        "row_tax_sum": round2(row_tax_sum),
        "row_total_sum": round2(row_total_sum),
        "taxable_match": taxable_match,
        "tax_match": tax_match,
        "slab_match": slab_match,
        "grand_balanced": grand_balanced,
        "grand_diff": round2(grand_diff),
        "words_match": words_match,
        "amount_in_words": round2(amount_in_words) if amount_in_words else 0.0,
        "missing_invoice_date": missing_invoice_date,
        "html_complete": html_complete,
        "truncated": not html_complete,
        "blocking_issues": blocking_issues,
        "seller_gstin_valid": seller_ok,
        "buyer_gstin_valid": buyer_ok,
        "cross_verification": cross_verification,
        "needs_ai_crosscheck": needs_ai_crosscheck,
        "fully_balanced": fully_balanced_val,
    }


# ---------------- Stage 4 Parallel 1-to-1 Category Audit Child Registry ----------------
AuditChildHandler = Callable[[Dict[str, Any], Dict[str, Any]], Dict[str, Any]]
AUDIT_REGISTRY: Dict[str, AuditChildHandler] = {}


def _audit_child_supplier_identity(inv: Dict[str, Any], meta_ctx: Dict[str, Any]) -> Dict[str, Any]:
    seller_obj = inv.get("seller") or {}
    s_gstin = seller_obj.get("gstin")
    s_name = str(seller_obj.get("name") or "").strip()
    ok = is_valid_gstin(s_gstin)
    cross = (meta_ctx.get("base_audit") or {}).get("cross_verification") or {}
    blocking: List[str] = [] if ok else ["Seller GSTIN checksum invalid or missing."]
    warnings: List[str] = []
    for m in cross.get("crossBlocking") or []:
        if "seller" in m.lower() and m not in blocking:
            blocking.append(m)
    for m in cross.get("mismatches") or []:
        if "seller" in m.lower() and m not in blocking and m not in warnings:
            warnings.append(m)
    passed = ok and not any("seller" in b.lower() for b in blocking)
    return {
        "passed": passed,
        "blocking": blocking,
        "warnings": warnings,
        "metrics": {
            "sellerGstin": s_gstin or "",
            "sellerName": s_name,
            "independentSellerName": str(cross.get("independentSellerName") or ""),
            "sellerNameValid": bool(cross.get("sellerNameValid", bool(s_name))),
            "valid": ok,
        },
    }


def _audit_child_buyer_direction(inv: Dict[str, Any], meta_ctx: Dict[str, Any]) -> Dict[str, Any]:
    buyer_obj = inv.get("buyer") or {}
    b_gstin = buyer_obj.get("gstin")
    b_name = str(buyer_obj.get("name") or "").strip()
    ok = is_valid_gstin(b_gstin)
    cross = (meta_ctx.get("base_audit") or {}).get("cross_verification") or {}
    blocking: List[str] = []
    warnings: List[str] = [] if ok or not b_gstin else [f"Buyer GSTIN checksum invalid ({b_gstin})."]
    for m in cross.get("crossBlocking") or []:
        if "buyer" in m.lower() and m not in blocking:
            blocking.append(m)
    for m in cross.get("mismatches") or []:
        if "buyer" in m.lower() and m not in blocking and m not in warnings:
            warnings.append(m)
    return {
        "passed": len(blocking) == 0,
        "blocking": blocking,
        "warnings": warnings,
        "metrics": {
            "buyerGstin": b_gstin or "",
            "buyerName": b_name,
            "independentBuyerName": str(cross.get("independentBuyerName") or ""),
            "buyerNameValid": bool(cross.get("buyerNameValid", True)),
            "valid": ok,
        },
    }


def _audit_child_invoice_header(inv: Dict[str, Any], meta_ctx: Dict[str, Any]) -> Dict[str, Any]:
    inv_no = str(inv.get("invoiceNumber") or "").strip()
    inv_dt = str(inv.get("invoiceDate") or "").strip()
    cross = (meta_ctx.get("base_audit") or {}).get("cross_verification") or {}
    warnings: List[str] = [] if inv_no else ["Invoice number missing."]
    if not inv_dt:
        warnings.append("Invoice date is missing or could not be parsed.")
    for m in cross.get("mismatches") or []:
        if "invoice number" in m.lower() and m not in warnings:
            warnings.append(m)
    return {
        "passed": bool(inv_no) and bool(inv_dt) and "invoiceNumber" not in (cross.get("suspectFields") or []),
        "blocking": [],
        "warnings": warnings,
        "metrics": {
            "invoiceNumber": inv_no,
            "independentInvoiceNumber": str(cross.get("independentInvoiceNumber") or ""),
            "invoiceDate": inv_dt,
            "missingInvoiceDate": not bool(inv_dt),
        },
    }


def _audit_child_qr_authority(inv: Dict[str, Any], meta_ctx: Dict[str, Any]) -> Dict[str, Any]:
    qr_e = meta_ctx.get("qr_einvoice") or {}
    inv_tot = float(inv.get("invoiceTotal") or 0.0)
    rows = inv.get("rows") or []
    free_rows = sum(1 for r in rows if float(r.get("taxable") or 0.0) <= 0.0 and float(r.get("lineTotal") or 0.0) <= 0.0 and str(r.get("description") or "").strip())
    qr_cnt = int(qr_e.get("ItemCnt") or 0) if qr_e else 0
    blocking: List[str] = []
    warnings: List[str] = []
    if qr_e:
        qtot = float(qr_e.get("TotInvVal") or 0.0)
        cn_ded = float(inv.get("creditNoteTotal") or 0.0) + float(inv.get("postTaxDiscountTotal") or 0.0)
        tot_matches_with_ded = cn_ded > 0.50 and inv_tot > 0 and abs((inv_tot + cn_ded) - qtot) <= 1.05
        if qtot > 0 and inv_tot > 0 and abs(qtot - inv_tot) > 1.05 and not tot_matches_with_ded:
            blocking.append(f"e-Invoice QR total ({qtot:.2f}) mismatches Invoice Total ({inv_tot:.2f}).")
        if qr_cnt > 0 and len(rows) > 0 and len(rows) != qr_cnt:
            warnings.append(f"QR reports {qr_cnt} item(s), extracted {len(rows)} row(s) ({free_rows} zero-value/free).")
    return {
        "passed": len(blocking) == 0,
        "blocking": blocking,
        "warnings": warnings,
        "metrics": {
            "hasQr": bool(qr_e),
            "qrItemCount": qr_cnt,
            "extractedRowCount": len(rows),
            "freeZeroRows": free_rows,
        },
    }


def _audit_child_multipage_continuity(inv: Dict[str, Any], meta_ctx: Dict[str, Any]) -> Dict[str, Any]:
    raw_text = str(meta_ctx.get("raw_text") or "")
    trunc = bool(meta_ctx.get("truncated")) or bool(
        raw_text and (raw_text.lower().count("<table") > raw_text.lower().count("</table>") or raw_text.rstrip().endswith("<"))
    )
    return {
        "passed": not trunc,
        "blocking": (["OCR output was truncated mid-table before end of invoice."] if trunc else []),
        "warnings": [],
        "metrics": {"htmlComplete": not trunc},
    }


def _audit_child_line_items(inv: Dict[str, Any], meta_ctx: Dict[str, Any]) -> Dict[str, Any]:
    base = meta_ctx.get("base_audit") or {}
    blocking: List[str] = []
    if base.get("row_count", 0) > 0 and not base.get("taxable_match"):
        tx_sum = float(base.get("row_taxable_sum") or 0.0)
        eff_tx = float(inv.get("taxableTotal") or tx_sum)
        blocking.append(f"Row taxable sum ({tx_sum:.2f}) mismatches header taxable total ({eff_tx:.2f}).")
    return {
        "passed": len(blocking) == 0 and len(base.get("bad_rows") or []) == 0 and base.get("row_count", 0) > 0,
        "blocking": blocking,
        "warnings": [w for w in (base.get("row_warnings") or [])],
        "metrics": {"rowCount": base.get("row_count", 0), "badRowCount": len(base.get("bad_rows") or [])},
    }


def _audit_child_hsn_classification(inv: Dict[str, Any], meta_ctx: Dict[str, Any]) -> Dict[str, Any]:
    rows = inv.get("rows") or []
    rate_issues = [
        idx + 1
        for idx, r in enumerate(rows)
        if float(r.get("gstRate") or 0.0) > 0 and not is_supported_gst_rate(float(r.get("gstRate") or 0.0))
    ]
    return {
        "passed": len(rate_issues) == 0,
        "blocking": [],
        "warnings": ([f"Rows with non-standard GST rate: {rate_issues}"] if rate_issues else []),
        "metrics": {"nonStandardRows": len(rate_issues)},
    }


def _audit_child_discount_charges(inv: Dict[str, Any], meta_ctx: Dict[str, Any]) -> Dict[str, Any]:
    disc = max(float(inv.get("discountTotal") or 0.0), float(inv.get("invoiceDiscount") or 0.0))
    d_mode = str(inv.get("discountMode") or "PreTax")
    cn = float(inv.get("creditNoteTotal") or 0.0)
    return {
        "passed": True,
        "blocking": [],
        "warnings": [],
        "metrics": {"discountTotal": disc, "discountMode": d_mode, "creditNoteTotal": cn},
    }


def _audit_child_round_off(inv: Dict[str, Any], meta_ctx: Dict[str, Any]) -> Dict[str, Any]:
    ro = float(inv.get("roundOff") or 0.0)
    blocking: List[str] = []
    warnings: List[str] = []
    if abs(ro) > 10.0:
        blocking.append(f"Abnormal round-off ({ro:+.2f}) exceeds ±10.00 limit — possible duplicated rows or unmapped deduction.")
    elif abs(ro) > 5.0:
        warnings.append(f"Large round-off ({ro:.2f}).")
    return {
        "passed": len(blocking) == 0 and abs(ro) <= 5.0,
        "blocking": blocking,
        "warnings": warnings,
        "metrics": {"roundOff": ro},
    }


def _audit_child_tax_summary_slab(inv: Dict[str, Any], meta_ctx: Dict[str, Any]) -> Dict[str, Any]:
    base = meta_ctx.get("base_audit") or {}
    blocking: List[str] = []
    if base.get("row_count", 0) > 0 and not base.get("tax_match"):
        rt = float(base.get("row_tax_sum") or 0.0)
        ht = float(inv.get("cgstTotal") or 0.0) + float(inv.get("sgstTotal") or 0.0) + float(inv.get("igstTotal") or 0.0)
        blocking.append(f"Row tax sum ({rt:.2f}) mismatches header tax total ({(ht if ht > 0 else rt):.2f}).")
    if not base.get("slab_match", True):
        blocking.append("GST slab totals do not reconcile to invoice header taxable/tax totals.")
    return {
        "passed": len(blocking) == 0,
        "blocking": blocking,
        "warnings": [],
        "metrics": {"taxMatch": bool(base.get("tax_match")), "slabMatch": bool(base.get("slab_match"))},
    }


def _audit_child_totals_words(inv: Dict[str, Any], meta_ctx: Dict[str, Any]) -> Dict[str, Any]:
    base = meta_ctx.get("base_audit") or {}
    inv_tot = float(inv.get("invoiceTotal") or 0.0)
    tx = float(inv.get("taxableTotal") or base.get("row_taxable_sum") or 0.0)
    ht = float(inv.get("cgstTotal") or 0.0) + float(inv.get("sgstTotal") or 0.0) + float(inv.get("igstTotal") or 0.0)
    eff_tax = ht if ht > 0 else float(base.get("row_tax_sum") or 0.0)
    cess = float(inv.get("cessTotal") or 0.0)
    ro = float(inv.get("roundOff") or 0.0)
    cn = float(inv.get("creditNoteTotal") or 0.0)
    ptd = _get_post_tax_discount(inv)
    expected_grand = tx + eff_tax + cess - cn - ptd + ro
    blocking: List[str] = []
    if not base.get("grand_balanced"):
        if ptd > 0.0:
            blocking.append(f"Taxable + Tax - CreditNote - PostTaxDiscount ({ptd:.2f}) + RoundOff ({expected_grand:.2f}) != Invoice Total ({inv_tot:.2f}).")
        else:
            blocking.append(f"Taxable + Tax - CreditNote + RoundOff ({expected_grand:.2f}) != Invoice Total ({inv_tot:.2f}).")
    words_val = float(base.get("amount_in_words") or 0.0)
    if words_val > 0 and inv_tot > 0 and abs(words_val - inv_tot) > 1.05 and not bool(base.get("words_match")):
        blocking.append(f"Printed Amount-in-Words ({words_val:.2f}) mismatches extracted Invoice Total ({inv_tot:.2f}).")
    printed_found = meta_ctx.get("printed_total_found")
    qr_e = meta_ctx.get("qr_einvoice") or {}
    if printed_found is False and inv_tot > 0 and not words_val and not qr_e.get("TotInvVal"):
        blocking.append("Printed grand total was not found directly; total was inferred only.")
    return {
        "passed": len(blocking) == 0,
        "blocking": blocking,
        "warnings": [],
        "metrics": {"invoiceTotal": inv_tot, "amountInWords": words_val, "grandBalanced": bool(base.get("grand_balanced"))},
    }


def _audit_child_generic(cat_name: str, inv: Dict[str, Any], meta_ctx: Dict[str, Any]) -> Dict[str, Any]:
    return {"passed": True, "blocking": [], "warnings": [], "metrics": {"category": cat_name, "mode": "generic"}}


for _acat, _afn in (
    ("supplier_identity", _audit_child_supplier_identity),
    ("buyer_direction", _audit_child_buyer_direction),
    ("invoice_header", _audit_child_invoice_header),
    ("qr_authority", _audit_child_qr_authority),
    ("multipage_continuity", _audit_child_multipage_continuity),
    ("line_items", _audit_child_line_items),
    ("hsn_classification", _audit_child_hsn_classification),
    ("discount_charges", _audit_child_discount_charges),
    ("round_off", _audit_child_round_off),
    ("tax_summary_slab", _audit_child_tax_summary_slab),
    ("totals_words", _audit_child_totals_words),
):
    AUDIT_REGISTRY[_acat] = _afn


def run_parallel_category_audits(
    inv: Dict[str, Any],
    categories: List[str],
    pool: ThreadPoolExecutor,
    bus: Any = None,
    invoice_id: str = "",
    pass_no: int = 1,
    qr_einvoice: Optional[Dict[str, Any]] = None,
    truncated: bool = False,
    known_client_gstin: str = "",
    direction_hint: str = "",
    known_client_name: str = "",
    qr_upi_meta: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Spawn N parallel Stage-4 Audit Child Agents matching 1:1 with the N Stage-3 category sub-agents."""
    meta_map = inv.get("_meta") if isinstance(inv.get("_meta"), dict) else {}
    raw_text = str(meta_map.get("raw_text") or "")
    eff_upi = qr_upi_meta if isinstance(qr_upi_meta, dict) else (meta_map.get("qr_upi_meta") if isinstance(meta_map.get("qr_upi_meta"), dict) else None)
    base_audit = audit_invoice_math(
        inv,
        raw_text=raw_text,
        truncated=truncated,
        qr_einvoice=qr_einvoice,
        known_client_gstin=known_client_gstin,
        direction_hint=direction_hint,
        known_client_name=known_client_name,
        qr_upi_meta=eff_upi,
    )
    if isinstance(qr_einvoice, dict):
        try:
            qr_cnt = int(float(qr_einvoice.get("ItemCnt") or 0))
            if qr_cnt > 0 and len(inv.get("rows") or []) < qr_cnt:
                base_audit["qr_item_count_mismatch"] = True
        except Exception:
            pass
    meta_ctx = {
        "raw_text": raw_text,
        "truncated": bool(truncated or base_audit.get("truncated")),
        "qr_einvoice": qr_einvoice or {},
        "printed_total_found": meta_map.get("printed_total_found"),
        "base_audit": base_audit,
    }

    target_cats = list(categories) if categories else ["supplier_identity", "line_items", "totals_words"]

    def _exec_child(cat_name: str) -> Dict[str, Any]:
        t0 = time.perf_counter()
        fn = AUDIT_REGISTRY.get(cat_name)
        res = fn(inv, meta_ctx) if fn is not None else _audit_child_generic(cat_name, inv, meta_ctx)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        child_rec = {
            "agentName": f"audit_{cat_name}",
            "category": cat_name,
            "passed": bool(res.get("passed", True)),
            "blocking": list(res.get("blocking") or []),
            "warnings": list(res.get("warnings") or []),
            "metrics": dict(res.get("metrics") or {}),
            "elapsedMs": elapsed_ms,
        }
        if bus is not None and invoice_id:
            bus.publish(
                f"audit_{cat_name}",
                "auditor_coordinator",
                "audit_finding",
                invoice_id,
                {"category": cat_name, "passed": child_rec["passed"], "blockingCount": len(child_rec["blocking"])},
                pass_no=pass_no,
            )
        return child_rec

    futures: Dict[str, Future] = {cat: pool.submit(_exec_child, cat) for cat in target_cats}
    child_results: List[Dict[str, Any]] = []
    for cat in target_cats:
        child_results.append(futures[cat].result())

    if truncated and not base_audit.get("truncated"):
        base_audit["truncated"] = True
        base_audit["html_complete"] = False
        if "OCR output was truncated mid-table before end of invoice." not in (base_audit.get("blocking_issues") or []):
            base_audit.setdefault("blocking_issues", []).append("OCR output was truncated mid-table before end of invoice.")
        base_audit["fully_balanced"] = False

    base_audit["auditAgentCount"] = len(child_results)
    base_audit["categoryAgentCount"] = len(target_cats)
    base_audit["perAgentAudit"] = child_results
    return base_audit, child_results
