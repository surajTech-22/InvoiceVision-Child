#!/usr/bin/env python3
"""Offline Self-Learning Layout, Rule & Vector Memory Engine (SQLite + FTS5 + sqlite-vec).

Gives InvoiceVisionChild v2 persistent long-term learning across invoices without
cloud calls or heavy model fine-tuning:
1. Computes deterministic HTML/text layout fingerprints (`layout_hash`, `header_signature`)
   and pure-Python 384-d L2-normalized feature-hashing embeddings (<2ms on CPU).
2. Stores & indexes learned layout rules (`supplier_layout_rules`) and resolved examples
   (`layout_memory_examples`, FTS5 `layout_examples_fts`, and `sqlite-vec` `layout_examples_vec`
   with pure-Python cosine fallback if `sqlite_vec` is unavailable).
3. Applies learned column aliases, party role anchors, overwide row alignment, and
   tax-inclusive/discount hints BEFORE parsing, and automatically synthesizes new rules
   whenever Text-AI, Vision, or user confirmation fixes a difficult invoice layout.
"""
from __future__ import annotations

import hashlib
import html as html_lib
import json
import math
import os
import re
import sqlite3
import struct
import threading
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import sqlite_vec  # type: ignore
except Exception:
    sqlite_vec = None  # type: ignore

EMBED_DIM = 384

_CLEAN_GSTIN_RE = re.compile(r"[^A-Z0-9]")
_SQLITE_VEC_LOCK = threading.RLock()
_SCHEMA_READY_PATHS: set[str] = set()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _norm_gstin(val: Any) -> str:
    return _CLEAN_GSTIN_RE.sub("", str(val or "").strip().upper())[:15]


def _norm_name(val: Any) -> str:
    txt = str(val or "").upper()
    txt = re.sub(r"^(?:M/S\.?|MESSRS\.?|SRI|SHRI)\s+", "", txt)
    return re.sub(r"[^A-Z0-9]+", "", txt)


def _strip_tags(cell_html: str) -> str:
    txt = re.sub(r"<br\s*/?>", " ", cell_html or "", flags=re.IGNORECASE)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = html_lib.unescape(txt)
    return re.sub(r"\s+", " ", txt).strip()


_ITEM_OR_TAX_HDR_KWS = (
    "sl", "sr", "item", "desc", "particulars", "product", "hsn", "sac",
    "qty", "rate", "mrp", "taxable", "cgst", "sgst", "igst", "gst",
    "amount", "total", "disc", "slab",
)
_META_HDR_MARKERS = (
    "invoice no", "bill no", "dated", "delivery note", "e-way",
    "buyer", "seller", "consignee", "ack no", "irn",
)


def _normalize_header_token(tok: str) -> str:
    s = str(tok or "").lower()
    s = re.sub(r"\bincl[._\s]*(?:of[._\s]*)?tax\b", "incl_tax", s)
    s = s.replace("incl.of", "incl").replace("incl_of", "incl").replace("inclof", "incl")
    n = re.sub(r"[^a-z0-9%]+", "_", s).strip("_")
    n = re.sub(r"_+", "_", n)
    n = re.sub(r"^(?:sr_?n|s_?n|sl_?n|si|sl|sr|sl_no|sr_no|si_no|s_no|slno|srno|sino)$", "sl_no", n)
    n = re.sub(r"^(?:bsn|bsn_no|hsn|hsn_no|hsn_sac|hsnsac|hsn_code|hsn/sac)$", "hsn", n)
    n = re.sub(r"_?(?:rs|inr)$", "", n)
    n = re.sub(r"\bnet_?amount\b", "net_amt", n)
    n = re.sub(r"\bqnty\b", "qty", n)
    n = re.sub(r"\bamnt\b", "amt", n)
    n = re.sub(r"\btaxab\b", "taxable", n)
    n = re.sub(r"^s_utgst", "sgst", n)
    n = re.sub(r"^igst_cgst", "cgst", n)
    return n.strip("_")


_VOLATILE_HASH_MARKERS = {"overwide_rows", "two_col_kv_tot"}


def compute_header_fingerprint(raw_text: str) -> Dict[str, Any]:
    """Extract normalized table header signature, markers, and SHA-1 layout_hash."""
    text = str(raw_text or "")
    table_matches = re.findall(r"<table\b[^>]*>(.*?)</table>", text, flags=re.IGNORECASE | re.DOTALL)
    raw_headers: List[str] = []
    table_sigs: List[str] = []
    primary_item_sigs: List[str] = []
    overwide_table = False

    for tbl in table_matches:
        row_matches = re.findall(r"<tr\b[^>]*>(.*?)</tr>", tbl, flags=re.IGNORECASE | re.DOTALL)
        if not row_matches:
            continue
        first_ths = re.findall(r"<th\b[^>]*>(.*?)</th>", row_matches[0], flags=re.IGNORECASE | re.DOTALL)
        if not first_ths and len(row_matches) > 1:
            first_ths = re.findall(r"<td\b[^>]*>(.*?)</td>", row_matches[0], flags=re.IGNORECASE | re.DOTALL)
        hdrs = [re.sub(r"\s+", " ", _strip_tags(h).lower()).strip() for h in first_ths if _strip_tags(h)]
        if hdrs:
            hdrs_joined = " | ".join(hdrs)
            item_tax_hits = sum(
                1 for kw in _ITEM_OR_TAX_HDR_KWS if re.search(rf"\b{re.escape(kw)}", hdrs_joined)
            )
            has_meta_marker = any(mk in hdrs_joined for mk in _META_HDR_MARKERS)
            has_var_value = any(
                len(h) > 50
                or re.search(
                    r"\b\d{1,2}[-/]\d{1,2}[-/]\d{2,4}\b|\b\d{2}[a-z]{5}\d{4}[a-z0-9]{4}\b|\b\d{6,}\b",
                    h,
                )
                for h in hdrs
            )
            if (has_meta_marker or has_var_value) and item_tax_hits < 2:
                continue
            raw_headers.extend(hdrs)
            norm_h = "|".join(_normalize_header_token(h) for h in hdrs[:18])
            table_sigs.append(norm_h)
            is_primary_item = (
                len(hdrs) >= 5
                and any(k in norm_h for k in ("item", "product", "desc", "particulars", "qty", "pcs", "mrp", "rate", "price"))
                and not ("cgst_2" in norm_h or "particulars|pcs|gross" in norm_h or "taxable_value|cgst" in norm_h)
            )
            if is_primary_item:
                primary_item_sigs.append(norm_h)
            if len(row_matches) >= 2:
                max_tds = max(
                    (len(re.findall(r"<t[dh]\b[^>]*>.*?</t[dh]>", r, flags=re.IGNORECASE | re.DOTALL)) for r in row_matches[1:4]),
                    default=0,
                )
                if len(hdrs) >= 5 and max_tds > len(hdrs):
                    overwide_table = True

    low = text.lower()
    markers: List[str] = []
    for key, pat in (
        ("c_dash_gst", r"\bc\-gst\b|\bs\-gst\b|\bi\-gst\b"),
        ("ci_sut_gst", r"c\s*/\s*i\s*gst|s\s*/\s*ut\s*gst"),
        ("company_gstin", r"company['\u2019]?s\s+gstin"),
        ("party_colon", r"\bparty\s*:"),
        ("discount_allowed", r"less\s*:\s*discount\s*allowed|trade\s*sch\s*disc|pri\.?\s*sch"),
        ("incl_of_tax", r"incl[._\s]*of[._\s]*tax|inclusive\s+of\s+tax|mrp\s*incl"),
        ("marg_erp", r"marg\s*erp|cgst\s*payble|sgst\s*payble"),
        ("component_tax_tbl", r"tax\s*desc\s+tax\s*%\s+taxable|tax\s*type\s+taxable"),
        ("two_col_kv_tot", r"sub\s*total\s*.*\bsgst\b.*\bcgst\b.*\bgrand\s*total\b"),
    ):
        if re.search(pat, low, flags=re.IGNORECASE | re.DOTALL):
            markers.append(key)
    if overwide_table:
        markers.append("overwide_rows")

    # Hash primary line-item header table only (excluding volatile secondary tables / overwide_rows)
    header_signature = " || ".join(table_sigs[:3])
    if markers:
        header_signature = (header_signature + " :: " if header_signature else "") + ",".join(markers)
    if not header_signature:
        lines = [re.sub(r"\s+", " ", ln.strip().lower()) for ln in text.splitlines() if ln.strip()][:8]
        header_signature = " | ".join(lines)[:240]

    stable_markers = [m for m in markers if m not in _VOLATILE_HASH_MARKERS]
    if primary_item_sigs:
        hash_input = primary_item_sigs[0]
        if "incl_of_tax" in stable_markers:
            hash_input += " :: incl_of_tax"
    else:
        hash_input = " || ".join(table_sigs[:1])
        if stable_markers:
            hash_input = (hash_input + " :: " if hash_input else "") + ",".join(stable_markers)
        if not hash_input:
            hash_input = header_signature

    layout_hash = hashlib.sha1(hash_input.encode("utf-8", errors="ignore")).hexdigest()[:16]
    return {
        "layoutHash": layout_hash,
        "headerSignature": header_signature[:600],
        "rawHeaders": raw_headers[:48],
        "markers": markers,
        "overwideTable": overwide_table,
    }


def embed_layout_text(text: str, dim: int = EMBED_DIM) -> List[float]:
    """Compute a fast deterministic L2-normalized signed feature-hashing vector (384-d)."""
    vec = [0.0] * dim
    norm = re.sub(r"\s+", " ", (text or "").lower()).strip()
    if not norm:
        return vec
    tokens = re.findall(r"[a-z0-9%./\-]{2,}", norm)
    features: List[Tuple[str, float]] = []
    for tok in tokens[:160]:
        features.append(("w:" + tok, 2.0))
    for i in range(max(0, len(tokens) - 1)):
        if i >= 120:
            break
        features.append(("b:" + tokens[i] + "_" + tokens[i + 1], 1.5))
    compact = norm[:420]
    for i in range(max(0, len(compact) - 2)):
        tri = compact[i:i + 3]
        if tri.strip():
            features.append(("c:" + tri, 0.5))

    for feat, weight in features:
        digest = hashlib.blake2b(feat.encode("utf-8", errors="ignore"), digest_size=8).digest()
        idx_raw, sign_byte = struct.unpack("<IB", digest[:5])
        idx = idx_raw % dim
        sign = 1.0 if (sign_byte & 1) == 0 else -1.0
        vec[idx] += sign * weight

    norm_sq = sum(v * v for v in vec)
    if norm_sq > 1e-12:
        inv = 1.0 / math.sqrt(norm_sq)
        vec = [v * inv for v in vec]
    return vec


def pack_f32(vec: List[float]) -> bytes:
    if len(vec) != EMBED_DIM:
        padded = (list(vec) + [0.0] * EMBED_DIM)[:EMBED_DIM]
        return struct.pack(f"<{EMBED_DIM}f", *padded)
    return struct.pack(f"<{EMBED_DIM}f", *vec)


def unpack_f32(blob: Optional[bytes]) -> List[float]:
    if not blob or len(blob) != EMBED_DIM * 4:
        return []
    return list(struct.unpack(f"<{EMBED_DIM}f", blob))


def cosine_similarity(a: List[float], b: List[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 1e-12 or nb <= 1e-12:
        return 0.0
    return dot / (na * nb)


def _norm_db_key(db_path: Optional[str]) -> Optional[str]:
    if not db_path:
        return None
    return str(Path(db_path).resolve()).lower()


def _is_schema_ready(db_path: Optional[str]) -> bool:
    key = _norm_db_key(db_path)
    if not key or not db_path:
        return False
    if key not in _SCHEMA_READY_PATHS:
        return False
    p = Path(db_path)
    if not p.is_file() or p.stat().st_size <= 0:
        _SCHEMA_READY_PATHS.discard(key)
        return False
    return True


def ensure_self_learning_schema(
    conn: sqlite3.Connection,
    *,
    db_path: Optional[str] = None,
    load_vec: bool = True,
) -> bool:
    """Create self-learning layout/vector/FTS5 tables safely. Returns True if sqlite-vec loaded."""
    with _SQLITE_VEC_LOCK:
        vec_ready = False
        if load_vec and sqlite_vec is not None:
            try:
                conn.enable_load_extension(True)
                sqlite_vec.load(conn)
                vec_ready = True
            except Exception:
                vec_ready = False
            finally:
                try:
                    conn.enable_load_extension(False)
                except Exception:
                    pass

        if _is_schema_ready(db_path):
            return vec_ready

        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS supplier_layout_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                supplier_gstin TEXT NOT NULL DEFAULT '',
                supplier_name_norm TEXT NOT NULL DEFAULT '',
                layout_hash TEXT NOT NULL DEFAULT '',
                header_signature TEXT NOT NULL DEFAULT '',
                rule_json TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'user_confirmed',
                confidence REAL NOT NULL DEFAULT 0.85,
                hit_count INTEGER NOT NULL DEFAULT 1,
                success_count INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(supplier_gstin, layout_hash)
            );
            CREATE INDEX IF NOT EXISTS idx_slr_hash ON supplier_layout_rules(layout_hash);
            CREATE INDEX IF NOT EXISTS idx_slr_gstin ON supplier_layout_rules(supplier_gstin);

            CREATE TABLE IF NOT EXISTS layout_memory_examples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                supplier_gstin TEXT NOT NULL DEFAULT '',
                supplier_name TEXT NOT NULL DEFAULT '',
                layout_hash TEXT NOT NULL DEFAULT '',
                header_signature TEXT NOT NULL DEFAULT '',
                invoice_number TEXT NOT NULL DEFAULT '',
                ocr_excerpt TEXT NOT NULL DEFAULT '',
                resolved_summary_json TEXT NOT NULL DEFAULT '{}',
                rule_json TEXT NOT NULL DEFAULT '{}',
                embedding BLOB,
                quality_score REAL NOT NULL DEFAULT 1.0,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_lme_hash ON layout_memory_examples(layout_hash);
            CREATE INDEX IF NOT EXISTS idx_lme_gstin ON layout_memory_examples(supplier_gstin);

            CREATE TABLE IF NOT EXISTS learned_region_labels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL DEFAULT 'global',
                supplier_gstin TEXT NOT NULL DEFAULT '',
                agent_name TEXT NOT NULL,
                field_role TEXT NOT NULL DEFAULT '',
                label_text TEXT NOT NULL,
                label_norm TEXT NOT NULL,
                user_hint TEXT NOT NULL DEFAULT '',
                discount_mode TEXT NOT NULL DEFAULT '',
                hit_count INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(scope, supplier_gstin, agent_name, field_role, label_norm)
            );
            CREATE INDEX IF NOT EXISTS idx_learned_region_labels_lookup
                ON learned_region_labels(scope, supplier_gstin, agent_name);
            """
        )
        try:
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS layout_examples_fts USING fts5(
                    example_id UNINDEXED,
                    supplier_gstin,
                    supplier_name,
                    header_signature,
                    ocr_excerpt
                )
                """
            )
        except Exception:
            pass

        if vec_ready:
            try:
                conn.execute(
                    f"CREATE VIRTUAL TABLE IF NOT EXISTS layout_examples_vec USING vec0(embedding float[{EMBED_DIM}])"
                )
            except Exception:
                vec_ready = False
        conn.commit()
        key = _norm_db_key(db_path)
        if key:
            _SCHEMA_READY_PATHS.add(key)
        return vec_ready


def _open_db(db_path: str, *, need_vec: bool = False) -> Optional[Tuple[sqlite3.Connection, bool]]:
    if not db_path:
        return None
    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        with _SQLITE_VEC_LOCK:
            load_vec = need_vec or not _is_schema_ready(str(p))
            vec_ready = ensure_self_learning_schema(conn, db_path=str(p), load_vec=load_vec)
        return conn, vec_ready
    except Exception:
        conn.close()
        raise


def _merge_rules(base: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base or {})
    for k, v in (patch or {}).items():
        if v is None:
            continue
        if k == "columnAliases" and isinstance(v, dict):
            cur = dict(out.get("columnAliases") or {})
            for hk, role in v.items():
                if str(hk).strip() and str(role).strip():
                    cur[str(hk).strip().lower()] = str(role).strip()
            out["columnAliases"] = cur
        elif k == "partyRoleHints" and isinstance(v, dict):
            cur = dict(out.get("partyRoleHints") or {})
            for pk in ("sellerAnchors", "buyerAnchors"):
                vals = list(dict.fromkeys([*(cur.get(pk) or []), *(v.get(pk) or [])]))
                if vals:
                    cur[pk] = vals[:8]
            out["partyRoleHints"] = cur
        elif k == "taxInclusive" and isinstance(v, bool):
            if v or bool(patch.get("taxBasisConfirmed")) or not bool(out.get("taxBasisConfirmed")) or k not in out:
                out[k] = v
        elif isinstance(v, bool):
            if v or k not in out:
                out[k] = v
        elif isinstance(v, dict):
            cur_d = dict(out.get(k) or {}) if isinstance(out.get(k), dict) else {}
            cur_d.update(v)
            out[k] = cur_d
        elif str(v).strip():
            out[k] = v
    return out


_CANONICAL_AGENT_MAP: Dict[str, str] = {
    "supplier_identity": "supplier_identity",
    "buyer_direction": "buyer_direction",
    "buyer_identity": "buyer_direction",
    "invoice_header": "invoice_header",
    "line_items": "line_items",
    "item_table": "line_items",
    "hsn_classification": "hsn_classification",
    "tax_summary_slab": "tax_summary_slab",
    "discount_charges": "discount_charges",
    "discount_roundoff": "discount_charges",
    "round_off": "round_off",
    "roundoff": "round_off",
    "rounding": "round_off",
    "totals_words": "totals_words",
    "footer_grand_total": "totals_words",
    "qr_authority": "qr_authority",
    "qr_cross_check": "qr_authority",
    "einvoice_irn": "qr_authority",
    "einvoice_details": "qr_authority",
    "einvoice": "qr_authority",
}

_LABEL_ABBREV_EXPANSIONS: Dict[str, str] = {
    "sch": "scheme",
    "disc": "discount",
    "dis": "discount",
    "amt": "amount",
    "amnt": "amount",
    "qty": "quantity",
    "val": "value",
    "tot": "total",
    "inv": "invoice",
    "no": "number",
    "num": "number",
    "desc": "description",
    "ro": "roundoff",
    "rnd": "round",
    "cn": "creditnote",
    "cr": "credit",
    "spc": "special",
    "spl": "special",
    "specl": "special",
    "addl": "additional",
}

_NOISE_REGION_NORMS = {
    "total", "amt", "amount", "value", "val", "inr", "rs", "rupees", "ps", "paise",
    "na", "nil", "none", "page", "date", "code", "sl", "sr", "sno", "slno",
    "sino", "srno", "serialno", "serialnumber", "itemno", "lineno",
}


def canonical_agent_name(agent_name: str) -> str:
    low = str(agent_name or "").strip().lower()
    return _CANONICAL_AGENT_MAP.get(low, low)


def normalize_region_label(label: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(label or "").lower())


def label_has_percent_semantics(label: str) -> bool:
    raw = str(label or "")
    low = raw.lower()
    return "%" in raw or bool(re.search(r"\b(?:pct|percent|percentage)\b", low))


def canonical_label_signature(label: str) -> str:
    raw = str(label or "").strip()
    if not raw:
        return ""
    is_pct = label_has_percent_semantics(raw)
    cleaned = raw.lower()
    cleaned = re.sub(r"\(\s*(?:inr|rs\.?|₹|%)\s*\)", " ", cleaned)
    cleaned = re.sub(r"\b(?:inr|rs\.?)\b", " ", cleaned)
    cleaned = re.sub(r"[^a-z0-9]+", " ", cleaned).strip()
    tokens = cleaned.split()
    expanded = [_LABEL_ABBREV_EXPANSIONS.get(tok, tok) for tok in tokens]
    # Merge adjacent multi-token concepts canonically
    joined = "_".join(expanded)
    joined = joined.replace("round_off", "roundoff").replace("credit_note", "creditnote").replace("sub_total", "subtotal")
    if is_pct and joined:
        joined += "_pct"
    return joined


def is_noise_region_label(label: str) -> bool:
    raw = str(label or "").strip()
    if raw.count("/") >= 2:
        return True
    # Reject truncated/OCR-garbled fragments with unbalanced parentheses/brackets
    # (e.g. "Net Payable Amt(", "s(PayMlode") or stray single-letter prefix before "("
    if raw.count("(") != raw.count(")") or raw.count("[") != raw.count("]"):
        return True
    if re.match(r"^[a-z]\s*\(", raw):
        return True
    low = re.sub(r"\s+", " ", raw.lower())
    if any(
        p in low
        for p in (
            "discount / scheme",
            "credit note / round",
            "grand total / net payable",
            "read only",
            "return json",
            "invoice region",
            "paymode",
            "pay mode",
            "paymlode",
        )
    ):
        return True
    norm = normalize_region_label(raw)
    if len(norm) < 3:
        return True
    if re.fullmatch(r"\d+", norm):
        return True
    return norm in _NOISE_REGION_NORMS


def find_canonical_label_owner(label_text: str) -> Optional[str]:
    """Return built-in canonical agent owner for standard invoice labels, or None if custom/unassigned."""
    raw = str(label_text or "").strip()
    if not raw or is_noise_region_label(raw):
        return None
    low = re.sub(r"\s+", " ", raw.lower())
    sig = canonical_label_signature(raw)
    norm = normalize_region_label(raw)

    # 1. e-Invoice QR / IRN / Ack metadata
    if re.search(r"\b(?:irn|ack\.?\s*(?:no|date|dt)|acknowledgement(?:\s+(?:no|date))?|e-?invoice)\b", low):
        return "qr_authority"

    # 2. Grand Total / Net Payable / Words (always check before generic totals)
    if any(
        p in low
        for p in (
            "net payable",
            "net amount payable",
            "net amt payable",
            "grand total",
            "invoice total",
            "net invoice amount",
            "amount in words",
            "amount chargeable",
            "receivable amt",
            "collectable amount",
            "bill total",
        )
    ) or sig.startswith(("net_payable", "net_amount_payable", "grand_total", "invoice_total")):
        return "totals_words"

    # 3. HSN / GST rate % columns
    if re.search(r"\b(?:hsn|sac)\b", low) and "summary" not in low:
        return "hsn_classification"
    if re.search(r"\b(?:gst|cgst|sgst|utgst|igst)\b", low) and label_has_percent_semantics(raw):
        return "hsn_classification"
    if re.fullmatch(r"(?:gst|cgst|sgst|utgst|igst)\s*rate", low):
        return "hsn_classification"

    # 4. Tax Summary & Slab Tax fields
    if any(
        p in low
        for p in (
            "taxable amt",
            "taxable value",
            "assessable value",
            "total tax",
            "tax summary",
            "hsn summary",
            "gst amt",
            "gst amount",
            "tax amount",
            "output cgst",
            "output sgst",
            "output igst",
        )
    ) or re.search(r"\b(?:cgst|sgst|utgst|igst|cess)\b", low) or sig in ("gst", "taxable_amount", "taxable_value"):
        return "tax_summary_slab"

    # 5a. Round-Off (separate from Discounts & Scheme)
    if any(p in low for p in ("round off", "round-off", "rounding")) or norm in ("roundoff", "rounding"):
        return "round_off"

    # 5b. Discounts, Schemes, Credit Note
    if any(
        p in low
        for p in (
            "discount",
            "credit note",
            "cr note",
            "rebate",
            "scheme",
        )
    ) or bool(re.search(r"\b(?:disc|sch|cd)\b", re.sub(r"[^a-z0-9]+", " ", low))):
        return "discount_charges"

    # 6. Line items table columns / gross subtotal
    if any(
        p in low
        for p in (
            "material value",
            "gross amt",
            "gross amount",
            "gross value",
            "sub total",
            "subtotal",
            "item description",
            "description of goods",
            "product name",
            "particulars",
            "sl no",
            "sr no",
        )
    ) or bool(re.search(r"\b(?:qty|quantity|rate|mrp)\b", low)):
        return "line_items"

    # 7. Invoice header metadata
    if any(
        p in low
        for p in (
            "invoice no",
            "inv no",
            "bill no",
            "invoice date",
            "bill date",
            "place of supply",
            "order no",
            "e-way bill",
        )
    ) or re.fullmatch(r"(?:dated|so\s*no|so\s*date)", low):
        return "invoice_header"

    # 8. Buyer / Seller identity
    if any(p in low for p in ("bill to", "billed to", "ship to", "shipped to", "buyer", "consignee")) or re.fullmatch(r"party\s*:?", low):
        return "buyer_direction"
    if any(p in low for p in ("seller", "sold by", "supplier")) or re.fullmatch(r"from\s*:?", low):
        return "supplier_identity"

    return None


def check_label_ownership_conflict(
    label_text: str,
    target_agent: str,
    *,
    db_path: str = "",
    supplier_gstin: str = "",
    genuine_agents: Optional[set[str]] = None,
) -> Tuple[bool, str, str]:
    """Check whether a candidate label is already owned by another agent (canonical or learned DB)."""
    raw = str(label_text or "").strip()
    norm = normalize_region_label(raw)
    if is_noise_region_label(raw):
        return True, "", "noise_label"

    canon_target = canonical_agent_name(target_agent)
    sig = canonical_label_signature(raw)
    canon_owner = find_canonical_label_owner(raw)
    if canon_owner and canon_owner != canon_target:
        if genuine_agents and canon_owner in genuine_agents:
            return True, canon_owner, "genuine_peer_owner_conflict"
        return True, canon_owner, "canonical_owner_conflict"

    if db_path and Path(db_path).is_file():
        opened = _open_db(db_path)
        if opened:
            conn, _ = opened
            try:
                sg = _norm_gstin(supplier_gstin)
                rows = conn.execute(
                    """
                    SELECT agent_name, label_text, label_norm, scope, supplier_gstin
                    FROM learned_region_labels
                    WHERE (scope = 'supplier' AND supplier_gstin = ?)
                       OR (scope = 'global' AND supplier_gstin = '')
                    ORDER BY CASE WHEN scope = 'supplier' THEN 0 ELSE 1 END, hit_count DESC
                    """,
                    (sg,),
                ).fetchall()
                for row in rows:
                    owner_ag = canonical_agent_name(str(row["agent_name"] or ""))
                    if not owner_ag or owner_ag == canon_target:
                        continue
                    if str(row["label_norm"] or "") == norm or (
                        sig and canonical_label_signature(str(row["label_text"] or "")) == sig
                    ):
                        return True, owner_ag, "learned_db_owner_conflict"
            except Exception:
                pass
            finally:
                conn.close()

    return False, "", ""


def load_learned_region_labels(db_path: str, supplier_gstin: str = "") -> List[Dict[str, Any]]:
    """Load supplier-specific (priority) + global learned label names from SQLite."""
    if not db_path or not Path(db_path).is_file():
        return []
    opened = _open_db(db_path)
    if not opened:
        return []
    conn, _ = opened
    try:
        sg = _norm_gstin(supplier_gstin)
        rows = conn.execute(
            """
            SELECT scope, supplier_gstin, agent_name, field_role, label_text, label_norm,
                   user_hint, discount_mode, hit_count, updated_at
            FROM learned_region_labels
            WHERE (scope = 'supplier' AND supplier_gstin = ? AND supplier_gstin <> '')
               OR (scope = 'global' AND supplier_gstin = '')
            ORDER BY CASE WHEN scope = 'supplier' THEN 0 ELSE 1 END, hit_count DESC, updated_at DESC
            """,
            (sg,),
        ).fetchall()
        out: List[Dict[str, Any]] = []
        seen: set[Tuple[str, str, str]] = set()
        for r in rows:
            ag = canonical_agent_name(str(r["agent_name"] or ""))
            role = str(r["field_role"] or "").strip().lower()
            lnorm = str(r["label_norm"] or "").strip().lower()
            ltxt = str(r["label_text"] or "").strip()
            if not ag or not lnorm or not ltxt:
                continue
            key = (ag, role, lnorm)
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "scope": str(r["scope"] or "global"),
                "supplierGstin": str(r["supplier_gstin"] or ""),
                "agentName": ag,
                "fieldRole": role,
                "labelText": ltxt,
                "labelNorm": lnorm,
                "canonicalSig": canonical_label_signature(ltxt),
                "hasPercent": label_has_percent_semantics(ltxt),
                "userHint": str(r["user_hint"] or ""),
                "discountMode": str(r["discount_mode"] or ""),
                "hitCount": int(r["hit_count"] or 1),
            })
        return out
    except Exception:
        return []
    finally:
        conn.close()


def commit_learned_region_labels(
    db_path: str,
    labels: List[Dict[str, Any]],
    *,
    supplier_gstin: str = "",
    client_gstin: str = "",
) -> Dict[str, Any]:
    """Persist verified learned label names into BOTH supplier scope (if valid) AND global scope.

    MUST only be called after explicit user confirmation (never on box drawing or region re-OCR).
    """
    if not db_path:
        return {"ok": False, "committedCount": 0, "skippedConflicts": [], "reason": "no_db_path"}
    if not labels:
        return {"ok": True, "committedCount": 0, "skippedConflicts": []}

    sg = _norm_gstin(supplier_gstin)
    cg = _norm_gstin(client_gstin)
    if cg and sg == cg:
        sg = ""
    if len(sg) != 15:
        sg = ""

    opened = _open_db(db_path)
    if not opened:
        return {"ok": False, "committedCount": 0, "skippedConflicts": [], "reason": "open_failed"}
    conn, _ = opened
    now = _utc_now()
    committed_rows = 0
    committed_labels = 0
    skipped: List[Dict[str, Any]] = []
    try:
        for item in labels:
            if not isinstance(item, dict):
                continue
            l_txt = str(item.get("labelText") or "").strip()
            raw_ag = str(item.get("agentName") or "").strip()
            if not l_txt or not raw_ag:
                continue
            ag = canonical_agent_name(raw_ag)
            l_norm = str(item.get("labelNorm") or "").strip().lower() or normalize_region_label(l_txt)
            if is_noise_region_label(l_txt) or len(l_norm) < 3:
                continue

            # Guard against ownership conflicts before touching DB
            canon_owner = find_canonical_label_owner(l_txt)
            if canon_owner and canon_owner != ag:
                skipped.append({
                    "labelText": l_txt,
                    "requestedAgent": ag,
                    "ownerAgent": canon_owner,
                    "reason": "canonical_owner_conflict",
                })
                continue

            f_role = str(item.get("fieldRole") or "").strip().lower()
            u_hint = str(item.get("userHint") or "").strip()
            d_mode = str(item.get("discountMode") or "").strip()

            sig = canonical_label_signature(l_txt)
            existing_rows = conn.execute(
                """
                SELECT agent_name, label_text, label_norm FROM learned_region_labels
                WHERE (scope = 'supplier' AND supplier_gstin = ?)
                   OR (scope = 'global' AND supplier_gstin = '')
                """,
                (sg,),
            ).fetchall()
            db_conflict_owner = ""
            for ex in existing_rows:
                ex_ag = canonical_agent_name(str(ex["agent_name"] or ""))
                if ex_ag and ex_ag != ag and (
                    str(ex["label_norm"] or "") == l_norm
                    or (sig and canonical_label_signature(str(ex["label_text"] or "")) == sig)
                ):
                    db_conflict_owner = ex_ag
                    break
            if db_conflict_owner:
                skipped.append({
                    "labelText": l_txt,
                    "requestedAgent": ag,
                    "ownerAgent": db_conflict_owner,
                    "reason": "learned_db_owner_conflict",
                })
                continue

            scopes_to_write = [("global", "")]
            if sg:
                scopes_to_write.insert(0, ("supplier", sg))

            for sc, sc_gstin in scopes_to_write:
                conn.execute(
                    """
                    INSERT INTO learned_region_labels (
                        scope, supplier_gstin, agent_name, field_role, label_text,
                        label_norm, user_hint, discount_mode, hit_count, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    ON CONFLICT(scope, supplier_gstin, agent_name, field_role, label_norm) DO UPDATE SET
                        label_text = excluded.label_text,
                        user_hint = CASE WHEN excluded.user_hint <> '' THEN excluded.user_hint ELSE learned_region_labels.user_hint END,
                        discount_mode = CASE WHEN excluded.discount_mode <> '' THEN excluded.discount_mode ELSE learned_region_labels.discount_mode END,
                        hit_count = learned_region_labels.hit_count + 1,
                        updated_at = excluded.updated_at
                    """,
                    (sc, sc_gstin, ag, f_role, l_txt, l_norm, u_hint, d_mode, now, now),
                )
                committed_rows += 1
            committed_labels += 1
        conn.commit()
        return {
            "ok": True,
            "committedCount": committed_labels,
            "rowsWritten": committed_rows,
            "supplierGstin": sg,
            "skippedConflicts": skipped,
        }
    finally:
        conn.close()


def retrieve_similar_layout_examples(
    db_path: str,
    raw_text: str,
    supplier_gstin: str = "",
    client_gstin: str = "",
    top_k: int = 3,
) -> List[Dict[str, Any]]:
    """Retrieve closest historical invoice layouts using sqlite-vec + FTS5/cosine fallback."""
    if not db_path or not Path(db_path).exists():
        return []
    opened = _open_db(db_path, need_vec=True)
    if not opened:
        return []
    conn, vec_ready = opened
    try:
        fp = compute_header_fingerprint(raw_text)
        q_text = f"{_norm_gstin(supplier_gstin)} {fp['headerSignature']} {' '.join(fp['rawHeaders'][:24])}"
        q_vec = embed_layout_text(q_text)
        cg = _norm_gstin(client_gstin)
        sg = _norm_gstin(supplier_gstin)
        results: List[Tuple[float, sqlite3.Row]] = []

        if vec_ready:
            try:
                with _SQLITE_VEC_LOCK:
                    knn_rows = conn.execute(
                        """
                        SELECT e.*, v.distance
                        FROM layout_examples_vec v
                        JOIN layout_memory_examples e ON e.id = v.rowid
                        WHERE v.embedding MATCH ? AND k = ?
                        ORDER BY v.distance ASC
                        """,
                        (pack_f32(q_vec), max(1, int(top_k) * 2)),
                    ).fetchall()
                for row in knn_rows:
                    if cg and _norm_gstin(row["supplier_gstin"]) == cg:
                        continue
                    dist = float(row["distance"]) if row["distance"] is not None else 1.0
                    sim = max(0.0, 1.0 - 0.5 * dist * dist)
                    if sg and _norm_gstin(row["supplier_gstin"]) == sg:
                        sim = min(1.0, sim + 0.12)
                    if row["layout_hash"] == fp["layoutHash"]:
                        sim = min(1.0, sim + 0.15)
                    results.append((sim, row))
            except Exception:
                results = []

        if not results:
            cand_rows = conn.execute(
                "SELECT * FROM layout_memory_examples ORDER BY id DESC LIMIT 120"
            ).fetchall()
            for row in cand_rows:
                if cg and _norm_gstin(row["supplier_gstin"]) == cg:
                    continue
                r_vec = unpack_f32(row["embedding"])
                if not r_vec:
                    r_vec = embed_layout_text(f"{row['supplier_gstin']} {row['header_signature']}")
                sim = cosine_similarity(q_vec, r_vec)
                if sg and _norm_gstin(row["supplier_gstin"]) == sg:
                    sim = min(1.0, sim + 0.12)
                if row["layout_hash"] == fp["layoutHash"]:
                    sim = min(1.0, sim + 0.15)
                results.append((sim, row))

        results.sort(key=lambda item: item[0], reverse=True)
        out: List[Dict[str, Any]] = []
        seen_hashes = set()
        for sim, row in results:
            key = (row["supplier_gstin"], row["layout_hash"], row["invoice_number"])
            if key in seen_hashes:
                continue
            seen_hashes.add(key)
            try:
                summary = json.loads(row["resolved_summary_json"] or "{}")
            except Exception:
                summary = {}
            try:
                rule = json.loads(row["rule_json"] or "{}")
            except Exception:
                rule = {}
            out.append({
                "id": int(row["id"]),
                "similarity": round(float(sim), 3),
                "supplierGstin": row["supplier_gstin"],
                "supplierName": row["supplier_name"],
                "layoutHash": row["layout_hash"],
                "headerSignature": row["header_signature"],
                "invoiceNumber": row["invoice_number"],
                "ocrExcerpt": row["ocr_excerpt"],
                "resolvedSummary": summary,
                "rule": rule,
            })
            if len(out) >= top_k:
                break
        return out
    finally:
        conn.close()


def lookup_layout_rules(
    db_path: str,
    raw_text: str,
    supplier_gstin: str = "",
    supplier_name: str = "",
    client_gstin: str = "",
    confirmed_only: bool = False,
) -> Dict[str, Any]:
    """Look up learned layout rules + corrections to guide parsing before extraction."""
    fp = compute_header_fingerprint(raw_text)
    empty = {
        "matched": False,
        "matchType": "none",
        "layoutHash": fp["layoutHash"],
        "headerSignature": fp["headerSignature"],
        "rules": {},
        "recentCorrections": [],
        "similarExamples": [],
    }
    if not db_path or not Path(db_path).exists():
        return empty
    only_confirmed = bool(confirmed_only) or (os.environ.get("AAH_IVC_CONFIRMED_RULES_ONLY", "") == "1")
    src_clause = " AND source = 'user_confirmed'" if only_confirmed else ""

    opened = _open_db(db_path)
    if not opened:
        return empty
    conn, _ = opened
    try:
        sg = _norm_gstin(supplier_gstin)
        cg = _norm_gstin(client_gstin)
        if cg and sg == cg:
            sg = ""
        sname = _norm_name(supplier_name)
        lhash = fp["layoutHash"]

        matched_row = None
        match_type = "none"

        # 1. Exact (supplier_gstin, layout_hash)
        if sg:
            matched_row = conn.execute(
                f"SELECT * FROM supplier_layout_rules WHERE supplier_gstin = ? AND layout_hash = ?{src_clause} ORDER BY CASE WHEN source = 'user_confirmed' THEN 0 ELSE 1 END, updated_at DESC LIMIT 1",
                (sg, lhash),
            ).fetchone()
            if matched_row is not None:
                match_type = "supplier_and_layout"

        # 1.5. Fuzzy Jaccard layout match for same supplier (handles minor OCR column-header noise)
        if matched_row is None and sg and fp.get("headerSignature"):
            def _sig_tokens(sig_s: str) -> set[str]:
                head_part = str(sig_s or "").split(" :: ")[0]
                return {t for t in re.split(r"[|_/\s]+", head_part.lower()) if t}

            cur_toks = _sig_tokens(fp["headerSignature"])
            if cur_toks:
                sup_rows = conn.execute(
                    f"SELECT * FROM supplier_layout_rules WHERE supplier_gstin = ?{src_clause} ORDER BY CASE WHEN source = 'user_confirmed' THEN 0 ELSE 1 END, success_count DESC, updated_at DESC LIMIT 20",
                    (sg,),
                ).fetchall()
                best_key = (0.0, -1, -1, "")
                for srow in sup_rows:
                    row_toks = _sig_tokens(str(srow["header_signature"] or ""))
                    if not row_toks:
                        continue
                    jacc = len(cur_toks & row_toks) / max(1, len(cur_toks | row_toks))
                    if jacc >= 0.65:
                        cand_k = (
                            round(jacc, 4),
                            1 if str(srow["source"] or "") == "user_confirmed" else 0,
                            int(srow["success_count"] or 0),
                            str(srow["updated_at"] or ""),
                        )
                        if cand_k > best_key:
                            best_key = cand_k
                            matched_row = srow
                            match_type = "supplier_fuzzy_layout"

        # 2. Exact layout_hash template across suppliers (e.g. TallyPrime / Marg ERP shared template)
        if matched_row is None and lhash:
            rows = conn.execute(
                f"SELECT * FROM supplier_layout_rules WHERE layout_hash = ?{src_clause} ORDER BY CASE WHEN source = 'user_confirmed' THEN 0 ELSE 1 END, success_count DESC, updated_at DESC LIMIT 5",
                (lhash,),
            ).fetchall()
            for row in rows:
                if cg and _norm_gstin(row["supplier_gstin"]) == cg:
                    continue
                matched_row = row
                match_type = "template_layout_hash"
                break

        # 3. Same supplier latest rule (prefer user_confirmed rules)
        if matched_row is None and sg:
            matched_row = conn.execute(
                f"SELECT * FROM supplier_layout_rules WHERE supplier_gstin = ?{src_clause} ORDER BY CASE WHEN source = 'user_confirmed' THEN 0 ELSE 1 END, success_count DESC, updated_at DESC LIMIT 1",
                (sg,),
            ).fetchone()
            if matched_row is not None:
                match_type = "supplier_gstin"

        # 4. Same supplier by normalized name (when GSTIN OCR missed)
        if matched_row is None and sname:
            matched_row = conn.execute(
                f"SELECT * FROM supplier_layout_rules WHERE supplier_name_norm = ?{src_clause} ORDER BY CASE WHEN source = 'user_confirmed' THEN 0 ELSE 1 END, success_count DESC, updated_at DESC LIMIT 1",
                (sname,),
            ).fetchone()
            if matched_row is not None and (not cg or _norm_gstin(matched_row["supplier_gstin"]) != cg):
                match_type = "supplier_name"
            else:
                matched_row = None

        rules: Dict[str, Any] = {}
        if matched_row is not None:
            try:
                rules = json.loads(matched_row["rule_json"] or "{}")
            except Exception:
                rules = {}
            if (
                rules.get("taxInclusive") is True
                and not bool(rules.get("taxBasisConfirmed"))
                and "incl_of_tax" not in fp["markers"]
            ):
                rules.pop("taxInclusive", None)
            try:
                conn.execute(
                    "UPDATE supplier_layout_rules SET hit_count = hit_count + 1 WHERE id = ?",
                    (matched_row["id"],),
                )
                conn.commit()
            except Exception:
                pass

        # FTS5 fallback retrieval when vector similarity returned no exemplars
        if not empty["similarExamples"] and (sg or fp.get("headerSignature")):
            try:
                fts_terms: List[str] = []
                if sg:
                    fts_terms.append(sg)
                for tok in re.findall(r"[A-Za-z0-9]{3,}", str(fp.get("headerSignature") or ""))[:6]:
                    fts_terms.append(tok)
                if fts_terms:
                    q_fts = " OR ".join(f'"{t}"' for t in fts_terms[:7])
                    fts_rows = conn.execute(
                        """
                        SELECT e.id, e.supplier_gstin, e.supplier_name, e.layout_hash,
                               e.header_signature, e.invoice_number, e.ocr_excerpt,
                               e.resolved_summary_json, e.rule_json
                        FROM layout_examples_fts f
                        JOIN layout_memory_examples e ON e.id = f.example_id
                        WHERE layout_examples_fts MATCH ?
                        ORDER BY bm25(layout_examples_fts) ASC
                        LIMIT 3
                        """,
                        (q_fts,),
                    ).fetchall()
                    for fr in fts_rows:
                        try:
                            s_obj = json.loads(fr["resolved_summary_json"] or "{}")
                        except Exception:
                            s_obj = {}
                        try:
                            r_obj = json.loads(fr["rule_json"] or "{}")
                        except Exception:
                            r_obj = {}
                        empty["similarExamples"].append({
                            "id": int(fr["id"]),
                            "similarity": 0.75,
                            "supplierGstin": fr["supplier_gstin"],
                            "supplierName": fr["supplier_name"],
                            "layoutHash": fr["layout_hash"],
                            "headerSignature": fr["header_signature"],
                            "invoiceNumber": fr["invoice_number"],
                            "ocrExcerpt": fr["ocr_excerpt"],
                            "resolvedSummary": s_obj,
                            "rule": r_obj,
                            "retrieval": "fts5",
                        })
            except Exception:
                pass

        # Attach recent supplier_corrections (support live `(gstin, invoice_number, field_diffs_json, learned_utc)` and legacy schema)
        corrections: List[Dict[str, Any]] = []
        if sg:
            try:
                cols = {
                    str(col[1]).lower()
                    for col in conn.execute("PRAGMA table_info(supplier_corrections)").fetchall()
                }
                if "gstin" in cols and "field_diffs_json" in cols:
                    c_rows = conn.execute(
                        """
                        SELECT invoice_number, field_diffs_json, learned_utc
                        FROM supplier_corrections
                        WHERE gstin = ?
                        ORDER BY id DESC LIMIT 10
                        """,
                        (sg,),
                    ).fetchall()
                    _SKIP_META_KEYS = {
                        "originalOcrName", "verifiedName", "changedFields",
                        "direction", "recognitionMode", "lineCount", "invoiceTotal", "taxableTotal",
                    }
                    for r in c_rows:
                        try:
                            diffs = json.loads(str(r["field_diffs_json"] or "{}"))
                        except Exception:
                            diffs = {}
                        if isinstance(diffs, dict):
                            if "originalOcrName" in diffs and "verifiedName" in diffs:
                                o_n = str(diffs.get("originalOcrName") or "").strip()
                                v_n = str(diffs.get("verifiedName") or "").strip()
                                if v_n and o_n != v_n:
                                    corrections.append({"field": "seller.name", "from": o_n, "to": v_n})
                            # Read nested C# MobileSupplierMemoryStore `changedFields` map first
                            cf = diffs.get("changedFields")
                            if isinstance(cf, dict):
                                for fk, fv in cf.items():
                                    if isinstance(fv, dict) and ("from" in fv or "to" in fv or "verified" in fv):
                                        corrections.append({
                                            "field": str(fk),
                                            "from": str(fv.get("from", fv.get("original", ""))),
                                            "to": str(fv.get("to", fv.get("verified", ""))),
                                        })
                                    elif fv is not None and str(fv).strip():
                                        corrections.append({"field": str(fk), "from": "", "to": str(fv).strip()})
                            # Also read any flat top-level {field: {from, to}} entries
                            for fk, fv in diffs.items():
                                if fk in _SKIP_META_KEYS:
                                    continue
                                if isinstance(fv, dict) and ("from" in fv or "to" in fv or "verified" in fv):
                                    corrections.append({
                                        "field": str(fk),
                                        "from": str(fv.get("from", fv.get("original", ""))),
                                        "to": str(fv.get("to", fv.get("verified", ""))),
                                    })
                                elif isinstance(fv, str) and fv.strip():
                                    corrections.append({"field": str(fk), "from": "", "to": fv.strip()})
                elif "supplier_gstin" in cols and "field_name" in cols:
                    c_rows = conn.execute(
                        """
                        SELECT field_name, original_value, corrected_value, created_at
                        FROM supplier_corrections
                        WHERE supplier_gstin = ?
                        ORDER BY id DESC LIMIT 10
                        """,
                        (sg,),
                    ).fetchall()
                    corrections = [
                        {
                            "field": str(r["field_name"]),
                            "from": str(r["original_value"]),
                            "to": str(r["corrected_value"]),
                        }
                        for r in c_rows
                    ]
            except Exception:
                corrections = []

    except Exception:
        return empty
    finally:
        conn.close()

    try:
        learned_labels = load_learned_region_labels(db_path, supplier_gstin=sg)
        similar = [] if only_confirmed else retrieve_similar_layout_examples(db_path, raw_text, sg, cg, top_k=2)

        # If no direct rule matched, borrow safe generic rules from high-similarity (>=0.82) layout exemplar
        if not only_confirmed and not rules and similar and float(similar[0].get("similarity") or 0.0) >= 0.82:
            top_rule = dict(similar[0].get("rule") or {})
            safe_rule: Dict[str, Any] = {}
            for safe_key in ("columnAliases", "partyRoleHints", "discountMode", "summaryTableMode", "rightAlignOverwideRows"):
                if safe_key in top_rule:
                    safe_rule[safe_key] = top_rule[safe_key]
            if safe_rule:
                rules = safe_rule
                match_type = "vector_similar_layout"

        if learned_labels:
            rules = dict(rules or {})
            rules["learnedRegionLabels"] = learned_labels
            col_aliases = dict(rules.get("columnAliases") or {})
            _role_to_col = {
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
            for lbl in learned_labels:
                l_txt = str(lbl.get("labelText") or "").strip().lower()
                f_role = _role_to_col.get(str(lbl.get("fieldRole") or "").strip().lower(), "")
                if not f_role and canonical_agent_name(str(lbl.get("agentName") or "")) == "discount_charges":
                    if not label_has_percent_semantics(l_txt) and not any(
                        k in normalize_region_label(l_txt) for k in ("roundoff", "rounding", "creditnote", "crnote")
                    ):
                        f_role = "disc"
                if l_txt and f_role and l_txt not in col_aliases:
                    col_aliases[l_txt] = f_role
            if col_aliases:
                rules["columnAliases"] = col_aliases
            if match_type == "none":
                match_type = "global_learned_labels"

        return {
            "matched": bool(rules),
            "matchType": match_type,
            "layoutHash": lhash,
            "headerSignature": fp["headerSignature"],
            "rules": rules,
            "recentCorrections": corrections,
            "similarExamples": similar,
        }
    except Exception:
        return empty


def save_layout_rule(
    db_path: str,
    raw_text: str,
    supplier_gstin: str,
    supplier_name: str,
    rule_dict: Dict[str, Any],
    *,
    source: str = "user_confirmed",
    invoice_number: str = "",
    resolved_summary: Optional[Dict[str, Any]] = None,
    client_gstin: str = "",
    quality_score: float = 1.0,
) -> Dict[str, Any]:
    """Persist or merge a layout rule and index an embedding + FTS5 exemplar."""
    if not db_path:
        return {"saved": False, "reason": "no_db_path"}
    sg = _norm_gstin(supplier_gstin)
    cg = _norm_gstin(client_gstin)
    if cg and sg == cg:
        return {"saved": False, "reason": "client_gstin_guard"}

    fp = compute_header_fingerprint(raw_text)
    lhash = fp["layoutHash"]
    hsig = fp["headerSignature"]
    sname_norm = _norm_name(supplier_name)
    now = _utc_now()

    with ExitStack() as stack:
        stack.enter_context(_SQLITE_VEC_LOCK)
        opened = _open_db(db_path, need_vec=True)
        if not opened:
            return {"saved": False, "reason": "open_failed"}
        conn, vec_ready = opened
        stack.callback(conn.close)
        saved_rule = False
        if rule_dict:
            existing = conn.execute(
                "SELECT id, rule_json FROM supplier_layout_rules WHERE supplier_gstin = ? AND layout_hash = ? LIMIT 1",
                (sg, lhash),
            ).fetchone()
            if existing is not None:
                try:
                    prev = json.loads(existing["rule_json"] or "{}")
                except Exception:
                    prev = {}
                merged = _merge_rules(prev, rule_dict)
                conn.execute(
                    """
                    UPDATE supplier_layout_rules
                    SET supplier_name_norm = COALESCE(NULLIF(?, ''), supplier_name_norm),
                        header_signature = ?,
                        rule_json = ?,
                        source = ?,
                        confidence = MAX(confidence, ?),
                        success_count = success_count + 1,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (sname_norm, hsig, json.dumps(merged, ensure_ascii=False), source, float(quality_score), now, existing["id"]),
                )
            else:
                merged = dict(rule_dict)
                conn.execute(
                    """
                    INSERT INTO supplier_layout_rules (
                        supplier_gstin, supplier_name_norm, layout_hash, header_signature,
                        rule_json, source, confidence, hit_count, success_count, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, 1, ?, ?)
                    """,
                    (sg, sname_norm, lhash, hsig, json.dumps(merged, ensure_ascii=False), source, float(quality_score), now, now),
                )
            saved_rule = True

        excerpt = re.sub(r"\s+", " ", (raw_text or "").strip())[:1400]
        embed_input = f"{sg} {hsig} {' '.join(fp['rawHeaders'][:24])}"
        vec = embed_layout_text(embed_input)
        vec_blob = pack_f32(vec)
        summary_json = json.dumps(resolved_summary or {}, ensure_ascii=False)
        rule_json_str = json.dumps(rule_dict or {}, ensure_ascii=False)

        # Deduplicate same (supplier_gstin, layout_hash, invoice_number)
        if invoice_number:
            old_ids = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM layout_memory_examples WHERE supplier_gstin = ? AND layout_hash = ? AND invoice_number = ?",
                    (sg, lhash, invoice_number.strip()),
                ).fetchall()
            ]
            for oid in old_ids:
                conn.execute("DELETE FROM layout_memory_examples WHERE id = ?", (oid,))
                if vec_ready:
                    try:
                        conn.execute("DELETE FROM layout_examples_vec WHERE rowid = ?", (oid,))
                    except Exception:
                        pass
                try:
                    conn.execute("DELETE FROM layout_examples_fts WHERE example_id = ?", (oid,))
                except Exception:
                    pass

        cur = conn.execute(
            """
            INSERT INTO layout_memory_examples (
                supplier_gstin, supplier_name, layout_hash, header_signature, invoice_number,
                ocr_excerpt, resolved_summary_json, rule_json, embedding, quality_score, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (sg, str(supplier_name or "").strip(), lhash, hsig, str(invoice_number or "").strip(), excerpt, summary_json, rule_json_str, sqlite3.Binary(vec_blob), float(quality_score), now),
        )
        ex_id = int(cur.lastrowid)
        try:
            conn.execute(
                "INSERT INTO layout_examples_fts (example_id, supplier_gstin, supplier_name, header_signature, ocr_excerpt) VALUES (?, ?, ?, ?, ?)",
                (ex_id, sg, str(supplier_name or "").strip(), hsig, excerpt),
            )
        except Exception:
            pass
        if vec_ready:
            try:
                conn.execute(
                    "INSERT INTO layout_examples_vec (rowid, embedding) VALUES (?, ?)",
                    (ex_id, vec_blob),
                )
            except Exception:
                pass

        # Cap per-(supplier, layout) exemplars to 5 most recent
        stale = conn.execute(
            """
            SELECT id FROM layout_memory_examples
            WHERE supplier_gstin = ? AND layout_hash = ?
            ORDER BY id DESC LIMIT -1 OFFSET 5
            """,
            (sg, lhash),
        ).fetchall()
        for sr in stale:
            sid = int(sr["id"])
            conn.execute("DELETE FROM layout_memory_examples WHERE id = ?", (sid,))
            if vec_ready:
                try:
                    conn.execute("DELETE FROM layout_examples_vec WHERE rowid = ?", (sid,))
                except Exception:
                    pass
            try:
                conn.execute("DELETE FROM layout_examples_fts WHERE example_id = ?", (sid,))
            except Exception:
                pass

        conn.commit()
        return {"saved": True, "savedRule": saved_rule, "layoutHash": lhash, "exampleId": ex_id}


def synthesize_and_save_layout_rule(
    db_path: str,
    raw_text: str,
    base_canon: Optional[Dict[str, Any]],
    resolved_canon: Dict[str, Any],
    *,
    source: str = "ai_self_learned",
    client_gstin: str = "",
) -> Dict[str, Any]:
    """Derive reusable layout rules from a resolved invoice and persist to SQLite."""
    if not db_path or not isinstance(resolved_canon, dict):
        return {"saved": False, "reason": "invalid_input"}

    audit = resolved_canon.get("_audit") or {}
    if not audit.get("fully_balanced"):
        return {"saved": False, "reason": "not_fully_balanced"}

    cg = _norm_gstin(client_gstin)
    s_gstin = _norm_gstin((resolved_canon.get("seller") or {}).get("gstin"))
    b_gstin = _norm_gstin((resolved_canon.get("buyer") or {}).get("gstin"))
    if cg and s_gstin == cg and b_gstin and b_gstin != cg:
        opposite_gstin = b_gstin
        opposite_name = str((resolved_canon.get("buyer") or {}).get("name") or "").strip()
        direction = "Sales"
    else:
        opposite_gstin = s_gstin
        opposite_name = str((resolved_canon.get("seller") or {}).get("name") or "").strip()
        direction = "Purchase"

    if cg and opposite_gstin == cg:
        return {"saved": False, "reason": "client_gstin_guard"}

    fp = compute_header_fingerprint(raw_text)
    rule: Dict[str, Any] = {}
    aliases: Dict[str, str] = {}
    for hdr in fp["rawHeaders"]:
        hl = hdr.lower().strip()
        if re.search(r"c\s*/\s*i\s*gst", hl):
            aliases[hl] = "half_gstrate" if ("%" in hl or "rate" in hl) else "cgst"
        elif re.search(r"s\s*/\s*ut\s*gst", hl):
            aliases[hl] = "half_gstrate" if ("%" in hl or "rate" in hl) else "sgst"
        elif hl in ("dis%", "dis %") and "disc_pct" not in aliases.values():
            aliases[hl] = "disc_pct"
    meta_resolved = resolved_canon.get("_meta") if isinstance(resolved_canon.get("_meta"), dict) else {}
    # Automatically learn any column aliases mathematically proven during table parsing
    # (e.g. an unrecognized pre-tax scheme/discount column or companion % column) — zero hardcoding!
    discovered_aliases = meta_resolved.get("_discoveredColumnAliases")
    if isinstance(discovered_aliases, dict):
        for dk, dv in discovered_aliases.items():
            dkl = str(dk or "").strip().lower()
            dvl = str(dv or "").strip()
            if dkl and dvl and not is_noise_region_label(dkl) and dkl not in aliases:
                aliases[dkl] = dvl
    if aliases:
        rule["columnAliases"] = aliases

    if fp.get("overwideTable"):
        rule["rightAlignOverwideRows"] = True

    # Detect party anchor swap repair
    if isinstance(base_canon, dict):
        base_s = _norm_gstin((base_canon.get("seller") or {}).get("gstin"))
        if base_s == cg and s_gstin != cg:
            low = (raw_text or "").lower()
            hints: Dict[str, List[str]] = {}
            if re.search(r"company['\u2019]?s\s+gstin", low):
                hints["sellerAnchors"] = ["company's gstin", "company’s gstin"]
            if re.search(r"\bparty\s*:", low):
                hints["buyerAnchors"] = ["party :", "party:"]
            if hints:
                rule["partyRoleHints"] = hints

    rows = resolved_canon.get("rows") or []
    inv_total = float(resolved_canon.get("invoiceTotal") or 0.0)
    is_confirmed_incl = (
        str(resolved_canon.get("taxBasis") or "").strip().lower() == "inclusive"
        or bool(meta_resolved.get("_explicit_table_is_incl") or meta_resolved.get("explicit_table_is_incl"))
    )
    rule["taxInclusive"] = bool(is_confirmed_incl)
    rule["taxBasisConfirmed"] = (source == "user_confirmed")

    cg_tot_s = float(resolved_canon.get("cgstTotal") or 0.0)
    sg_tot_s = float(resolved_canon.get("sgstTotal") or 0.0)
    ig_tot_s = float(resolved_canon.get("igstTotal") or 0.0)
    if ig_tot_s > 0.0 and cg_tot_s == 0.0 and sg_tot_s == 0.0:
        rule["expectedTaxType"] = "IGST"
    elif cg_tot_s > 0.0 or sg_tot_s > 0.0:
        rule["expectedTaxType"] = "CGST_SGST"

    inv_no_s = str(resolved_canon.get("invoiceNumber") or "").strip()
    if inv_no_s:
        m_pref = re.match(r"^([A-Za-z0-9]+?[A-Za-z]|[A-Za-z]+)", inv_no_s)
        pref_s = m_pref.group(1) if m_pref else ""
        rule["invoiceNumberPattern"] = {
            "prefix": pref_s,
            "minLen": max(2, len(inv_no_s) - 2),
            "maxLen": len(inv_no_s) + 2,
            "hasDot": "." in inv_no_s,
            "hasSlash": "/" in inv_no_s,
            "sample": inv_no_s,
        }

    if float(resolved_canon.get("creditNoteTotal") or 0.0) > 0:
        rule["discountMode"] = "pre_tax_footer"
    elif float(resolved_canon.get("discountTotal") or 0.0) > 0:
        dm_res = str(resolved_canon.get("discountMode") or "PreTax").strip()
        rule["discountMode"] = "PostTax" if dm_res.lower() == "posttax" else "PreTax"

    rule["preferredDirection"] = direction
    summary = {
        "invoiceNumber": resolved_canon.get("invoiceNumber", ""),
        "sellerGstin": s_gstin,
        "buyerGstin": b_gstin,
        "taxableTotal": round(float(resolved_canon.get("taxableTotal") or 0.0), 2),
        "cgstTotal": round(float(resolved_canon.get("cgstTotal") or 0.0), 2),
        "sgstTotal": round(float(resolved_canon.get("sgstTotal") or 0.0), 2),
        "igstTotal": round(float(resolved_canon.get("igstTotal") or 0.0), 2),
        "invoiceTotal": round(inv_total, 2),
        "rowCount": len(rows),
    }

    return save_layout_rule(
        db_path=db_path,
        raw_text=raw_text,
        supplier_gstin=opposite_gstin,
        supplier_name=opposite_name,
        rule_dict=rule,
        source=source,
        invoice_number=str(resolved_canon.get("invoiceNumber") or ""),
        resolved_summary=summary,
        client_gstin=cg,
        quality_score=1.0,
    )
