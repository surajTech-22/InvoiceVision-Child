#!/usr/bin/env python3
"""Offline 1-shot self-learning SQLite supplier memory for InvoiceVisionChild v2.

Stores verified supplier identities, OCR name aliases, preferred Purchase/Sales
direction & Accounting/Item invoice mode, HSN->GST rate mappings, and compact
few-shot examples keyed by 15-character Indian GSTIN (with fuzzy alias fallback).
Pure stdlib (sqlite3) - zero external dependencies, fast (<10ms) CPU lookup.
"""
from __future__ import annotations

import argparse
import datetime
import difflib
import json
import re
import sqlite3
import sys
import threading
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from gst_math import audit_invoice_math, is_valid_gstin  # noqa: E402

VALID_GST_RATES = (0.0, 0.1, 0.25, 1.0, 1.5, 3.0, 5.0, 6.0, 7.5, 12.0, 18.0, 28.0, 40.0)


def normalize_gstin(gstin: str | None) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", gstin or "").upper()


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_name_tokens(name: str) -> str:
    cleaned = re.sub(r"[^A-Z0-9\s]", " ", (name or "").upper())
    cleaned = re.sub(
        r"^(?:REGISTERED\s+NAME|SUPPLIER\s+NAME|SELLER\s+NAME|PARTY\s+NAME|NAME\s+OF\s+SUPPLIER|COMPANY\s+NAME)\s+",
        "",
        re.sub(r"\s+", " ", cleaned).strip(),
    )
    return re.sub(r"\s+", " ", cleaned).strip()


_GENERIC_TRADE_WORDS = {
    "MARKETING", "ENTERPRISES", "TRADERS", "TRADING", "AGENCIES",
    "PRIVATE", "LIMITED", "PVT", "LTD", "CO", "COMPANY", "INDIA",
    "STORES", "DISTRIBUTORS", "CORPORATION", "INDUSTRIES", "PRODUCTS",
    "SOLUTIONS", "SERVICES", "AND",
}


def _distinctive_name_tokens(name: str) -> str:
    tokens = [t for t in _norm_name_tokens(name).split() if t not in _GENERIC_TRADE_WORDS]
    return " ".join(tokens)


def _norm_hsn(hsn: str) -> str:
    digits = re.sub(r"\D", "", hsn or "")
    return digits[:8] if len(digits) >= 4 else ""


def _is_valid_gst_rate(rate: float) -> bool:
    return any(abs(rate - r) <= 0.01 for r in VALID_GST_RATES)


_MEMORY_SCHEMA_LOCK = threading.RLock()
_MEMORY_SCHEMA_READY: set[str] = set()


def _connect(db_path: str) -> sqlite3.Connection:
    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=15000;")
    return conn


@contextmanager
def _connect_tx(db_path: str) -> Iterator[sqlite3.Connection]:
    """Open a WAL SQLite connection, manage transaction commit/rollback, and always close handle."""
    with closing(_connect(db_path)) as conn:
        with conn:
            yield conn


def ensure_memory_db(db_path: str) -> None:
    if not db_path:
        return
    key = str(Path(db_path).resolve()).lower()
    with _MEMORY_SCHEMA_LOCK:
        p = Path(db_path)
        if key in _MEMORY_SCHEMA_READY and p.is_file() and p.stat().st_size > 0:
            return
        _MEMORY_SCHEMA_READY.discard(key)
        with _connect_tx(db_path) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS supplier_profiles (
                    gstin TEXT PRIMARY KEY,
                    canonical_name TEXT NOT NULL DEFAULT '',
                    aliases_json TEXT NOT NULL DEFAULT '[]',
                    preferred_direction TEXT NOT NULL DEFAULT '',
                    preferred_recognition_mode TEXT NOT NULL DEFAULT '',
                    tax_inclusive_hint INTEGER NOT NULL DEFAULT 0,
                    confirmed_count INTEGER NOT NULL DEFAULT 0,
                    last_confirmed_utc TEXT NOT NULL DEFAULT '',
                    best_example_json TEXT NOT NULL DEFAULT '{}',
                    seller_address TEXT NOT NULL DEFAULT '',
                    seller_pan TEXT NOT NULL DEFAULT '',
                    tax_basis TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS supplier_hsn_rates (
                    gstin TEXT NOT NULL,
                    hsn_code TEXT NOT NULL,
                    gst_rate REAL NOT NULL,
                    sample_description TEXT NOT NULL DEFAULT '',
                    hit_count INTEGER NOT NULL DEFAULT 1,
                    updated_utc TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (gstin, hsn_code)
                );
                CREATE TABLE IF NOT EXISTS supplier_corrections (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    gstin TEXT NOT NULL,
                    invoice_number TEXT NOT NULL DEFAULT '',
                    field_diffs_json TEXT NOT NULL DEFAULT '{}',
                    learned_utc TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS agent_memory (
                    agent_name TEXT NOT NULL,
                    gstin TEXT NOT NULL,
                    rules_json TEXT NOT NULL DEFAULT '{}',
                    hit_count INTEGER NOT NULL DEFAULT 1,
                    updated_utc TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (agent_name, gstin)
                );
                """
            )
            try:
                for col_def in (
                    "ALTER TABLE supplier_profiles ADD COLUMN seller_address TEXT NOT NULL DEFAULT ''",
                    "ALTER TABLE supplier_profiles ADD COLUMN seller_pan TEXT NOT NULL DEFAULT ''",
                    "ALTER TABLE supplier_profiles ADD COLUMN tax_basis TEXT NOT NULL DEFAULT ''",
                ):
                    try:
                        conn.execute(col_def)
                    except Exception:
                        pass
                conn.commit()
            except Exception:
                pass
            try:
                from ai_self_learning import ensure_self_learning_schema

                ensure_self_learning_schema(conn, db_path=db_path, load_vec=True)
            except Exception:
                pass
            try:
                from field_table_memory import ensure_field_table_schema

                ensure_field_table_schema(conn)
            except Exception:
                pass
            try:
                from logo_matcher import ensure_logo_schema

                ensure_logo_schema(conn)
            except Exception:
                pass
        _MEMORY_SCHEMA_READY.add(key)


def load_agent_memory(db_path: str, agent_name: str, gstin: str) -> Dict[str, Any]:
    g = normalize_gstin(gstin)
    if not db_path or not agent_name or not g or not Path(db_path).is_file():
        return {}
    ensure_memory_db(db_path)
    with _connect_tx(db_path) as conn:
        row = conn.execute(
            "SELECT rules_json FROM agent_memory WHERE agent_name = ? AND gstin = ?",
            (agent_name, g),
        ).fetchone()
    if row is None:
        return {}
    try:
        obj = json.loads(row["rules_json"] or "{}")
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def load_all_agent_memories(db_path: str, gstin: str) -> Dict[str, Dict[str, Any]]:
    g = normalize_gstin(gstin)
    if not db_path or not g or not Path(db_path).is_file():
        return {}
    ensure_memory_db(db_path)
    out: Dict[str, Dict[str, Any]] = {}
    with _connect_tx(db_path) as conn:
        rows = conn.execute(
            "SELECT agent_name, rules_json, hit_count FROM agent_memory WHERE gstin = ?",
            (g,),
        ).fetchall()
    for r in rows:
        try:
            obj = json.loads(r["rules_json"] or "{}")
            if isinstance(obj, dict):
                obj["_hitCount"] = int(r["hit_count"] or 1)
                out[str(r["agent_name"])] = obj
        except Exception:
            pass
    return out


def save_agent_memory(db_path: str, agent_name: str, gstin: str, rules: Dict[str, Any]) -> bool:
    g = normalize_gstin(gstin)
    if not db_path or not agent_name or not is_valid_gstin(g) or not rules:
        return False
    ensure_memory_db(db_path)
    now = _utc_now()
    clean_rules = {k: v for k, v in rules.items() if not str(k).startswith("_") and v is not None}
    if not clean_rules:
        return False
    with _connect_tx(db_path) as conn:
        existing = conn.execute(
            "SELECT rules_json, hit_count FROM agent_memory WHERE agent_name = ? AND gstin = ?",
            (agent_name, g),
        ).fetchone()
        merged: Dict[str, Any] = {}
        hits = 1
        if existing is not None:
            try:
                old = json.loads(existing["rules_json"] or "{}")
                if isinstance(old, dict):
                    merged.update(old)
            except Exception:
                pass
            hits = int(existing["hit_count"] or 1) + 1
        merged.update(clean_rules)
        conn.execute(
            """
            INSERT INTO agent_memory (agent_name, gstin, rules_json, hit_count, updated_utc)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(agent_name, gstin) DO UPDATE SET
                rules_json = excluded.rules_json,
                hit_count = excluded.hit_count,
                updated_utc = excluded.updated_utc
            """,
            (agent_name, g, json.dumps(merged, ensure_ascii=False), hits, now),
        )
        conn.commit()
    return True


def _load_hsn_map(conn: sqlite3.Connection, gstin: str) -> Dict[str, float]:
    rows = conn.execute(
        "SELECT hsn_code, gst_rate FROM supplier_hsn_rates WHERE gstin = ? ORDER BY hit_count DESC, updated_utc DESC",
        (gstin,),
    ).fetchall()
    return {str(r["hsn_code"]): float(r["gst_rate"]) for r in rows}


def _row_to_profile(conn: sqlite3.Connection, row: sqlite3.Row) -> Dict[str, Any]:
    try:
        aliases = json.loads(row["aliases_json"] or "[]")
        if not isinstance(aliases, list):
            aliases = []
    except Exception:
        aliases = []
    try:
        best_example = json.loads(row["best_example_json"] or "{}")
        if not isinstance(best_example, dict):
            best_example = {}
    except Exception:
        best_example = {}
    gstin = str(row["gstin"])
    keys = row.keys() if hasattr(row, "keys") else ()
    return {
        "gstin": gstin,
        "canonicalName": str(row["canonical_name"] or ""),
        "aliases": [str(a) for a in aliases if str(a).strip()],
        "preferredDirection": str(row["preferred_direction"] or ""),
        "preferredRecognitionMode": str(row["preferred_recognition_mode"] or ""),
        "taxInclusiveHint": bool(row["tax_inclusive_hint"]),
        "confirmedCount": int(row["confirmed_count"] or 0),
        "lastConfirmedUtc": str(row["last_confirmed_utc"] or ""),
        "bestExample": best_example,
        "sellerAddress": str(row["seller_address"] or "") if "seller_address" in keys else "",
        "sellerPan": str(row["seller_pan"] or "") if "seller_pan" in keys else "",
        "taxBasis": str(row["tax_basis"] or "") if "tax_basis" in keys else "",
        "hsnRates": _load_hsn_map(conn, gstin),
    }


def _collect_memory_suppliers(conn: sqlite3.Connection, client_norm: str = "") -> Dict[str, Dict[str, Any]]:
    """Aggregate saved suppliers across supplier_profiles, supplier_layout_rules, and agent_memory."""
    out: Dict[str, Dict[str, Any]] = {}
    try:
        for row in conn.execute("SELECT gstin, canonical_name, aliases_json, confirmed_count FROM supplier_profiles").fetchall():
            g = normalize_gstin(row["gstin"])
            if not is_valid_gstin(g) or (client_norm and g == client_norm):
                continue
            cname = re.sub(r"\s+", " ", str(row["canonical_name"] or "").strip())
            aliases: List[str] = []
            try:
                aliases = [str(a).strip() for a in json.loads(row["aliases_json"] or "[]") if str(a).strip()]
            except Exception:
                pass
            if cname and cname not in aliases:
                aliases.insert(0, cname)
            out[g] = {
                "gstin": g,
                "canonicalName": cname,
                "aliases": aliases,
                "confirmedCount": int(row["confirmed_count"] or 0),
                "score": int(row["confirmed_count"] or 1) * 10 + (5 if cname else 0),
            }
    except Exception:
        pass
    try:
        for row in conn.execute("SELECT gstin, rules_json, hit_count FROM agent_memory WHERE agent_name = 'supplier_identity'").fetchall():
            g = normalize_gstin(row["gstin"])
            if not is_valid_gstin(g) or (client_norm and g == client_norm):
                continue
            try:
                rj = json.loads(row["rules_json"] or "{}")
            except Exception:
                rj = {}
            sname = re.sub(r"\s+", " ", str(rj.get("sellerName") or "").strip())
            if g not in out:
                out[g] = {"gstin": g, "canonicalName": sname, "aliases": ([sname] if sname else []), "score": int(row["hit_count"] or 1)}
            else:
                if not out[g]["canonicalName"] and sname:
                    out[g]["canonicalName"] = sname
                if sname and sname not in out[g]["aliases"]:
                    out[g]["aliases"].append(sname)
    except Exception:
        pass
    return out


def resolve_gstin_from_memory(
    db_path: str,
    raw_gstin: str = "",
    candidate_name: str = "",
    client_gstin: str = "",
) -> Tuple[str, str, str]:
    """Resolve valid (gstin, canonical_name, reason) via exact GSTIN, <=2-char OCR typo match, or saved supplier name."""
    if not db_path or not Path(db_path).is_file():
        return "", "", ""
    ensure_memory_db(db_path)
    g_raw = normalize_gstin(raw_gstin)
    client_norm = normalize_gstin(client_gstin)
    if client_norm and g_raw == client_norm:
        return "", "", "client_gstin_excluded"

    with _connect_tx(db_path) as conn:
        suppliers = _collect_memory_suppliers(conn, client_norm=client_norm)
        if not suppliers:
            return "", "", ""

        # 1. Exact valid GSTIN match
        if is_valid_gstin(g_raw) and g_raw in suppliers:
            info = suppliers[g_raw]
            return g_raw, str(info.get("canonicalName") or ""), "exact_gstin"

        cand_tok = _norm_name_tokens(candidate_name)
        cand_dist = _distinctive_name_tokens(candidate_name)

        def _strip_corp_suffixes(s: str) -> str:
            toks = [t for t in _norm_name_tokens(s).split() if t not in ("PVT", "PRIVATE", "LTD", "LIMITED", "LLP", "CO")]
            return " ".join(toks)

        cand_corp = _strip_corp_suffixes(candidate_name)

        # 2. Fuzzy 15-char OCR typo match (<= 2 differing characters against saved valid GSTINs)
        if len(g_raw) == 15 and sum(1 for ch in g_raw[2:7] if ch.isalpha()) >= 2:
            best_fuzzy: Optional[Tuple[int, float, int, float, Dict[str, Any]]] = None
            for sg, info in suppliers.items():
                diff_cnt = sum(1 for a, b in zip(g_raw, sg) if a != b)
                if diff_cnt > 2:
                    continue
                name_sim = 1.0
                if len(cand_tok) >= 4:
                    aliases_list = info["aliases"] or [info["canonicalName"]]
                    name_sim = max(
                        (
                            max(
                                difflib.SequenceMatcher(None, cand_tok, _norm_name_tokens(a)).ratio(),
                                difflib.SequenceMatcher(None, cand_corp, _strip_corp_suffixes(a)).ratio()
                                if (len(cand_corp) >= 4 and len(_strip_corp_suffixes(a)) >= 4)
                                else 0.0,
                            )
                            for a in aliases_list
                        ),
                        default=0.0,
                    )
                    if name_sim < 0.55:
                        # Allow unique high-confidence <=2-char typo match (e.g. 29AAPCA9197E1ZZ -> 29AAFCA9197E1Z9)
                        # even when OCR mangled the printed supplier name (e.g. "P4 LTD"), provided no other
                        # saved supplier is within <= 3 chars of g_raw.
                        other_near = any(
                            og != sg and sum(1 for a, b in zip(g_raw, og) if a != b) <= 3
                            for og in suppliers.keys()
                        )
                        if not (int(info.get("confirmedCount") or 0) >= 5 and not other_near):
                            continue
                key_t = (-diff_cnt, round(name_sim, 3), int(info.get("confirmedCount") or 0), info["score"])
                if best_fuzzy is None or key_t > best_fuzzy[:4]:
                    best_fuzzy = (-diff_cnt, round(name_sim, 3), int(info.get("confirmedCount") or 0), info["score"], info)
            if best_fuzzy is not None:
                info = best_fuzzy[4]
                return info["gstin"], str(info.get("canonicalName") or ""), "fuzzy_gstin_memory"

        # 3. Strong supplier name -> saved GSTIN lookup when GSTIN was blank/corrupted
        if len(cand_tok) >= 4 and not is_valid_gstin(g_raw):
            hits: List[Tuple[float, Dict[str, Any]]] = []
            for sg, info in suppliers.items():
                best_n = 0.0
                for n in (info["aliases"] or [info["canonicalName"]]):
                    nn = _norm_name_tokens(n)
                    if len(nn) < 4:
                        continue
                    sc = difflib.SequenceMatcher(None, cand_tok, nn).ratio()
                    nn_corp = _strip_corp_suffixes(n)
                    if len(cand_corp) >= 4 and len(nn_corp) >= 4:
                        sc = max(sc, difflib.SequenceMatcher(None, cand_corp, nn_corp).ratio())
                    nn_d = _distinctive_name_tokens(n)
                    if len(cand_dist) >= 3 and len(nn_d) >= 3:
                        d_sc = difflib.SequenceMatcher(None, cand_dist, nn_d).ratio()
                        if d_sc < 0.85:
                            continue
                    if sc > best_n:
                        best_n = sc
                if best_n >= 0.85:
                    hits.append((best_n, info))
            if hits:
                hits.sort(
                    key=lambda x: (round(x[0], 3), int(x[1].get("confirmedCount") or 0), x[1]["score"]),
                    reverse=True,
                )
                # Only resolve unambiguously if single match, confirmedCount dominates (>=5x), or top score dominates
                if (
                    len(hits) == 1
                    or int(hits[0][1].get("confirmedCount") or 0) >= 5 * max(1, int(hits[1][1].get("confirmedCount") or 0))
                    or (hits[0][0] - hits[1][0] >= 0.05)
                    or hits[0][0] >= 0.94
                ):
                    info = hits[0][1]
                    return info["gstin"], str(info.get("canonicalName") or ""), "name_to_gstin_memory"
    return "", "", ""


def lookup_supplier_profile(db_path: str, seller_gstin: str, seller_name: str = "", client_gstin: str = "") -> Optional[Dict[str, Any]]:
    if not db_path or not Path(db_path).is_file():
        return None
    ensure_memory_db(db_path)
    norm_gstin = normalize_gstin(seller_gstin)
    client_norm = normalize_gstin(client_gstin)
    if client_norm and norm_gstin == client_norm:
        return None
    with _connect_tx(db_path) as conn:
        if is_valid_gstin(norm_gstin):
            row = conn.execute(
                "SELECT * FROM supplier_profiles WHERE gstin = ?",
                (norm_gstin,),
            ).fetchone()
            return _row_to_profile(conn, row) if row is not None else None

        target_name = _norm_name_tokens(seller_name)
        target_distinct = _distinctive_name_tokens(seller_name)
        if len(target_name) < 4:
            return None

        best_row = None
        best_score = 0.0
        for cand in conn.execute("SELECT * FROM supplier_profiles").fetchall():
            if client_norm and normalize_gstin(cand["gstin"]) == client_norm:
                continue
            names = [str(cand["canonical_name"] or "")]
            try:
                names.extend(str(a) for a in json.loads(cand["aliases_json"] or "[]"))
            except Exception:
                pass
            for n in names:
                nn = _norm_name_tokens(n)
                if len(nn) < 4:
                    continue
                score = difflib.SequenceMatcher(None, target_name, nn).ratio()
                nn_distinct = _distinctive_name_tokens(n)
                if len(target_distinct) >= 3 and len(nn_distinct) >= 3:
                    d_score = difflib.SequenceMatcher(None, target_distinct, nn_distinct).ratio()
                    if d_score < 0.88:
                        continue
                if score > best_score:
                    best_score = score
                    best_row = cand
        if best_row is not None and best_score >= 0.88:
            return _row_to_profile(conn, best_row)
    return None


def record_supplier_learning(
    db_path: str,
    gstin: str,
    canonical_name: str,
    original_ocr_name: str = "",
    preferred_direction: str = "",
    preferred_recognition_mode: str = "",
    tax_inclusive_hint: bool = False,
    hsn_rates: Optional[List[Dict[str, Any]]] = None,
    example_canonical: Optional[Dict[str, Any]] = None,
    invoice_number: str = "",
    field_diffs: Optional[Dict[str, Any]] = None,
    client_gstin: str = "",
    seller_address: str = "",
    seller_pan: str = "",
    tax_basis: str = "",
) -> Dict[str, Any]:
    if not db_path:
        return {"saved": False, "reason": "No memoryDbPath provided."}
    norm_gstin = normalize_gstin(gstin)
    client_norm = normalize_gstin(client_gstin)
    if client_norm and norm_gstin == client_norm:
        return {"saved": False, "reason": "Skipped: client's own GSTIN cannot be saved as a supplier profile."}
    if not is_valid_gstin(norm_gstin):
        return {"saved": False, "reason": f"Valid 15-char GSTIN required (got '{gstin}')."}

    ensure_memory_db(db_path)
    now = _utc_now()
    clean_canon = re.sub(r"\s+", " ", (canonical_name or "").strip())
    clean_orig = re.sub(r"\s+", " ", (original_ocr_name or "").strip())
    clean_addr = re.sub(r"\s+", " ", (seller_address or "").strip())
    clean_pan = re.sub(r"[^A-Z0-9]", "", (seller_pan or "").upper())
    clean_basis = (tax_basis or "").strip()
    if isinstance(example_canonical, dict) and example_canonical:
        ex_seller = example_canonical.get("seller") if isinstance(example_canonical.get("seller"), dict) else {}
        if not clean_addr and ex_seller.get("address"):
            clean_addr = re.sub(r"\s+", " ", str(ex_seller.get("address") or "").strip())
        if not clean_pan and ex_seller.get("pan"):
            clean_pan = re.sub(r"[^A-Z0-9]", "", str(ex_seller.get("pan") or "").upper())
        if not clean_basis and example_canonical.get("taxBasis"):
            clean_basis = str(example_canonical.get("taxBasis") or "").strip()

    with _connect_tx(db_path) as conn:
        existing = conn.execute("SELECT * FROM supplier_profiles WHERE gstin = ?", (norm_gstin,)).fetchone()
        aliases: List[str] = []
        prev_count = 0
        prev_dir = ""
        prev_mode = ""
        prev_incl = 0
        prev_addr = ""
        prev_pan = ""
        prev_basis = ""
        prev_example: Dict[str, Any] = {}
        if existing is not None:
            ex_keys = existing.keys() if hasattr(existing, "keys") else ()
            prev_count = int(existing["confirmed_count"] or 0)
            prev_dir = str(existing["preferred_direction"] or "")
            prev_mode = str(existing["preferred_recognition_mode"] or "")
            prev_incl = int(existing["tax_inclusive_hint"] or 0)
            prev_addr = str(existing["seller_address"] or "") if "seller_address" in ex_keys else ""
            prev_pan = str(existing["seller_pan"] or "") if "seller_pan" in ex_keys else ""
            prev_basis = str(existing["tax_basis"] or "") if "tax_basis" in ex_keys else ""
            if not clean_canon:
                clean_canon = str(existing["canonical_name"] or "")
            try:
                aliases = [str(a) for a in json.loads(existing["aliases_json"] or "[]") if str(a).strip()]
            except Exception:
                aliases = []
            try:
                prev_example = json.loads(existing["best_example_json"] or "{}")
            except Exception:
                prev_example = {}

        for candidate_alias in (clean_orig, clean_canon):
            if candidate_alias and not any(a.casefold() == candidate_alias.casefold() for a in aliases):
                aliases.append(candidate_alias)
        aliases = aliases[-20:]

        final_dir = preferred_direction.strip() or prev_dir
        final_mode = preferred_recognition_mode.strip() or prev_mode
        if clean_basis.lower() == "exclusive":
            final_incl = 0
        elif clean_basis.lower() == "inclusive":
            final_incl = 1
        elif tax_inclusive_hint:
            final_incl = 1
        elif prev_basis.lower() == "inclusive" and prev_incl:
            final_incl = 1
        else:
            final_incl = 0
        final_addr = clean_addr or prev_addr
        final_pan = clean_pan if len(clean_pan) == 10 else (prev_pan or norm_gstin[2:12])
        final_basis = clean_basis or prev_basis

        compact_example = prev_example
        if isinstance(example_canonical, dict) and example_canonical:
            sample_rows = []
            for r in (example_canonical.get("rows") or [])[:3]:
                sample_rows.append(
                    {
                        "description": str(r.get("description") or "")[:60],
                        "hsnSac": str(r.get("hsnSac") or ""),
                        "taxable": round(float(r.get("taxable") or 0.0), 2),
                        "gstRate": round(float(r.get("gstRate") or 0.0), 2),
                        "cgst": round(float(r.get("cgst") or 0.0), 2),
                        "sgst": round(float(r.get("sgst") or 0.0), 2),
                        "igst": round(float(r.get("igst") or 0.0), 2),
                    }
                )
            compact_example = {
                "invoiceNumber": str(example_canonical.get("invoiceNumber") or invoice_number),
                "taxableTotal": round(float(example_canonical.get("taxableTotal") or 0.0), 2),
                "invoiceTotal": round(float(example_canonical.get("invoiceTotal") or 0.0), 2),
                "rows": sample_rows,
            }

        conn.execute(
            """
            INSERT INTO supplier_profiles(
                gstin, canonical_name, aliases_json, preferred_direction,
                preferred_recognition_mode, tax_inclusive_hint, confirmed_count,
                last_confirmed_utc, best_example_json, seller_address, seller_pan, tax_basis
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(gstin) DO UPDATE SET
                canonical_name = excluded.canonical_name,
                aliases_json = excluded.aliases_json,
                preferred_direction = excluded.preferred_direction,
                preferred_recognition_mode = excluded.preferred_recognition_mode,
                tax_inclusive_hint = excluded.tax_inclusive_hint,
                confirmed_count = excluded.confirmed_count,
                last_confirmed_utc = excluded.last_confirmed_utc,
                best_example_json = excluded.best_example_json,
                seller_address = excluded.seller_address,
                seller_pan = excluded.seller_pan,
                tax_basis = excluded.tax_basis
            """,
            (
                norm_gstin,
                clean_canon,
                json.dumps(aliases, ensure_ascii=False),
                final_dir,
                final_mode,
                final_incl,
                prev_count + 1,
                now,
                json.dumps(compact_example, ensure_ascii=False),
                final_addr,
                final_pan,
                final_basis,
            ),
        )

        learned_hsn = 0
        for item in hsn_rates or []:
            hsn = _norm_hsn(str(item.get("hsnSac") or item.get("hsn") or ""))
            try:
                rate = float(item.get("gstRate") or item.get("rate") or 0.0)
            except Exception:
                continue
            if not hsn or not _is_valid_gst_rate(rate):
                continue
            desc = str(item.get("description") or "")[:80]
            conn.execute(
                """
                INSERT INTO supplier_hsn_rates(gstin, hsn_code, gst_rate, sample_description, hit_count, updated_utc)
                VALUES (?, ?, ?, ?, 1, ?)
                ON CONFLICT(gstin, hsn_code) DO UPDATE SET
                    gst_rate = excluded.gst_rate,
                    sample_description = CASE WHEN excluded.sample_description <> '' THEN excluded.sample_description ELSE supplier_hsn_rates.sample_description END,
                    hit_count = supplier_hsn_rates.hit_count + 1,
                    updated_utc = excluded.updated_utc
                """,
                (norm_gstin, hsn, rate, desc, now),
            )
            learned_hsn += 1

        if field_diffs or invoice_number:
            conn.execute(
                "INSERT INTO supplier_corrections(gstin, invoice_number, field_diffs_json, learned_utc) VALUES (?, ?, ?, ?)",
                (norm_gstin, str(invoice_number or ""), json.dumps(field_diffs or {}, ensure_ascii=False), now),
            )
        conn.commit()
    return {
        "saved": True,
        "gstin": norm_gstin,
        "canonicalName": clean_canon,
        "confirmedCount": prev_count + 1,
        "learnedHsnCount": learned_hsn,
    }


def _find_learned_hsn_rate(hsn_map: Dict[str, float], raw_hsn: str) -> Optional[float]:
    hsn = _norm_hsn(raw_hsn)
    if not hsn or not hsn_map:
        return None
    if hsn in hsn_map:
        return hsn_map[hsn]
    prefix4 = hsn[:4]
    matches = [rate for code, rate in hsn_map.items() if code.startswith(prefix4)]
    if matches and len(set(round(m, 2) for m in matches)) == 1:
        return matches[0]
    return None


def _load_client_supplier_rule(db_path: str, supplier_gstin: str, client_gstin: str = "") -> Dict[str, Any]:
    if not db_path or not Path(db_path).is_file():
        return {}
    conn = None
    try:
        conn = _connect(db_path)
        for lh in ([f"client:{client_gstin}", ""] if client_gstin else [""]):
            row = conn.execute(
                "SELECT rule_json FROM supplier_layout_rules WHERE supplier_gstin = ? AND layout_hash = ? LIMIT 1",
                (supplier_gstin, lh),
            ).fetchone()
            if row and row["rule_json"]:
                parsed = json.loads(str(row["rule_json"]))
                if isinstance(parsed, dict):
                    return parsed
        # Fallback: also read best SHA-1 layout rule for this supplier so 291+ learned layout rules are never invisible
        row_any = conn.execute(
            """
            SELECT rule_json FROM supplier_layout_rules
            WHERE supplier_gstin = ?
            ORDER BY CASE WHEN source = 'user_confirmed' THEN 0 ELSE 1 END,
                     success_count DESC, updated_at DESC
            LIMIT 1
            """,
            (supplier_gstin,),
        ).fetchone()
        if row_any and row_any["rule_json"]:
            parsed_any = json.loads(str(row_any["rule_json"]))
            if isinstance(parsed_any, dict):
                return parsed_any
    except Exception:
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return {}


def _apply_invoice_number_rule(raw_inv: str, rule: Dict[str, Any]) -> str:
    s = (raw_inv or "").strip()
    if not s or not isinstance(rule, dict):
        return s
    for pref in rule.get("stripPrefixes") or []:
        p = str(pref or "")
        if p and s.lower().startswith(p.lower()):
            trimmed = s[len(p):].lstrip(" -.:")
            if trimmed:
                return trimmed
    if rule.get("digitsOnly"):
        digits = re.sub(r"\D+", "", s)
        if len(digits) >= 2:
            return digits
    return s


def _cross_verify_invoice_number_from_memory(
    db_path: str,
    seller_gstin: str,
    cur_inv_no: str,
    client_rules: Dict[str, Any],
) -> str:
    """Recover minor OCR noise (stray dots / spaces around slashes) using confirmed supplier invoice numbers."""
    raw_inv = str(cur_inv_no or "").strip()
    if not raw_inv or (". " not in raw_inv and "." not in raw_inv and not re.search(r"\s*/\s*", raw_inv)):
        return raw_inv

    candidates: List[str] = []
    c_slash = re.sub(r"\s*/\s*", "/", raw_inv)
    c_slash = re.sub(r"\s+", "", c_slash) if "/" in c_slash and " " in raw_inv else c_slash
    if c_slash and c_slash != raw_inv:
        candidates.append(c_slash)
    c_nodot = re.sub(r"(?<=\d)\.(?=\d)", "", c_slash)
    if c_nodot and c_nodot != raw_inv and c_nodot not in candidates:
        candidates.append(c_nodot)
    c_nodot_all = c_slash.replace(".", "")
    if c_nodot_all and c_nodot_all != raw_inv and c_nodot_all not in candidates:
        candidates.append(c_nodot_all)
    if not candidates:
        return raw_inv

    patterns: List[Dict[str, Any]] = []
    if isinstance(client_rules.get("invoiceNumberPattern"), dict):
        patterns.append(client_rules["invoiceNumberPattern"])

    conn = None
    try:
        conn = _connect(db_path)
        for tbl_q, sql_q in (
            ("supplier_layout_rules", "SELECT rule_json FROM supplier_layout_rules WHERE supplier_gstin = ? ORDER BY success_count DESC, updated_at DESC LIMIT 10"),
        ):
            try:
                for row in conn.execute(sql_q, (seller_gstin,)).fetchall():
                    rj = json.loads(str(row["rule_json"] or "{}"))
                    if isinstance(rj, dict) and isinstance(rj.get("invoiceNumberPattern"), dict):
                        patterns.append(rj["invoiceNumberPattern"])
            except Exception:
                pass
        hist_nos: List[str] = []
        for sql_h in (
            "SELECT invoice_number FROM layout_memory_examples WHERE supplier_gstin = ? AND invoice_number <> '' ORDER BY id DESC LIMIT 15",
            "SELECT invoice_number FROM supplier_corrections WHERE gstin = ? AND invoice_number <> '' ORDER BY id DESC LIMIT 15",
        ):
            try:
                for row in conn.execute(sql_h, (seller_gstin,)).fetchall():
                    inv_h = str(row["invoice_number"] or "").strip()
                    if inv_h:
                        hist_nos.append(inv_h)
            except Exception:
                pass
        for h_inv in hist_nos:
            m_pref = re.match(r"^([A-Za-z0-9]+?[A-Za-z]|[A-Za-z]+)", h_inv)
            patterns.append({
                "prefix": m_pref.group(1) if m_pref else "",
                "minLen": max(2, len(h_inv) - 2),
                "maxLen": len(h_inv) + 2,
                "hasDot": "." in h_inv,
                "hasSlash": "/" in h_inv,
            })
    except Exception:
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    if not patterns:
        return raw_inv

    for cand in candidates:
        for pat in patterns:
            pref = str(pat.get("prefix") or "").strip()
            min_len = int(pat.get("minLen") or 2)
            max_len = int(pat.get("maxLen") or 40)
            has_dot = bool(pat.get("hasDot", False))
            has_slash = bool(pat.get("hasSlash", False))
            if pref and not cand.upper().startswith(pref.upper()):
                continue
            if not (min_len <= len(cand) <= max_len):
                continue
            if not has_dot and "." in cand:
                continue
            if has_slash and "/" not in cand:
                continue
            return cand
    return raw_inv


def _apply_client_supplier_rules(
    canon: Dict[str, Any],
    db_path: str,
    seller_gstin: str,
    client_norm: str,
    meta: Dict[str, Any],
) -> bool:
    """Apply client-specific rules and supplier layout/invoice-number cross-verification."""
    if not is_valid_gstin(seller_gstin):
        return False
    changed = False
    client_rules = _load_client_supplier_rule(db_path, seller_gstin, client_norm)
    inv_rule = client_rules.get("invoiceNumberRule") or {}
    cur_inv_no = str(canon.get("invoiceNumber") or "").strip()
    if inv_rule and cur_inv_no:
        rewritten = _apply_invoice_number_rule(cur_inv_no, inv_rule)
        if rewritten and rewritten != cur_inv_no:
            canon["invoiceNumber"] = rewritten
            meta["appliedRules"].append(f"Applied learned invoice number format '{cur_inv_no}' -> '{rewritten}'")
            cur_inv_no = rewritten
            changed = True
    if cur_inv_no:
        cross_inv = _cross_verify_invoice_number_from_memory(db_path, seller_gstin, cur_inv_no, client_rules)
        if cross_inv and cross_inv != cur_inv_no:
            canon["invoiceNumber"] = cross_inv
            meta["appliedRules"].append(f"Cross-verified invoice number '{cur_inv_no}' -> '{cross_inv}' against supplier history")
            changed = True
    if client_rules:
        line_rules = client_rules.get("savedLineRules") or []
        if isinstance(line_rules, list) and line_rules:
            by_key = {str(lr.get("lineKey") or ""): lr for lr in line_rules if isinstance(lr, dict) and lr.get("lineKey")}
            drop_zero = bool(client_rules.get("dropZeroValueRows"))
            kept_rows: List[Dict[str, Any]] = []
            for rw in canon.get("rows") or []:
                tx_v = float(rw.get("taxable") or 0.0)
                lt_v = float(rw.get("lineTotal") or 0.0)
                desc_s = str(rw.get("description") or "").strip()
                if drop_zero and tx_v == 0.0 and lt_v == 0.0 and desc_s:
                    changed = True
                    continue
                h_d = _norm_hsn(str(rw.get("hsnSac") or ""))
                d_norm = re.sub(r"[^A-Z0-9]", "", desc_s.upper())[:28]
                lk = f"{h_d}:{d_norm}" if h_d else d_norm
                lr = by_key.get(lk) or by_key.get(d_norm)
                if lr:
                    if not str(rw.get("unit") or "").strip() and lr.get("unit"):
                        rw["unit"] = str(lr["unit"])
                        changed = True
                    if (
                        not bool(rw.get("_explicit_zero_rate"))
                        and not bool(rw.get("lockGstRate"))
                        and str(rw.get("gstRateSource") or "").strip() != "explicit_zero"
                        and float(rw.get("gstRate") or 0.0) == 0.0
                        and float(lr.get("gstRate") or 0.0) > 0.0
                        and tx_v > 0.0
                    ):
                        rw["gstRate"] = float(lr["gstRate"])
                        changed = True
                kept_rows.append(rw)
            canon["rows"] = kept_rows
        if client_rules.get("preferredDirection") and not meta.get("preferredDirection"):
            meta["preferredDirection"] = str(client_rules["preferredDirection"])
        if client_rules.get("preferredRecognitionMode") and not meta.get("preferredRecognitionMode"):
            meta["preferredRecognitionMode"] = str(client_rules["preferredRecognitionMode"])
    return changed


def resolve_upi_remaining_tax_gap(
    canon: Dict[str, Any],
    qr_upi_meta: Optional[Dict[str, Any]] = None,
) -> bool:
    """Resolve 1-2 uncovered item rows when decoded UPI QR gstBrkUp provides exact invoice GST total."""
    meta_c = canon.get("_meta") if isinstance(canon.get("_meta"), dict) else {}
    eff_upi = qr_upi_meta if isinstance(qr_upi_meta, dict) else (meta_c.get("qr_upi_meta") if isinstance(meta_c.get("qr_upi_meta"), dict) else None)
    if not eff_upi:
        return False
    upi_cg = round(float(eff_upi.get("cgst") or 0.0), 2)
    upi_sg = round(float(eff_upi.get("sgst") or 0.0), 2)
    upi_ig = round(float(eff_upi.get("igst") or 0.0), 2)
    upi_tax = round(upi_cg + upi_sg + upi_ig, 2)
    if upi_tax <= 0.50:
        return False

    rows = canon.get("rows") or []
    if not rows:
        return False
    unresolved = [
        r for r in rows
        if isinstance(r, dict)
        and not bool(r.get("_explicit_zero_rate"))
        and not bool(r.get("lockGstRate"))
        and str(r.get("gstRateSource") or "").strip() != "explicit_zero"
        and float(r.get("gstRate") or 0.0) == 0.0
        and (float(r.get("lineTotal") or 0.0) > 0.0 or float(r.get("taxable") or 0.0) > 0.0)
    ]
    if not (1 <= len(unresolved) <= 2):
        return False

    known_tax = round(
        sum(float(r.get("cgst") or 0.0) + float(r.get("sgst") or 0.0) + float(r.get("igst") or 0.0) for r in rows if r not in unresolved),
        2,
    )
    rem_tax = round(upi_tax - known_tax, 2)
    if rem_tax <= 0.25:
        return False

    is_incl = str(canon.get("taxBasis") or "").strip().lower() == "inclusive"
    is_inter = (
        upi_ig > 0.0 and upi_cg == 0.0 and upi_sg == 0.0
    ) or (
        float(canon.get("igstTotal") or 0.0) > 0.0
        and float(canon.get("cgstTotal") or 0.0) == 0.0
        and float(canon.get("sgstTotal") or 0.0) == 0.0
    )

    slabs = (0.0, 5.0, 12.0, 18.0, 28.0)

    def _calc_row(rw: Dict[str, Any], rt: float) -> Tuple[float, float, float]:
        if is_incl:
            base_lt = float(rw.get("lineTotal") or rw.get("taxable") or 0.0)
            tx_v = round(base_lt / (1.0 + rt / 100.0), 2) if rt > 0 else round(base_lt, 2)
            return tx_v, round(base_lt - tx_v, 2), round(base_lt, 2)
        base_tx = float(rw.get("taxable") or rw.get("lineTotal") or 0.0)
        tax_v = round(base_tx * rt / 100.0, 2) if rt > 0 else 0.0
        return round(base_tx, 2), tax_v, round(base_tx + tax_v, 2)

    from itertools import product

    candidates: List[Tuple[float, Tuple[float, ...], List[Tuple[float, float, float]]]] = []
    for combo in product(slabs, repeat=len(unresolved)):
        calcs = [_calc_row(rw, rt) for rw, rt in zip(unresolved, combo)]
        tot_t = round(sum(c[1] for c in calcs), 2)
        err = abs(tot_t - rem_tax)
        if err <= 1.00:
            candidates.append((err, combo, calcs))
    if not candidates:
        return False
    candidates.sort(key=lambda x: x[0])
    best_err, best_combo, best_calcs = candidates[0]
    if len(candidates) > 1 and not (best_err <= 0.25 and candidates[1][0] > best_err + 0.50):
        return False

    for rw, rt, (tx_v, tax_v, lt_v) in zip(unresolved, best_combo, best_calcs):
        rw["gstRate"] = rt
        rw["gstRateSource"] = "upi_qr_gap_solver"
        rw["taxable"] = tx_v
        if is_inter:
            rw["igst"] = tax_v
            rw["cgst"] = 0.0
            rw["sgst"] = 0.0
        else:
            half = round(tx_v * rt / 200.0, 2) if rt > 0 else 0.0
            rw["cgst"] = half
            rw["sgst"] = half
            rw["igst"] = 0.0
        rw["lineTotal"] = lt_v

    canon["taxableTotal"] = round(sum(float(r.get("taxable") or 0.0) for r in rows), 2)
    r_cg = round(sum(float(r.get("cgst") or 0.0) for r in rows), 2)
    r_sg = round(sum(float(r.get("sgst") or 0.0) for r in rows), 2)
    r_ig = round(sum(float(r.get("igst") or 0.0) for r in rows), 2)
    if abs((r_cg + r_sg + r_ig) - upi_tax) <= 1.00:
        canon["cgstTotal"] = r_cg
        canon["sgstTotal"] = r_sg
        canon["igstTotal"] = r_ig
    return True


def _refresh_canonical_after_memory(
    canon: Dict[str, Any],
    client_norm: str,
    known_client_name: str = "",
    *,
    db_path: str = "",
    qr_einvoice: Optional[Dict[str, Any]] = None,
) -> None:
    from gst_parser import normalize_canonical_dict  # local import avoids circular startup

    meta_c = canon.get("_meta") if isinstance(canon.get("_meta"), dict) else {}
    raw_text = str(canon.pop("_rawText", "") or meta_c.get("raw_text") or "")
    qr_upi = meta_c.get("qr_upi_meta") if isinstance(meta_c.get("qr_upi_meta"), dict) else None
    eff_cname = known_client_name or str(meta_c.get("known_client_name") or "")
    eff_qr_einv = qr_einvoice
    if eff_qr_einv is None and isinstance(canon.get("qrEvidence"), dict):
        qev = canon["qrEvidence"]
        if str(qev.get("source") or "") == "NIC_EINVOICE_QR":
            eff_qr_einv = {
                "SellerGstin": qev.get("sellerGstin") or "",
                "BuyerGstin": qev.get("buyerGstin") or "",
                "DocNo": qev.get("docNo") or "",
                "DocDt": qev.get("docDt") or "",
                "DocTyp": qev.get("docTyp") or "",
                "TotInvVal": qev.get("totInvVal") or 0.0,
                "ItemCnt": qev.get("itemCnt") or 0,
                "MainHsnCode": qev.get("mainHsnCode") or "",
                "Irn": qev.get("irn") or "",
                "IrnDt": qev.get("irnDt") or "",
            }
    canon.pop("_audit", None)
    refreshed = normalize_canonical_dict(
        canon,
        raw_text=raw_text,
        qr_einvoice=eff_qr_einv,
        qr_upi_meta=qr_upi,
        known_client_gstin=client_norm,
        known_client_name=eff_cname,
        memory_db=db_path,
    )
    canon.clear()
    canon.update(refreshed)
    canon["_audit"] = audit_invoice_math(
        canon,
        raw_text=raw_text,
        qr_einvoice=eff_qr_einv,
        known_client_gstin=client_norm,
        known_client_name=eff_cname,
        qr_upi_meta=qr_upi,
    )


_INV_HOMOGLYPH_TO_DIGIT = {"O": "0", "Q": "0", "D": "0", "G": "0", "I": "1", "L": "1", "J": "1", "S": "5", "B": "8", "Z": "2"}


def _infer_supplier_invoice_templates(conn: sqlite3.Connection, gstin: str) -> List[Dict[str, Any]]:
    """Learn fixed-prefix + trailing-digit invoice number templates per series from a supplier's confirmed bills."""
    g = normalize_gstin(gstin)
    if not is_valid_gstin(g):
        return []
    invs_seen: Dict[str, str] = {}
    try:
        for row in conn.execute(
            "SELECT invoice_number FROM supplier_corrections WHERE gstin = ? AND invoice_number != '' ORDER BY id DESC LIMIT 120",
            (g,),
        ).fetchall():
            raw = str(row["invoice_number"] or "").strip()
            if len(raw) >= 6:
                invs_seen.setdefault(raw.upper(), raw)
    except Exception:
        pass
    try:
        prow = conn.execute("SELECT best_example_json FROM supplier_profiles WHERE gstin = ?", (g,)).fetchone()
        if prow and prow["best_example_json"]:
            ex = json.loads(prow["best_example_json"])
            raw = str(ex.get("invoiceNumber") or "").strip()
            if len(raw) >= 6:
                invs_seen.setdefault(raw.upper(), raw)
    except Exception:
        pass

    clusters: Dict[Tuple[int, str], List[str]] = {}
    for up_inv in invs_seen.keys():
        alnum2 = re.sub(r"[^A-Z0-9]", "", up_inv)[:2]
        if len(alnum2) < 2:
            continue
        clusters.setdefault((len(up_inv), alnum2), []).append(up_inv)

    templates: List[Dict[str, Any]] = []
    for (total_len, _key2), members in clusters.items():
        if len(members) < 3:
            continue
        n = len(members)
        thresh = 0.85 if total_len >= 8 else 0.90
        fixed_chars: List[str] = []
        for pos in range(total_len):
            counts: Dict[str, int] = {}
            for m in members:
                ch = m[pos]
                counts[ch] = counts.get(ch, 0) + 1
            top_ch, top_cnt = max(counts.items(), key=lambda kv: kv[1])
            if (top_cnt / n) >= thresh:
                fixed_chars.append(top_ch)
            else:
                break
        fixed_prefix = "".join(fixed_chars)
        if len(fixed_prefix) < 2 or not any(c.isalpha() or c in "-/" for c in fixed_prefix):
            continue
        tail_len = total_len - len(fixed_prefix)
        if tail_len < 4:
            continue
        digit_tail_ratio = sum(1 for m in members if m[len(fixed_prefix):].isdigit()) / n
        if digit_tail_ratio < 0.85:
            continue
        alpha_prefix = fixed_prefix.rstrip("0123456789")
        templates.append({
            "totalLen": total_len,
            "fixedPrefix": fixed_prefix,
            "alphaPrefix": alpha_prefix,
            "tailLen": tail_len,
            "sampleCount": n,
        })
    templates.sort(key=lambda t: (t["sampleCount"], len(t["fixedPrefix"])), reverse=True)
    return templates


def repair_invoice_number_from_memory(
    db_path: str,
    gstin: str,
    raw_invoice_no: str,
    document_type: str = "",
) -> Tuple[str, str]:
    """Repair 1-2 char OCR homoglyph/separator/dropped-letter slips in fixed prefix using supplier's confirmed templates."""
    cand_orig = str(raw_invoice_no or "").strip()
    if not db_path or not Path(db_path).is_file() or len(cand_orig) < 5:
        return cand_orig, ""
    dt_low = str(document_type or "").strip().lower()
    if "credit note" in dt_low or "debit note" in dt_low:
        return cand_orig, ""
    g = normalize_gstin(gstin)
    if not is_valid_gstin(g):
        return cand_orig, ""
    try:
        with _connect_tx(db_path) as conn:
            templates = _infer_supplier_invoice_templates(conn, g)
    except Exception:
        return cand_orig, ""
    if not templates:
        return cand_orig, ""

    cand = cand_orig.upper()
    for tmpl in templates:
        t_len = int(tmpl["totalLen"])
        fp = str(tmpl["fixedPrefix"])
        ap = str(tmpl["alphaPrefix"])
        p_len = len(fp)

        # Case 1: Exact total length — check fixed prefix chars against candidate prefix
        if len(cand) == t_len:
            if cand.startswith(fp):
                return cand_orig, ""
            if not cand[p_len:].isdigit():
                continue
            # Also check leading 2 alnum chars match so unrelated series never collide
            if re.sub(r"[^A-Z0-9]", "", cand[:min(4, p_len)])[:2] != re.sub(r"[^A-Z0-9]", "", fp[:min(4, p_len)])[:2]:
                continue
            diffs = 0
            repaired_prefix = list(cand[:p_len])
            ok = True
            for i in range(p_len):
                c_ch = cand[i]
                f_ch = fp[i]
                if c_ch == f_ch:
                    continue
                diffs += 1
                if diffs > 2:
                    ok = False
                    break
                if f_ch in "-/" and c_ch in "-/. ":
                    repaired_prefix[i] = f_ch
                elif f_ch.isalpha():
                    # Letter position in fixed prefix (e.g. 'I' in ABTMK-26-I or 'J' in JJGST)
                    # Only repair genuine visual OCR homoglyphs (NEVER turn '0' into 'I' on digit-shifted typos like 0191506!)
                    _letter_homoglyphs = {
                        "I": {"1", "4", "L", "J", "T", "|", "/", "!"},
                        "L": {"1", "I", "|", "/"},
                        "O": {"0", "D", "Q"},
                        "S": {"5", "$"},
                        "B": {"8", "3"},
                        "G": {"6", "0", "C"},
                        "Z": {"2"},
                        "A": {"4"},
                        "T": {"7", "I", "1"},
                        "J": {"1", "I", "7"},
                    }
                    allowed_homos = _letter_homoglyphs.get(f_ch)
                    if allowed_homos is not None:
                        if c_ch in allowed_homos or (c_ch.isalpha() and c_ch != f_ch and len(fp) >= 5):
                            repaired_prefix[i] = f_ch
                        else:
                            ok = False
                            break
                    elif c_ch.isalpha() or c_ch in "/|":
                        repaired_prefix[i] = f_ch
                    else:
                        ok = False
                        break
                elif f_ch.isdigit():
                    # Digit position in fixed prefix (e.g. '0' in 29M310000): ONLY repair OCR letter homoglyph -> digit!
                    # Never overwrite a real different digit (protects serial rollover like I099999 -> I100000).
                    if c_ch.isalpha() and _INV_HOMOGLYPH_TO_DIGIT.get(c_ch) == f_ch:
                        repaired_prefix[i] = f_ch
                    elif c_ch.isdigit() and i >= len(ap):
                        # Trailing serial-leading-zero rollover (e.g. '0' -> '1'): keep candidate's digit intact!
                        diffs -= 1
                    else:
                        ok = False
                        break
                else:
                    ok = False
                    break
            if ok and diffs >= 1:
                repaired = "".join(repaired_prefix) + cand[p_len:]
                if repaired != cand:
                    return repaired, f"Repaired invoice number prefix '{cand_orig}' -> '{repaired}' from confirmed supplier template ({fp}*)"

        # Case 2: Dropped 1-char fixed letter immediately before numeric serial (e.g. ABTMK-26/019506 -> ABTMK-26-I019506)
        if len(cand) == t_len - 1 and len(ap) >= 3 and ap[-1].isalpha():
            d_tail_len = t_len - len(ap)
            if d_tail_len >= 4 and cand[-d_tail_len:].isdigit():
                cand_lead = cand[:-d_tail_len]
                exp_lead = ap[:-1]
                if len(cand_lead) == len(exp_lead):
                    lead_diffs = 0
                    lead_ok = True
                    for c_ch, e_ch in zip(cand_lead, exp_lead):
                        if c_ch == e_ch:
                            continue
                        if e_ch in "-/" and c_ch in "-/. ":
                            lead_diffs += 1
                        else:
                            lead_ok = False
                            break
                    if lead_ok and lead_diffs <= 1:
                        repaired = ap + cand[-d_tail_len:]
                        return repaired, f"Restored dropped prefix letter '{cand_orig}' -> '{repaired}' from confirmed supplier template ({ap}*)"

    return cand_orig, ""


def apply_supplier_memory(canon: Dict[str, Any], db_path: str, client_gstin: str = "") -> Dict[str, Any]:
    seller = canon.get("seller") or {}
    buyer = canon.get("buyer") or {}
    seller_gstin = normalize_gstin(str(seller.get("gstin") or ""))
    buyer_gstin = normalize_gstin(str(buyer.get("gstin") or ""))
    client_norm = normalize_gstin(client_gstin)
    seller_name = str(seller.get("name") or "").strip()
    buyer_name = str(buyer.get("name") or "").strip()

    is_sales_side = bool(client_norm and seller_gstin == client_norm and (not buyer_gstin or buyer_gstin != client_norm))
    cp_role = "buyer" if is_sales_side else "seller"
    cp_obj = buyer if is_sales_side else seller
    cp_gstin = buyer_gstin if is_sales_side else seller_gstin
    cp_name = buyer_name if is_sales_side else seller_name

    meta: Dict[str, Any] = {
        "profileFound": False,
        "gstin": cp_gstin,
        "canonicalName": "",
        "confirmedCount": 0,
        "preferredDirection": "",
        "preferredRecognitionMode": "",
        "appliedRules": [],
    }
    if not db_path or not Path(db_path).is_file():
        return meta
    if client_norm and cp_gstin == client_norm:
        return meta

    changed = False
    if not is_valid_gstin(cp_gstin):
        mem_g, mem_name, mem_why = resolve_gstin_from_memory(db_path, cp_gstin, cp_name, client_gstin=client_norm)
        if is_valid_gstin(mem_g) and (not client_norm or mem_g != client_norm):
            cp_obj["gstin"] = mem_g
            canon[cp_role] = cp_obj
            cp_gstin = mem_g
            if is_sales_side:
                buyer_gstin = mem_g
            else:
                seller_gstin = mem_g
            meta["gstin"] = mem_g
            meta["appliedRules"].append(f"Restored verified {cp_role} GSTIN {mem_g} ({mem_why})")
            changed = True
            if mem_name and _norm_name_tokens(cp_name) != _norm_name_tokens(mem_name):
                cp_obj["name"] = mem_name
                cp_name = mem_name
                meta["appliedRules"].append(f"Applied learned {cp_role} name '{mem_name}'")

    profile = lookup_supplier_profile(db_path, cp_gstin, cp_name, client_gstin=client_norm)
    if profile is None:
        # Check agent_memory ('supplier_identity') / layout rules via resolve_gstin_from_memory
        mem_g, mem_name, mem_why = resolve_gstin_from_memory(db_path, cp_gstin, cp_name, client_gstin=client_norm)
        if mem_why == "fuzzy_gstin_memory" and is_valid_gstin(mem_g) and (not client_norm or mem_g != client_norm):
            cp_obj["gstin"] = mem_g
            canon[cp_role] = cp_obj
            cp_gstin = mem_g
            if is_sales_side:
                buyer_gstin = mem_g
            else:
                seller_gstin = mem_g
            meta["gstin"] = mem_g
            meta["appliedRules"].append(f"Healed lucky-checksum {cp_role} GSTIN -> {mem_g} ({mem_why})")
            changed = True
            if mem_name and _norm_name_tokens(cp_name) != _norm_name_tokens(mem_name):
                cp_obj["name"] = mem_name
                cp_name = mem_name
                meta["appliedRules"].append(f"Applied agent_memory {cp_role} name '{mem_name}'")
            profile = lookup_supplier_profile(db_path, cp_gstin, cp_name, client_gstin=client_norm)
        if profile is None:
            if mem_name and _norm_name_tokens(cp_name) != _norm_name_tokens(mem_name):
                cp_obj["name"] = mem_name
                canon[cp_role] = cp_obj
                meta["profileFound"] = True
                meta["canonicalName"] = mem_name
                meta["appliedRules"].append(f"Applied agent_memory {cp_role} name '{mem_name}'")
                changed = True
            if _apply_client_supplier_rules(canon, db_path, seller_gstin, client_norm, meta):
                changed = True
            if changed:
                _refresh_canonical_after_memory(canon, client_norm)
            return meta
    if is_valid_gstin(cp_gstin) and normalize_gstin(profile.get("gstin")) != cp_gstin:
        return meta

    meta["profileFound"] = True
    meta["gstin"] = profile["gstin"]
    meta["canonicalName"] = profile["canonicalName"]
    meta["confirmedCount"] = profile["confirmedCount"]
    meta["preferredDirection"] = profile["preferredDirection"]
    meta["preferredRecognitionMode"] = profile["preferredRecognitionMode"]

    if not is_valid_gstin(cp_gstin) and is_valid_gstin(profile["gstin"]):
        cp_obj["gstin"] = profile["gstin"]
        canon[cp_role] = cp_obj
        cp_gstin = profile["gstin"]
        if is_sales_side:
            buyer_gstin = cp_gstin
        else:
            seller_gstin = cp_gstin
        meta["appliedRules"].append(f"Restored verified {cp_role} GSTIN {cp_gstin} from alias memory")
        changed = True

    canon_name = profile["canonicalName"]
    if canon_name and _norm_name_tokens(cp_name) != _norm_name_tokens(canon_name):
        cp_obj["name"] = canon_name
        canon[cp_role] = cp_obj
        meta["appliedRules"].append(f"Applied learned {cp_role} name '{canon_name}'")
        changed = True
    if not str(cp_obj.get("address") or "").strip() and str(profile.get("sellerAddress") or "").strip():
        cp_obj["address"] = str(profile["sellerAddress"]).strip()
        canon[cp_role] = cp_obj
        meta["appliedRules"].append(f"Applied saved {cp_role} address from memory")
        changed = True
    if not str(cp_obj.get("pan") or "").strip():
        mem_pan = str(profile.get("sellerPan") or "").strip()
        if not mem_pan and is_valid_gstin(cp_gstin):
            mem_pan = cp_gstin[2:12]
        if mem_pan:
            cp_obj["pan"] = mem_pan
            canon[cp_role] = cp_obj
            changed = True

    buyer_gstin = normalize_gstin(str(buyer.get("gstin") or ""))
    is_interstate = (
        float(canon.get("igstTotal") or 0.0) > 0.0
        and float(canon.get("cgstTotal") or 0.0) == 0.0
        and float(canon.get("sgstTotal") or 0.0) == 0.0
    ) or (
        len(seller_gstin) >= 2 and len(buyer_gstin) >= 2 and seller_gstin[:2] != buyer_gstin[:2]
    )

    hsn_map = profile.get("hsnRates") or {}
    inv_total_v = float(canon.get("invoiceTotal") or 0.0)
    rows_mem = canon.get("rows") or []
    tx_sum_v = sum(float(r.get("taxable") or 0.0) for r in rows_mem)
    row_tax_sum_v = sum(
        float(r.get("cgst") or 0.0) + float(r.get("sgst") or 0.0) + float(r.get("igst") or 0.0)
        for r in rows_mem
    )
    tax_basis_s = str(canon.get("taxBasis") or "").strip().lower()
    has_excl_row_proof = any(
        float(r.get("quantity") or 0.0) > 0.0
        and float(r.get("rate") or 0.0) > 0.0
        and float(r.get("taxable") or 0.0) > 0.0
        and abs((float(r.get("quantity") or 0.0) * float(r.get("rate") or 0.0) - float(r.get("discount") or 0.0)) - float(r.get("taxable") or 0.0)) <= max(1.0, float(r.get("taxable") or 0.0) * 0.015)
        and float(r.get("lineTotal") or 0.0) > float(r.get("taxable") or 0.0) + 0.10
        for r in rows_mem
    )
    if tax_basis_s == "exclusive" or has_excl_row_proof:
        is_incl_doc = False
    elif tax_basis_s == "inclusive":
        is_incl_doc = True
    else:
        is_incl_doc = bool(profile.get("taxInclusiveHint")) or (
            inv_total_v > 0.0
            and row_tax_sum_v <= 0.05
            and abs(tx_sum_v - inv_total_v) <= max(2.0, inv_total_v * 0.015)
        )
    hsn_hits = 0
    for row in rows_mem:
        tx = float(row.get("taxable") or 0.0)
        cur_rate = float(row.get("gstRate") or 0.0)
        cur_src = str(row.get("gstRateSource") or "").strip()
        if (
            bool(row.get("_explicit_zero_rate"))
            or bool(row.get("lockGstRate"))
            or cur_src in ("explicit_zero", "exempt_header_tax_guard", "exempt_no_gst_document")
        ):
            continue
        can_override_fallback = (cur_src == "slab_fallback")
        if tx <= 0.0 or (cur_rate > 0.0 and _is_valid_gst_rate(cur_rate) and not can_override_fallback):
            continue
        learned_rate = _find_learned_hsn_rate(hsn_map, str(row.get("hsnSac") or ""))
        if learned_rate is None or (can_override_fallback and abs(learned_rate - cur_rate) <= 0.01):
            continue
        row["gstRate"] = learned_rate
        row["gstRateSource"] = "supplier_memory"
        hsn_hits += 1
        changed = True
        has_row_tax = (float(row.get("cgst") or 0.0) + float(row.get("sgst") or 0.0) + float(row.get("igst") or 0.0)) > 0.0
        if learned_rate > 0.0 and (not has_row_tax or can_override_fallback):
            if is_incl_doc:
                lt_v = float(row.get("lineTotal") or tx)
                tx_new = round(lt_v / (1.0 + learned_rate / 100.0), 2)
                row["taxable"] = tx_new
                if is_interstate:
                    row["igst"] = round(lt_v - tx_new, 2)
                    row["cgst"] = 0.0
                    row["sgst"] = 0.0
                else:
                    half = round(tx_new * learned_rate / 200.0, 2)
                    row["cgst"] = half
                    row["sgst"] = half
                    row["igst"] = 0.0
                row["lineTotal"] = round(lt_v, 2)
            elif is_interstate:
                igst = round(tx * learned_rate / 100.0, 2)
                row["igst"] = igst
                row["cgst"] = 0.0
                row["sgst"] = 0.0
                row["lineTotal"] = round(tx + igst, 2)
            else:
                half = round(tx * learned_rate / 200.0, 2)
                row["cgst"] = half
                row["sgst"] = half
                row["igst"] = 0.0
                row["lineTotal"] = round(tx + 2.0 * half, 2)

    if hsn_hits > 0:
        canon["taxableTotal"] = round(sum(float(r.get("taxable") or 0.0) for r in rows_mem), 2)
        meta["appliedRules"].append(f"Applied learned HSN->GST rate on {hsn_hits} row(s)")

    if resolve_upi_remaining_tax_gap(canon):
        meta["appliedRules"].append("Resolved remaining 0% row(s) against UPI QR GST breakdown")
        changed = True

    if _apply_client_supplier_rules(canon, db_path, seller_gstin, client_norm, meta):
        changed = True

    # Repair OCR homoglyph/separator/dropped-letter prefix slips in invoiceNumber from supplier's confirmed bills
    cur_inv_no = str(canon.get("invoiceNumber") or "").strip()
    qr_ev = canon.get("qrEvidence") if isinstance(canon.get("qrEvidence"), dict) else {}
    has_qr_docno = bool(str(qr_ev.get("docNo") or qr_ev.get("DocNo") or "").strip())
    if cur_inv_no and not has_qr_docno and is_valid_gstin(cp_gstin):
        rep_inv, rep_reason = repair_invoice_number_from_memory(
            db_path,
            cp_gstin,
            cur_inv_no,
            document_type=str(canon.get("documentType") or ""),
        )
        if rep_reason and rep_inv != cur_inv_no:
            canon["invoiceNumber"] = rep_inv
            meta["appliedRules"].append(rep_reason)
            changed = True

    if changed:
        _refresh_canonical_after_memory(canon, client_norm, db_path=db_path)
    return meta


def build_few_shot_prompt_hint(
    db_path: str,
    seller_gstin: str,
    seller_name: str = "",
    client_gstin: str = "",
    raw_text: str = "",
) -> str:
    def _scrub_hint_numbers(text_val: str) -> str:
        s = re.sub(r"\b\d+(?:\.\d{1,2})\b", "<amt>", str(text_val or ""))
        return re.sub(r"\b[A-Z0-9/-]*\d{3,}[A-Z0-9/-]*\b", "<id>", s)[:140]

    lines: List[str] = []
    profile = lookup_supplier_profile(db_path, seller_gstin, seller_name, client_gstin=client_gstin)
    if profile is not None:
        lines.append("\nLearned Supplier Memory (layout/tax rules ONLY — read ALL invoice numbers, dates, and amounts strictly from the current bill):")
        lines.append(f"- Verified Seller: {profile['canonicalName']} (GSTIN: {profile['gstin']}, confirmed {profile['confirmedCount']}x)")
        if profile.get("taxInclusiveHint"):
            lines.append("- Note: supplier prices are often printed inclusive of GST; back-calculate Taxable before GST.")
        hsn_rates = profile.get("hsnRates") or {}
        if hsn_rates:
            pairs = ", ".join(f"{k}->{v:g}%" for k, v in list(hsn_rates.items())[:8])
            lines.append(f"- Verified HSN GST rates: {pairs}")
        ex = profile.get("bestExample") or {}
        if ex.get("rows"):
            row_patterns = []
            for rx in (ex.get("rows") or [])[:3]:
                if isinstance(rx, dict):
                    row_patterns.append({"hsnSac": str(rx.get("hsnSac") or ""), "gstRate": rx.get("gstRate", 0)})
            if row_patterns:
                lines.append(f"- Prior HSN/rate structure pattern: {json.dumps({'rowPatterns': row_patterns}, ensure_ascii=False, separators=(',', ':'))[:260]}")

    try:
        from ai_self_learning import lookup_layout_rules

        layout_ctx = lookup_layout_rules(
            db_path,
            raw_text or "",
            supplier_gstin=(profile["gstin"] if profile else seller_gstin),
            supplier_name=seller_name,
            client_gstin=client_gstin,
        )
        if layout_ctx.get("rules"):
            if not lines:
                lines.append("\nLearned Layout & Corrections Memory:")
            lines.append(f"- Learned layout rules ({layout_ctx.get('matchType')}): {json.dumps(layout_ctx['rules'], ensure_ascii=False)[:320]}")
        for corr in (layout_ctx.get("recentCorrections") or [])[:3]:
            fld = str(corr.get("field") or "").strip()
            if fld.lower() in ("invoicenumber", "invoiceno", "invoicedate", "invoicetotal", "taxabletotal", "cgsttotal", "sgsttotal", "igsttotal", "roundoff"):
                continue
            if not lines:
                lines.append("\nLearned Layout & Corrections Memory:")
            lines.append(f"- Prior structural correction ({fld}): {_scrub_hint_numbers(corr.get('from', ''))} -> {_scrub_hint_numbers(corr.get('to', ''))}")
        for sim in (layout_ctx.get("similarExamples") or [])[:2]:
            summary_src = sim.get("resolvedSummary") if isinstance(sim.get("resolvedSummary"), dict) else {}
            safe_summary = {
                k: v for k, v in summary_src.items()
                if k not in ("invoiceNumber", "invoiceNo", "invoiceDate", "invoiceTotal", "taxableTotal", "cgstTotal", "sgstTotal", "igstTotal", "cessTotal", "creditNoteTotal", "roundOff", "rows")
            }
            if not safe_summary:
                continue
            if not lines:
                lines.append("\nLearned Layout & Corrections Memory:")
            lines.append(
                f"- Similar layout profile ({sim.get('supplierGstin')} sim={sim.get('similarity')}): "
                + json.dumps(safe_summary, ensure_ascii=False)[:240]
            )
    except Exception:
        pass

    if lines:
        lines.append("- STRICT: NEVER copy any prior invoice number, date, or rupee amounts; read all values only from the current bill.")

    text = "\n".join(lines)
    return text[:1600]


def get_memory_stats(db_path: str) -> Dict[str, Any]:
    if not db_path or not Path(db_path).is_file():
        return {"exists": False, "profiles": 0, "hsnRates": 0, "corrections": 0, "layoutRules": 0, "layoutExamples": 0}
    ensure_memory_db(db_path)
    with _connect_tx(db_path) as conn:
        p = int(conn.execute("SELECT COUNT(*) FROM supplier_profiles").fetchone()[0])
        h = int(conn.execute("SELECT COUNT(*) FROM supplier_hsn_rates").fetchone()[0])
        c = int(conn.execute("SELECT COUNT(*) FROM supplier_corrections").fetchone()[0])
        try:
            for col_def in (
                "ALTER TABLE supplier_profiles ADD COLUMN seller_address TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE supplier_profiles ADD COLUMN seller_pan TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE supplier_profiles ADD COLUMN tax_basis TEXT NOT NULL DEFAULT ''",
            ):
                try:
                    conn.execute(col_def)
                except Exception:
                    pass
            conn.commit()
        except Exception:
            pass
        try:
            from ai_self_learning import ensure_self_learning_schema

            ensure_self_learning_schema(conn, db_path=db_path, load_vec=False)
            lr = int(conn.execute("SELECT COUNT(*) FROM supplier_layout_rules").fetchone()[0])
            le = int(conn.execute("SELECT COUNT(*) FROM layout_memory_examples").fetchone()[0])
        except Exception:
            lr, le = 0, 0
    return {"exists": True, "profiles": p, "hsnRates": h, "corrections": c, "layoutRules": lr, "layoutExamples": le}


def main() -> int:
    parser = argparse.ArgumentParser(description="InvoiceVisionChild Supplier Self-Learning Memory CLI")
    parser.add_argument("--db", required=True, help="Path to supplier_memory.db")
    parser.add_argument("--stats", action="store_true", help="Print DB statistics JSON")
    parser.add_argument("--learn-json", help="Path to JSON payload for learning a supplier record")
    args = parser.parse_args()

    if args.learn_json:
        data = json.loads(Path(args.learn_json).read_text(encoding="utf-8-sig"))
        res = record_supplier_learning(
            db_path=args.db,
            gstin=str(data.get("gstin") or ""),
            canonical_name=str(data.get("canonicalName") or ""),
            original_ocr_name=str(data.get("originalOcrName") or ""),
            preferred_direction=str(data.get("preferredDirection") or ""),
            preferred_recognition_mode=str(data.get("preferredRecognitionMode") or ""),
            tax_inclusive_hint=bool(data.get("taxInclusiveHint")),
            hsn_rates=data.get("hsnRates") or [],
            example_canonical=data.get("exampleCanonical"),
            invoice_number=str(data.get("invoiceNumber") or ""),
            field_diffs=data.get("fieldDiffs") or {},
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    print(json.dumps(get_memory_stats(args.db), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
