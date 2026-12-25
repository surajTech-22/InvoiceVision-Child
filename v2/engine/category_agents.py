#!/usr/bin/env python3
"""Dynamic category sub-agents & extensible dispatcher for GST invoices.

No fixed 5-agent cap: `discover_bill_categories()` inspects the invoice's actual text,
HTML/markdown structure, QR payload, and page count, dispatching only the category
sub-agents needed for that invoice (and supporting dynamic plugin registration).
Each sub-agent runs inside a reusable thread pool, reads/writes peer signals over
`PeerBus`, consults per-agent self-learning SQLite memory, and handles targeted
Pass 2 `correction_directive` messages from `AuditorAgent`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from agent_bus import PeerBus
from gst_parser import (
    _clean_party_name,
    build_gst_slabs,
    clean_num,
    extract_amount_in_words,
    find_gstins_in_text,
    parse_document_text_to_canonical,
    repair_gstin,
    round2,
)
from supplier_memory import load_agent_memory, save_agent_memory


@dataclass
class InvoiceWorkContext:
    invoice_id: str
    raw_ocr_text: str
    page_texts: List[str]
    qr_info: Dict[str, Any]
    client_gstin: str = ""
    client_name: str = ""
    direction: str = "Auto"
    memory_db: Optional[Path] = None
    canonical: Dict[str, Any] = field(default_factory=dict)
    audit: Dict[str, Any] = field(default_factory=dict)
    agent_notes: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    learned_rules: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    pass_no: int = 1
    document_index: Optional[Dict[str, Any]] = None


CategoryHandler = Callable[[InvoiceWorkContext, PeerBus, Optional[Dict[str, Any]]], Dict[str, Any]]


class CategoryRegistry:
    """Extensible registry mapping category name -> agent handler + trigger rule."""

    def __init__(self) -> None:
        self._handlers: Dict[str, CategoryHandler] = {}

    def register(self, category_name: str, handler: CategoryHandler) -> None:
        def _wrapped(
            ctx: InvoiceWorkContext,
            bus: PeerBus,
            directive: Optional[Dict[str, Any]] = None,
        ) -> Dict[str, Any]:
            res = handler(ctx, bus, directive)
            if isinstance(res, dict) and "evidenceSpans" not in res:
                try:
                    res["evidenceSpans"] = _build_agent_evidence_spans(category_name, ctx)
                except Exception:
                    pass
            return res

        self._handlers[category_name] = _wrapped

    def handler_for(self, category_name: str) -> Optional[CategoryHandler]:
        return self._handlers.get(category_name)

    def registered_categories(self) -> List[str]:
        return list(self._handlers.keys())


REGISTRY = CategoryRegistry()


def _append_learned_anchors(agent_name: str, base_anchors: List[str], ctx: InvoiceWorkContext) -> List[str]:
    out = list(base_anchors)
    learned = ctx.agent_notes.get("_learnedRegionLabels") if isinstance(ctx.agent_notes, dict) else None
    if not isinstance(learned, list):
        return out
    try:
        from ai_self_learning import canonical_agent_name
    except Exception:
        def canonical_agent_name(x: str) -> str:
            return str(x or "").strip().lower()
    target = canonical_agent_name(agent_name)
    seen = {re.sub(r"\s+", " ", a.lower()).strip() for a in out if a}
    for item in learned:
        if not isinstance(item, dict):
            continue
        if canonical_agent_name(str(item.get("agentName") or "")) != target:
            continue
        lbl = str(item.get("labelText") or "").strip()
        key = re.sub(r"\s+", " ", lbl.lower()).strip()
        if lbl and key not in seen:
            out.append(lbl)
            seen.add(key)
    return out


def _build_agent_evidence_spans(agent_name: str, ctx: InvoiceWorkContext) -> Dict[str, Any]:
    """Build concrete text/amount/HSN evidence spans extracted for this category agent."""
    canon = ctx.canonical or {}
    seller = canon.get("seller") if isinstance(canon.get("seller"), dict) else {}
    buyer = canon.get("buyer") if isinstance(canon.get("buyer"), dict) else {}
    rows = canon.get("rows") or []
    raw_txt = str(ctx.raw_ocr_text or "")

    def _addr_segs(addr: str) -> List[str]:
        return [s.strip() for s in re.split(r"[,;\n]+", str(addr or "")) if len(s.strip()) >= 5][:5]

    def _hsn_list() -> List[str]:
        seen: List[str] = []
        for r in rows:
            h = str(r.get("hsnSac") or "").strip()
            if h and h not in seen:
                seen.append(h)
        return seen

    spans: Optional[Dict[str, Any]] = None
    if agent_name == "supplier_identity":
        exact = [str(x).strip() for x in (seller.get("name"), seller.get("gstin"), seller.get("phone"), seller.get("pincode")) if str(x or "").strip()]
        spans = {
            "bandHint": "header",
            "exactStrings": exact,
            "addressSegments": _addr_segs(seller.get("address") or ""),
            "anchorLabels": ["seller name", "seller's state", "sellers state", "sold by", "supplier", "tax invoice"],
            "amounts": [],
            "hsnCodes": [],
        }
    elif agent_name == "buyer_direction":
        exact = [str(x).strip() for x in (buyer.get("name"), buyer.get("gstin"), buyer.get("phone"), buyer.get("pincode")) if str(x or "").strip()]
        spans = {
            "bandHint": "header",
            "exactStrings": exact,
            "addressSegments": _addr_segs(buyer.get("address") or ""),
            "anchorLabels": ["bill to", "billed to", "ship to", "shipped to", "buyer", "buyers state", "buyer's state", "consignee"],
            "amounts": [],
            "hsnCodes": [],
        }
    elif agent_name == "invoice_header":
        exact = [
            str(x).strip()
            for x in (
                canon.get("invoiceNumber"),
                canon.get("invoiceDate"),
                canon.get("orderNo"),
                canon.get("poNo"),
                canon.get("irn"),
                canon.get("ackNo"),
                canon.get("placeOfSupply"),
            )
            if str(x or "").strip()
        ]
        spans = {
            "bandHint": "header",
            "exactStrings": exact,
            "addressSegments": [],
            "anchorLabels": ["invoice no", "inv no", "bill no", "invoice date", "inv date", "dated", "order no", "mode of payment", "place of supply", "irn", "ack no", "ack date"],
            "amounts": [],
            "hsnCodes": [],
        }
    elif agent_name == "discount_charges":
        scheme_lines = [
            ln.strip() for ln in raw_txt.splitlines()
            if re.search(r"(?:scheme\s*discount|bng\s*ws|total\s*scheme|disc(?:ount)?\s*allowed|cr\.?\s*note|credit\s*note)", ln, re.IGNORECASE)
        ][:10]
        amts = [
            abs(float(v))
            for v in (canon.get("discountTotal"), canon.get("invoiceDiscount"), canon.get("otherCharges"), canon.get("creditNoteTotal"))
            if abs(float(v or 0.0)) > 0.001
        ]
        spans = {
            "bandHint": "footer",
            "exactStrings": scheme_lines,
            "addressSegments": [],
            "anchorLabels": ["scheme discount", "total scheme discount", "discount", "credit note"],
            "amounts": amts,
            "hsnCodes": [],
        }
    elif agent_name == "round_off":
        ro_lines = [
            ln.strip() for ln in raw_txt.splitlines()
            if re.search(r"(?:round\s*[-]?\s*off|rounding)", ln, re.IGNORECASE)
        ][:6]
        ro_v = float(canon.get("roundOff") or 0.0)
        spans = {
            "bandHint": "footer",
            "exactStrings": ro_lines,
            "addressSegments": [],
            "anchorLabels": ["round off", "round-off", "rounding"],
            "amounts": [abs(ro_v)] if abs(ro_v) > 0.001 else [],
            "hsnCodes": [],
        }
    elif agent_name == "line_items":
        descs = [str(r.get("description") or "").strip() for r in rows[:24] if str(r.get("description") or "").strip()]
        amts: List[float] = []
        for r in rows[:20]:
            for k in ("taxable", "lineTotal", "mrp", "rate"):
                v = float(r.get(k) or 0.0)
                if v > 0.0:
                    amts.append(v)
        spans = {
            "bandHint": "table",
            "exactStrings": descs,
            "addressSegments": [],
            "anchorLabels": ["sl no", "sr no", "s.no", "item description", "description of goods", "particulars", "qty", "rate", "taxable"],
            "amounts": amts,
            "hsnCodes": _hsn_list()[:16],
        }
    elif agent_name == "hsn_classification":
        hsns = _hsn_list()
        exact = [f"hsn: {c}" for c in hsns[:12]] + hsns[:12]
        spans = {
            "bandHint": "table_hsn",
            "exactStrings": exact,
            "addressSegments": [],
            "anchorLabels": ["hsn", "hsn code", "hsn/sac", "gst %", "cgst %", "sgst %"],
            "amounts": [],
            "hsnCodes": hsns[:16],
        }
    elif agent_name == "tax_summary_slab":
        slabs = canon.get("gstSlabs") or build_gst_slabs(rows)
        hsns = _hsn_list()
        amts = [
            float(v)
            for v in (
                canon.get("taxableTotal"),
                canon.get("cgstTotal"),
                canon.get("sgstTotal"),
                canon.get("igstTotal"),
                canon.get("cessTotal"),
                (float(canon.get("cgstTotal") or 0) + float(canon.get("sgstTotal") or 0) + float(canon.get("igstTotal") or 0)),
            )
            if float(v or 0.0) > 0.0
        ]
        for sl in slabs[:8]:
            for k in ("taxable", "cgst", "sgst", "igst", "rate"):
                if float(sl.get(k) or 0.0) > 0.0:
                    amts.append(float(sl[k]))
        spans = {
            "bandHint": "footer",
            "exactStrings": [str(sl.get("hsn") or "").strip() for sl in slabs if sl.get("hsn")],
            "addressSegments": [],
            "anchorLabels": ["tax summary", "hsn summary", "hsn code", "rate%", "cgst", "sgst", "igst", "total tax", "tax amount", "gst (inr)", "output cgst", "output sgst"],
            "amounts": amts,
            "hsnCodes": hsns[:12],
        }
    elif agent_name == "totals_words":
        words_str = extract_amount_in_words(raw_txt) or ""
        inv_tot = float(canon.get("invoiceTotal") or 0.0)
        ro = float(canon.get("roundOff") or 0.0)
        amts = [v for v in (inv_tot, abs(ro)) if v > 0.0]
        spans = {
            "bandHint": "footer_bottom",
            "exactStrings": [words_str] if words_str else [],
            "addressSegments": [],
            "anchorLabels": ["net amount payable", "net invoice amount", "grand total", "invoice total", "net payable", "net amount", "amount in words", "amount chargeable", "inr"],
            "amounts": amts,
            "hsnCodes": [],
        }
    elif agent_name == "qr_authority":
        qr_e = (ctx.qr_info or {}).get("einvoice") or {}
        exact = [
            str(x).strip()
            for x in (
                qr_e.get("Irn") or qr_e.get("irn") or canon.get("irn"),
                qr_e.get("AckNo") or qr_e.get("ackNo") or canon.get("ackNo"),
                canon.get("ackDate"),
            )
            if str(x or "").strip()
        ]
        spans = {
            "bandHint": "qr",
            "exactStrings": exact,
            "addressSegments": [],
            "anchorLabels": ["irn", "ack no", "ack date", "e-invoice"],
            "amounts": [],
            "hsnCodes": [],
            "qrBoxNorm": (ctx.qr_info or {}).get("qr_box_norm"),
            "qrPageIndex": (ctx.qr_info or {}).get("qr_page_index"),
        }
    if spans is None:
        spans = {"bandHint": "auto", "exactStrings": [], "addressSegments": [], "anchorLabels": [], "amounts": [], "hsnCodes": []}
    spans["anchorLabels"] = _append_learned_anchors(agent_name, list(spans.get("anchorLabels") or []), ctx)
    return spans


def discover_bill_categories(ctx: InvoiceWorkContext) -> List[str]:
    """Dynamically determine which category sub-agents this specific bill requires."""
    raw = ctx.raw_ocr_text or ""
    low = raw.lower()
    canon = ctx.canonical or {}
    cats: List[str] = ["supplier_identity", "buyer_direction", "invoice_header"]

    if (
        (ctx.qr_info or {}).get("einvoice")
        or (ctx.qr_info or {}).get("upi_meta")
        or canon.get("irn")
        or canon.get("ackNo")
        or canon.get("ackDate")
        or re.search(r"\b(?:irn|ack(?:nowledgement)?\.?\s*(?:no|date|dt)|e-?inv(?:oice)?)\b", low)
    ):
        cats.append("qr_authority")

    if len(ctx.page_texts) > 1 or re.search(r"page\s+\d+\s+of\s+[2-9]", low):
        cats.append("multipage_continuity")

    if "<table" in low or "|" in raw or re.search(r"\b(?:qty|quantity|pcs|box|qtls|rate|mrp|amount|item)\b", low):
        cats.append("line_items")

    if "hsn" in low or "sac" in low or re.search(r"\b\d{6,8}\b", raw):
        cats.append("hsn_classification")

    if re.search(r"\b(?:disc|discount|sch|scheme|free|credit\s*note|less\s*:)\b", low) or abs(float(canon.get("discountTotal") or canon.get("invoiceDiscount") or 0.0)) > 0.001:
        cats.append("discount_charges")

    if re.search(r"(?:round\s*[-]?\s*off|rounding)", low) or abs(float(canon.get("roundOff") or 0.0)) > 0.001:
        cats.append("round_off")

    if re.search(r"\b(?:cgst|sgst|utgst|igst|cess|tax\s*summary|taxable\s*value)\b", low):
        cats.append("tax_summary_slab")

    cats.append("totals_words")
    return cats


def initialize_base_parse(ctx: InvoiceWorkContext) -> None:
    """Build baseline canonical extraction once per invoice after Stage 2 OCR finishes."""
    qr_einv = (ctx.qr_info or {}).get("einvoice")
    qr_upi = (ctx.qr_info or {}).get("upi_meta")
    learned_rules: Optional[Dict[str, Any]] = None
    if ctx.memory_db:
        try:
            from ai_self_learning import lookup_layout_rules

            prelim_gstins = find_gstins_in_text(ctx.raw_ocr_text or "")
            cand_sup = next((g for g in prelim_gstins if g and g != (ctx.client_gstin or "").strip().upper()), "")
            lctx = lookup_layout_rules(
                str(ctx.memory_db),
                ctx.raw_ocr_text or "",
                supplier_gstin=cand_sup,
                client_gstin=ctx.client_gstin,
            )
            if lctx.get("rules"):
                learned_rules = lctx["rules"]
                ctx.agent_notes["_learnedRegionLabels"] = list(learned_rules.get("learnedRegionLabels") or [])
                ctx.agent_notes["_layoutMemory"] = {
                    "matched": True,
                    "matchType": lctx.get("matchType", ""),
                    "layoutHash": lctx.get("layoutHash", ""),
                    "learnedLabelCount": len(ctx.agent_notes["_learnedRegionLabels"]),
                }
        except Exception:
            learned_rules = None

    ctx.canonical = parse_document_text_to_canonical(
        ctx.raw_ocr_text,
        qr_einvoice=qr_einv,
        known_client_gstin=ctx.client_gstin,
        direction_hint=ctx.direction,
        qr_upi_meta=qr_upi,
        learned_rules=learned_rules,
        known_client_name=ctx.client_name,
        memory_db=str(ctx.memory_db or ""),
    )


def _agent_mem_load(ctx: InvoiceWorkContext, agent_name: str, gstin: str) -> Dict[str, Any]:
    if not ctx.memory_db or not gstin:
        return {}
    return load_agent_memory(ctx.memory_db, agent_name, gstin)


def _handle_qr_authority(ctx: InvoiceWorkContext, bus: PeerBus, directive: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    qr_einv = (ctx.qr_info or {}).get("einvoice") or {}
    qr_upi = (ctx.qr_info or {}).get("upi_meta") or {}
    canon = ctx.canonical or {}
    note: Dict[str, Any] = {
        "hasEinvoiceQr": bool(qr_einv),
        "hasUpiQr": bool(qr_upi),
        "irn": str(canon.get("irn") or qr_einv.get("Irn") or ""),
        "ackNo": str(canon.get("ackNo") or qr_einv.get("AckNo") or ""),
        "ackDate": str(canon.get("ackDate") or ""),
        "docNo": str(qr_einv.get("DocNo") or ""),
        "totInvVal": clean_num(qr_einv.get("TotInvVal")),
        "sellerGstin": str(qr_einv.get("SellerGstin") or ""),
        "buyerGstin": str(qr_einv.get("BuyerGstin") or ""),
    }
    if qr_einv:
        bus.publish("qr_authority", "supplier_identity", "qr_gstins", ctx.invoice_id, {"sellerGstin": note["sellerGstin"]}, ctx.pass_no)
        bus.publish("qr_authority", "buyer_direction", "qr_gstins", ctx.invoice_id, {"buyerGstin": note["buyerGstin"]}, ctx.pass_no)
        bus.publish("qr_authority", "invoice_header", "qr_header", ctx.invoice_id, {"docNo": note["docNo"], "docDt": qr_einv.get("DocDt")}, ctx.pass_no)
        bus.publish("qr_authority", "totals_words", "qr_total", ctx.invoice_id, {"totInvVal": note["totInvVal"]}, ctx.pass_no)
    return note


def _handle_supplier_identity(ctx: InvoiceWorkContext, bus: PeerBus, directive: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    seller = ctx.canonical.setdefault("seller", {"name": "", "gstin": "", "address": "", "pan": "", "pincode": ""})
    qr_hint = bus.latest_payload("supplier_identity", ctx.invoice_id, "qr_gstins")
    gstin_source = "OCR Text"
    if qr_hint.get("sellerGstin"):
        sg, ok, _ = repair_gstin(qr_hint["sellerGstin"])
        if ok:
            seller["gstin"] = sg
            gstin_source = "NIC e-Invoice QR"

    gstin = str(seller.get("gstin") or "")
    mem = _agent_mem_load(ctx, "supplier_identity", gstin)
    if mem.get("sellerName") and (not seller.get("name") or directive):
        seller["name"] = str(mem["sellerName"])
    if mem.get("sellerAddress") and not seller.get("address"):
        seller["address"] = str(mem["sellerAddress"])

    cleaned = _clean_party_name(str(seller.get("name") or ""))
    if cleaned:
        seller["name"] = cleaned

    if gstin:
        _, sg_ok, _ = repair_gstin(gstin)
        if not sg_ok or directive:
            for cand in find_gstins_in_text(ctx.raw_ocr_text):
                if cand != (ctx.canonical.get("buyer") or {}).get("gstin"):
                    cg, ok2, _ = repair_gstin(cand)
                    if ok2:
                        seller["gstin"] = cg
                        gstin = cg
                        break

    pan = str(seller.get("pan") or "").strip().upper()
    if len(pan) != 10 and len(gstin) == 15:
        pan = gstin[2:12]
        seller["pan"] = pan

    if seller.get("name") and seller.get("gstin"):
        ctx.learned_rules["supplier_identity"] = {
            "sellerName": seller["name"],
            "sellerAddress": str(seller.get("address") or ""),
            "sellerPan": pan,
        }
    bus.publish("supplier_identity", "broadcast", "seller_resolved", ctx.invoice_id, dict(seller), ctx.pass_no)
    addr_s = str(seller.get("address") or "")
    formula = (
        f"Seller='{seller.get('name', '')}' | GSTIN='{seller.get('gstin', '')}' ({gstin_source}) | "
        f"PAN='{pan}' | Address='{addr_s or 'Not printed'}' | MemoryUsed={bool(mem)}"
    )
    return {
        "sellerName": seller.get("name", ""),
        "sellerGstin": seller.get("gstin", ""),
        "sellerAddress": addr_s,
        "sellerPan": pan,
        "usedMemory": bool(mem),
        "formulaText": formula,
        "properties": {
            "sellerName": str(seller.get("name", "")),
            "sellerGstin": str(seller.get("gstin", "")),
            "sellerPan": pan,
            "sellerAddress": addr_s,
            "sellerPincode": str(seller.get("pincode") or ""),
            "useSupplierMemory": "true" if mem else "false",
        },
    }


def _handle_buyer_direction(ctx: InvoiceWorkContext, bus: PeerBus, directive: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    buyer = ctx.canonical.setdefault("buyer", {"name": "", "gstin": "", "address": "", "pan": "", "pincode": ""})
    seller_info = bus.latest_payload("buyer_direction", ctx.invoice_id, "seller_resolved")
    qr_hint = bus.latest_payload("buyer_direction", ctx.invoice_id, "qr_gstins")
    if qr_hint.get("buyerGstin"):
        bg, ok, _ = repair_gstin(qr_hint["buyerGstin"])
        if ok and bg != seller_info.get("gstin"):
            buyer["gstin"] = bg
    cleaned = _clean_party_name(str(buyer.get("name") or ""))
    if cleaned:
        buyer["name"] = cleaned
    if directive and ctx.client_gstin:
        cg, ok, _ = repair_gstin(ctx.client_gstin)
        if ok and (ctx.direction or "").lower() == "purchase" and not buyer.get("gstin"):
            buyer["gstin"] = cg
    s_g = str(seller_info.get("gstin") or "")
    b_g = str(buyer.get("gstin") or "")
    regime = "Inter-State (IGST)" if (len(s_g) >= 2 and len(b_g) >= 2 and s_g[:2] != b_g[:2]) else "Intra-State (CGST+SGST)"
    formula = f"Buyer='{buyer.get('name', '')}' | GSTIN='{b_g or 'Missing/URP'}' | Direction={ctx.direction} | Regime={regime}"
    return {
        "buyerName": buyer.get("name", ""),
        "buyerGstin": b_g,
        "buyerAddress": str(buyer.get("address") or ""),
        "formulaText": formula,
        "properties": {
            "buyerName": str(buyer.get("name", "")),
            "buyerGstin": b_g,
            "buyerAddress": str(buyer.get("address") or ""),
            "direction": str(ctx.direction or "Purchase"),
            "taxRegime": regime,
        },
    }


def _handle_invoice_header(ctx: InvoiceWorkContext, bus: PeerBus, directive: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    qr_hdr = bus.latest_payload("invoice_header", ctx.invoice_id, "qr_header")
    if qr_hdr.get("docNo") and not ctx.canonical.get("invoiceNumber"):
        ctx.canonical["invoiceNumber"] = str(qr_hdr["docNo"])
    if qr_hdr.get("docDt") and not ctx.canonical.get("invoiceDate"):
        from gst_parser import normalize_date
        norm_qdt = normalize_date(str(qr_hdr["docDt"]))
        if norm_qdt:
            ctx.canonical["invoiceDate"] = norm_qdt
    inv_no = str(ctx.canonical.get("invoiceNumber") or "")
    inv_dt = str(ctx.canonical.get("invoiceDate") or "")
    doc_t = str(ctx.canonical.get("documentType") or "Tax Invoice")
    pos = str(ctx.canonical.get("placeOfSupply") or "")
    formula = f"Doc='{doc_t}' | No='{inv_no}' | Date='{inv_dt or 'Missing'}' | PoS='{pos}'"
    return {
        "invoiceNumber": inv_no,
        "invoiceDate": inv_dt,
        "documentType": doc_t,
        "formulaText": formula,
        "properties": {
            "invoiceNumber": inv_no,
            "invoiceDate": inv_dt,
            "documentType": doc_t,
            "placeOfSupply": pos,
            "reverseCharge": "true" if ctx.canonical.get("reverseCharge") else "false",
        },
    }


def _handle_multipage_continuity(ctx: InvoiceWorkContext, bus: PeerBus, directive: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    page_count = max(1, len(ctx.page_texts))
    truncated_pages = [i + 1 for i, p in enumerate(ctx.page_texts) if p.count("<table") > p.count("</table>") or p.count("<tr>") > p.count("</tr>")]
    note = {
        "pageCount": page_count,
        "truncatedPages": truncated_pages,
        "formulaText": f"Pages={page_count} | TruncatedTables={truncated_pages or 'None'}",
    }
    bus.publish("multipage_continuity", "line_items", "multipage_state", ctx.invoice_id, note, ctx.pass_no)
    return note


def _handle_discount_charges(ctx: InvoiceWorkContext, bus: PeerBus, directive: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    rows = ctx.canonical.get("rows") or []
    disc_tot = round2(sum(float(r.get("discount") or 0.0) for r in rows))
    inv_disc = round2(float(ctx.canonical.get("invoiceDiscount") or 0.0))
    d_mode = str(ctx.canonical.get("discountMode") or "PreTax")
    ro = round2(float(ctx.canonical.get("roundOff") or 0.0))
    cn = round2(float(ctx.canonical.get("creditNoteTotal") or 0.0))
    ctx.canonical["discountTotal"] = disc_tot
    formula = f"LineDiscSum={disc_tot:.2f} | InvDisc={inv_disc:.2f} ({d_mode}) | CreditNote={cn:.2f}"
    note = {
        "discountTotal": disc_tot,
        "invoiceDiscount": inv_disc,
        "discountMode": d_mode,
        "roundOff": ro,
        "creditNoteTotal": cn,
        "formulaText": formula,
        "properties": {
            "invoiceDiscount": f"{inv_disc:.2f}",
            "discountMode": d_mode,
            "creditNoteTotal": f"{cn:.2f}",
        },
    }
    bus.publish("discount_charges", "line_items", "discount_summary", ctx.invoice_id, note, ctx.pass_no)
    bus.publish("discount_charges", "totals_words", "adjustments", ctx.invoice_id, note, ctx.pass_no)
    return note


def _handle_round_off(ctx: InvoiceWorkContext, bus: PeerBus, directive: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    ro = round2(float(ctx.canonical.get("roundOff") or 0.0))
    tx = round2(float(ctx.canonical.get("taxableTotal") or 0.0))
    tax = round2(
        float(ctx.canonical.get("cgstTotal") or 0.0)
        + float(ctx.canonical.get("sgstTotal") or 0.0)
        + float(ctx.canonical.get("igstTotal") or 0.0)
        + float(ctx.canonical.get("cessTotal") or 0.0)
    )
    cn = round2(float(ctx.canonical.get("creditNoteTotal") or 0.0))
    post_d = round2(float(ctx.canonical.get("invoiceDiscount") or 0.0)) if str(ctx.canonical.get("discountMode") or "").lower() == "posttax" else 0.0
    before_ro = round2(tx + tax - cn - post_d)
    formula = f"CalcBeforeRO={before_ro:.2f} + RoundOff={ro:+.2f} = {round2(before_ro + ro):.2f}"
    note = {
        "roundOff": ro,
        "formulaText": formula,
        "properties": {"roundOff": f"{ro:.2f}"},
    }
    bus.publish("round_off", "totals_words", "round_off_adjustment", ctx.invoice_id, note, ctx.pass_no)
    return note


def _handle_line_items(ctx: InvoiceWorkContext, bus: PeerBus, directive: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    rows = ctx.canonical.get("rows") or []
    rows_clean = []
    for r in rows:
        desc = str(r.get("description") or "").strip().lower()
        if desc in ("c-gst", "s-gst", "i-gst", "cgst", "sgst", "igst", "round off", "less: round off"):
            continue
        rows_clean.append(r)
    if len(rows_clean) != len(rows):
        ctx.canonical["rows"] = rows_clean
        rows = rows_clean

    row_tx_sum = round2(sum(float(r.get("taxable") or 0.0) for r in rows))
    tax_basis = str(ctx.canonical.get("taxBasis") or "Exclusive")
    free_cnt = sum(1 for r in rows if float(r.get("taxable") or 0.0) == 0.0 and float(r.get("lineTotal") or 0.0) == 0.0)
    bus.publish(
        "line_items",
        "hsn_classification",
        "rows_snapshot",
        ctx.invoice_id,
        {"rowCount": len(rows), "zeroRateCount": sum(1 for r in rows if float(r.get("gstRate") or 0.0) == 0.0)},
        ctx.pass_no,
    )
    formula = f"Rows={len(rows)} ({free_cnt} zero-value/free) | Sum(Taxable)={row_tx_sum:.2f} | Basis={tax_basis}"
    return {
        "rowCount": len(rows),
        "rowTaxableSum": row_tx_sum,
        "formulaText": formula,
        "properties": {"taxBasis": tax_basis, "rowCount": str(len(rows))},
    }


def _handle_hsn_classification(ctx: InvoiceWorkContext, bus: PeerBus, directive: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    rows = ctx.canonical.get("rows") or []
    seller_gstin = str((ctx.canonical.get("seller") or {}).get("gstin") or "")
    mem = _agent_mem_load(ctx, "hsn_classification", seller_gstin)
    hsn_rates = dict(mem.get("hsnRates") or {})

    # Apply remembered HSN->rate only when unambiguous AND not explicitly 0% in OCR / user-locked
    meta = ctx.canonical.get("_meta") or {}
    slabs_detail = meta.get("summary_slabs_detail") or []
    slab_rates = {float(s.get("rate", 0.0)) for s in slabs_detail}
    mixed_zero_hsn = 0.0 in slab_rates and len(slab_rates) > 1

    repaired = 0
    if not mixed_zero_hsn and hsn_rates:
        for r in rows:
            if r.get("_explicit_zero_rate") or r.get("lockGstRate"):
                continue
            h = re.sub(r"[^0-9]", "", str(r.get("hsnSac") or ""))
            if float(r.get("gstRate") or 0.0) == 0.0 and float(r.get("cgst") or 0.0) + float(r.get("sgst") or 0.0) + float(r.get("igst") or 0.0) == 0.0 and h in hsn_rates:
                r["gstRate"] = float(hsn_rates[h])
                r["gstRateSource"] = "supplier_memory"
                repaired += 1

    if rows and not mixed_zero_hsn:
        new_map = {}
        for r in rows:
            h = re.sub(r"[^0-9]", "", str(r.get("hsnSac") or ""))
            rt = float(r.get("gstRate") or 0.0)
            if 4 <= len(h) <= 8 and rt > 0:
                new_map[h] = rt
        if new_map:
            ctx.learned_rules["hsn_classification"] = {"hsnRates": new_map}

    bus.publish("hsn_classification", "tax_summary_slab", "hsn_rates_ready", ctx.invoice_id, {"repaired": repaired}, ctx.pass_no)
    rate_desc = ", ".join(f"{float(r.get('ocrRawGstRate', r.get('gstRate') or 0)):g}%->{float(r.get('gstRate') or 0):g}% ({r.get('gstRateSource') or 'ocr'})" for r in rows[:6])
    formula = f"HSNs={sum(1 for r in rows if r.get('hsnSac'))}/{len(rows)} | MemoryFilled={repaired} | [{rate_desc}]"
    return {
        "hsnCount": sum(1 for r in rows if r.get("hsnSac")),
        "repairedFromMemory": repaired,
        "formulaText": formula,
        "properties": {"autoFillZeroRate": "false" if mixed_zero_hsn else "true"},
    }


def _handle_tax_summary_slab(ctx: InvoiceWorkContext, bus: PeerBus, directive: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    rows = ctx.canonical.get("rows") or []
    cg_tot = float(ctx.canonical.get("cgstTotal") or 0.0)
    sg_tot = float(ctx.canonical.get("sgstTotal") or 0.0)
    ig_tot = float(ctx.canonical.get("igstTotal") or 0.0)
    ro_tot = float(ctx.canonical.get("roundOff") or 0.0)
    cn_tot = float(ctx.canonical.get("creditNoteTotal") or 0.0)
    meta = ctx.canonical.get("_meta") or {}

    if directive:
        inv_tot = float(ctx.canonical.get("invoiceTotal") or 0.0)
        hdr_tx = float(ctx.canonical.get("taxableTotal") or 0.0)
        excl_ok = hdr_tx > 0 and inv_tot > 0 and abs(round2(hdr_tx + cg_tot + sg_tot + ig_tot - cn_tot + ro_tot) - inv_tot) <= 1.50
        row_lt_tot = round2(sum(float(x.get("lineTotal") or 0.0) for x in rows))
        is_incl_doc = (
            not excl_ok
            and (
                str(ctx.canonical.get("taxBasis") or "").lower() == "inclusive"
                or bool(meta.get("table_is_incl"))
                or (inv_tot > 0 and row_lt_tot > 0 and abs(row_lt_tot - inv_tot) <= max(2.0, inv_tot * 0.015) and (cg_tot + sg_tot + ig_tot) > 0 and abs((row_lt_tot + cg_tot + sg_tot + ig_tot) - inv_tot) > 2.0)
            )
        )
        sg_doc = re.sub(r"[^A-Z0-9]", "", str((ctx.canonical.get("seller") or {}).get("gstin") or "").upper())
        bg_doc = re.sub(r"[^A-Z0-9]", "", str((ctx.canonical.get("buyer") or {}).get("gstin") or "").upper())
        is_interstate_doc = (
            (ig_tot > 0 and cg_tot == 0 and sg_tot == 0)
            or (len(sg_doc) == 15 and len(bg_doc) == 15 and sg_doc[:2] != bg_doc[:2])
        )
        for r in rows:
            if r.get("lockGstRate") or r.get("_explicit_zero_rate"):
                continue
            tx = float(r.get("taxable") or 0.0)
            lt = float(r.get("lineTotal") or 0.0)
            rt = float(r.get("gstRate") or 0.0)
            rtax = round2(float(r.get("cgst") or 0.0) + float(r.get("sgst") or 0.0) + float(r.get("igst") or 0.0))
            if rt == 0.0 and tx > 0 and rtax > 0:
                est = (rtax / tx) * 100.0
                for std in (3.0, 5.0, 12.0, 18.0, 28.0):
                    if abs(est - std) <= 0.6:
                        r["gstRate"] = std
                        r["gstRateSource"] = "tax_derived"
                        break
            elif rt > 0 and tx > 0 and rtax == 0.0:
                if is_incl_doc and lt > 0 and abs(tx - lt) <= 0.02:
                    raw_tx = round2(lt / (1.0 + rt / 100.0))
                    if is_interstate_doc:
                        r["taxable"] = raw_tx
                        r["igst"] = round2(lt - raw_tx)
                    else:
                        half = round2((lt - raw_tx) / 2.0)
                        r["cgst"] = half
                        r["sgst"] = half
                        r["taxable"] = round2(lt - 2.0 * half)
                elif is_interstate_doc:
                    r["igst"] = round2(tx * rt / 100.0)
                    r["lineTotal"] = round2(tx + r["igst"])
                else:
                    half = round2(tx * rt / 200.0)
                    r["cgst"] = half
                    r["sgst"] = half
                    r["lineTotal"] = round2(tx + 2.0 * half)
        if rows and inv_tot > 0:
            row_tx_s = round2(sum(float(x.get("taxable") or 0.0) for x in rows))
            row_cg_s = round2(sum(float(x.get("cgst") or 0.0) for x in rows))
            row_sg_s = round2(sum(float(x.get("sgst") or 0.0) for x in rows))
            row_ig_s = round2(sum(float(x.get("igst") or 0.0) for x in rows))
            cur_sum = round2(float(ctx.canonical.get("taxableTotal") or 0.0) + cg_tot + sg_tot + ig_tot)
            new_sum = round2(row_tx_s + row_cg_s + row_sg_s + row_ig_s)
            if abs(new_sum - inv_tot) <= 1.5 and abs(new_sum - inv_tot) + 0.5 < abs(cur_sum - inv_tot):
                ctx.canonical["taxableTotal"] = row_tx_s
                ctx.canonical["cgstTotal"] = row_cg_s
                ctx.canonical["sgstTotal"] = row_sg_s
                ctx.canonical["igstTotal"] = row_ig_s
                cg_tot, sg_tot, ig_tot = row_cg_s, row_sg_s, row_ig_s

    slabs = build_gst_slabs(rows)
    ctx.canonical["slabs"] = slabs
    basis = str(ctx.canonical.get("taxBasis") or ("Inclusive" if meta.get("table_is_incl") else "Exclusive"))
    tx_tot = float(ctx.canonical.get("taxableTotal") or 0.0)
    slab_txt = "; ".join(f"{s['gstRate']:g}%: tx={s['taxable']:.2f}, tax={s['combinedTax']:.2f}" for s in slabs)
    formula = f"Mode={basis} | Taxable={tx_tot:.2f} | CGST={cg_tot:.2f} + SGST={sg_tot:.2f} + IGST={ig_tot:.2f} | Slabs=[{slab_txt}]"
    bus.publish(
        "tax_summary_slab",
        "totals_words",
        "slab_totals",
        ctx.invoice_id,
        {
            "taxableTotal": tx_tot,
            "cgstTotal": cg_tot,
            "sgstTotal": sg_tot,
            "igstTotal": ig_tot,
            "slabCount": len(slabs),
        },
        ctx.pass_no,
    )
    return {
        "slabCount": len(slabs),
        "slabs": [(s["gstRate"], s["taxable"]) for s in slabs],
        "formulaText": formula,
        "properties": {"taxBasis": basis},
    }


def _handle_totals_words(ctx: InvoiceWorkContext, bus: PeerBus, directive: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    qr_tot_msg = bus.latest_payload("totals_words", ctx.invoice_id, "qr_total")
    adj_msg = bus.latest_payload("totals_words", ctx.invoice_id, "adjustments")
    slab_msg = bus.latest_payload("totals_words", ctx.invoice_id, "slab_totals")

    plain = re.sub(r"<[^>]+>", " ", ctx.raw_ocr_text or "")
    words_val = extract_amount_in_words(plain)
    inv_tot = float(ctx.canonical.get("invoiceTotal") or 0.0)

    if qr_tot_msg.get("totInvVal", 0.0) > 0 and inv_tot <= 0:
        inv_tot = float(qr_tot_msg["totInvVal"])
        ctx.canonical["invoiceTotal"] = round2(inv_tot)

    tx = float(ctx.canonical.get("taxableTotal") or 0.0)
    tax = round2(
        float(ctx.canonical.get("cgstTotal") or 0.0)
        + float(ctx.canonical.get("sgstTotal") or 0.0)
        + float(ctx.canonical.get("igstTotal") or 0.0)
        + float(ctx.canonical.get("cessTotal") or 0.0)
    )
    cn = float(adj_msg.get("creditNoteTotal", ctx.canonical.get("creditNoteTotal") or 0.0))
    ro = float(adj_msg.get("roundOff", ctx.canonical.get("roundOff") or 0.0))
    expected = round2(tx + tax - cn + ro)
    if directive and tx > 0:
        if words_val and abs(words_val - expected) <= 0.15 and abs(inv_tot - expected) > 0.25:
            ctx.canonical["invoiceTotal"] = words_val
            inv_tot = words_val

    formula = f"{tx:.2f} + {tax:.2f} - {cn:.2f} + ({ro:+.2f}) = {expected:.2f} vs Printed={inv_tot:.2f}" + (
        f" | Words={words_val:.2f}" if words_val else ""
    )
    return {
        "invoiceTotal": round2(inv_tot),
        "amountInWords": round2(words_val) if words_val else 0.0,
        "slabTaxable": slab_msg.get("taxableTotal", 0.0),
        "formulaText": formula,
        "properties": {"invoiceTotal": f"{inv_tot:.2f}", "amountInWords": f"{round2(words_val or 0.0):.2f}"},
    }


for _name, _fn in (
    ("qr_authority", _handle_qr_authority),
    ("supplier_identity", _handle_supplier_identity),
    ("buyer_direction", _handle_buyer_direction),
    ("invoice_header", _handle_invoice_header),
    ("multipage_continuity", _handle_multipage_continuity),
    ("discount_charges", _handle_discount_charges),
    ("round_off", _handle_round_off),
    ("line_items", _handle_line_items),
    ("hsn_classification", _handle_hsn_classification),
    ("tax_summary_slab", _handle_tax_summary_slab),
    ("totals_words", _handle_totals_words),
):
    REGISTRY.register(_name, _fn)


def persist_learned_agent_memories(ctx: InvoiceWorkContext) -> List[str]:
    """Persist per-agent learned rules only after AuditorAgent confirms `fully_balanced`."""
    saved: List[str] = []
    if not ctx.memory_db:
        return saved
    gstin = str((ctx.canonical.get("seller") or {}).get("gstin") or "").strip().upper()
    if not gstin:
        return saved
    for agent_name, rules in ctx.learned_rules.items():
        if rules and save_agent_memory(ctx.memory_db, agent_name, gstin, rules):
            saved.append(agent_name)
    return saved
