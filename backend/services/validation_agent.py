"""Evaluate approved company constraints, source reconciliations and accounting checks.

Each check runs against a single period. Optional model review receives the approved
graph and a digest of these results. A check score describes the rules evaluated.
"""
from __future__ import annotations

import hashlib
import json
import operator
import re
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from typing import List, Dict, Any

import anthropic
from sqlalchemy.orm import Session, joinedload

from backend.config import ANTHROPIC_API_KEY, LLM_MODEL
from backend.database import (
    Period, File as FileModel, BusinessRecord,
    JournalEntry, StatementLine, FinancialStatement,
    AgentValidation, EntityDesign, RawRecord,
)

from backend.services.accounting_mapper import DEFAULT_ACCOUNTS
from backend.services.ontology_review import active_design, review_state
from backend.services.record_extractor import parse_posting_date
from backend.services.validation_references import evaluate_references

STANDARD = "TFRS for SMEs"


# ── Public entry point ──────────────────────────────────────────────────────
def run_validation_agent(db: Session, period_id: int) -> Dict[str, Any]:
    """Reconcile current findings in the caller's transaction."""
    period = db.get(Period, period_id)
    if not period:
        return {"period_id": period_id, "error": "Period not found", "findings": []}
    ctx = _load_context(db, period_id)
    process_findings, _ = evaluate_references(ctx)
    findings = [
        *process_findings,
        *_check_constraints(ctx),
        *_check_source_coverage(ctx),
        *_check_revenue_recognition(ctx),
        *_check_inventory_valuation(ctx),
        *_check_cutoff(ctx, period),
        *_check_completeness(ctx),
        *_check_classification(ctx),
    ]
    _link_record_evidence(findings, ctx)
    findings = list({(f["source"], f["rule_code"], f["evidence"].get("scope", "")): f for f in findings}.values())
    rule_count = len(findings)
    model_status = "not_configured"
    if ANTHROPIC_API_KEY:
        try:
            findings.extend(_llm_agent_pass(ctx, findings))
            model_status = "completed"
        except Exception:
            model_status = "unavailable"
    _persist_findings(db, period_id, findings)
    return {
        "period_id": period_id, "standard": STANDARD, "findings_total": len(findings),
        "rule_findings": rule_count, "agent_findings": len(findings) - rule_count,
        "summary": summarize_findings(findings), "llm_used": model_status == "completed",
        "model_status": model_status,
    }


def _persist_findings(db, period_id, findings):
    existing = defaultdict(list)
    for row in db.query(AgentValidation).filter_by(period_id=period_id).order_by(AgentValidation.id):
        scope = (row.evidence or {}).get("scope", "")
        existing[(row.source, row.rule_code, scope)].append(row)
    for finding in findings:
        key = (finding["source"], finding["rule_code"], finding["evidence"].get("scope", ""))
        candidates = existing.pop(key, [])
        # Older builds wrote another open copy after every acknowledged finding.
        row = next((r for r in candidates if r.ack_status != "open"), None)
        row = row or (candidates[0] if candidates else AgentValidation(period_id=period_id, sequence=3))
        for duplicate in candidates:
            if duplicate is not row:
                db.delete(duplicate)
        if row.id and (row.status != finding["status"] or (row.source == "agent" and row.finding != finding["finding"]) or
                       _material_evidence(row.evidence) != _material_evidence(finding["evidence"])):
            row.ack_status = "open"
        for field, value in finding.items():
            setattr(row, field, value)
        db.add(row)
        finding["ack_status"] = row.ack_status or "open"
    for rows in existing.values():
        for row in rows:
            db.delete(row)
    db.flush()


def _material_evidence(value):
    # Reposting can allocate new record and journal IDs for the same source rows.
    if isinstance(value, dict):
        return {k: _material_evidence(v) for k, v in value.items()
                if k not in {"record_id", "record_ids", "id", "entry_id"}}
    if isinstance(value, list):
        return [_material_evidence(item) for item in value]
    return value


def _source_context(db: Session, period_id: int) -> Dict[str, Any]:
    files = db.query(FileModel).options(joinedload(FileModel.interpretation)).filter_by(period_id=period_id).all()
    meanings = {f.id: f.interpretation.payload for f in files
                if f.interpretation and f.interpretation.status == "approved"}
    names = {f.id: f.filename for f in files}
    records = [{"id": r.id, "file_id": r.file_id, "record_type": r.record_type,
                "date": r.date, "amount": r.amount or 0.0, "nd": r.normalized_data or {},
                "raw_record_id": r.raw_record_id}
               for r in db.query(BusinessRecord).filter(BusinessRecord.file_id.in_(list(names)))
                          .order_by(BusinessRecord.file_id, BusinessRecord.id)]
    record_lookup = {(r["file_id"], r["raw_record_id"]): r["id"] for r in records}
    raw_by_file = defaultdict(list)
    for raw in db.query(RawRecord).filter(RawRecord.file_id.in_(list(names))).order_by(RawRecord.file_id, RawRecord.row_number, RawRecord.id):
        raw_by_file[raw.file_id].append({
            "file_id": raw.file_id, "filename": names[raw.file_id], "raw_record_id": raw.id,
            "source_row": raw.row_number + 1 if raw.row_number is not None else None,
            "record_id": record_lookup.get((raw.file_id, raw.id)), "data": raw.raw_data or {},
        })
    designs, relations = active_design(db, period_id, [f.interpretation for f in files if f.interpretation])
    return {"records": records, "designs": designs, "relations": relations,
            "file_types": {f.effective_kind for f in files},
            "meanings": meanings, "raw_by_file": raw_by_file,
            "approved_row_meanings": [
                {"file_id": fid, "entity": m["entity_key"], "kind": m["record_kind"],
                 "fields": {b["source_column"]: b.get("role") or b["attribute"] for b in m["fields"]}}
                for fid, m in meanings.items()]}


def period_reference_links(db: Session, period_id: int):
    """Resolve only explicitly bound, unique references in the approved graph."""
    constraints = db.query(EntityDesign.constraints).filter_by(period_id=period_id)
    if not any(isinstance(value, dict) and value.get("references") for (value,) in constraints):
        return []
    if review_state(db, period_id)["status"] != "approved":
        return []
    return evaluate_references(_source_context(db, period_id))[1]


def _load_context(db: Session, period_id: int):
    context = _source_context(db, period_id)
    journals = [{"id": je.id, "date": je.date, "description": je.description,
                 "source_record_id": je.source_record_id,
                 "lines": [{"account_code": l.account_code, "account_name": l.account_name,
                            "debit": l.debit or 0.0, "credit": l.credit or 0.0} for l in je.lines]}
                for je in db.query(JournalEntry).options(joinedload(JournalEntry.lines))
                            .filter_by(period_id=period_id).order_by(JournalEntry.id)]
    stmt_lines = [{"statement_type": fs.statement_type, "line_name": sl.line_name, "amount": sl.amount or 0,
                   "account_code": sl.account_code, "line_type": sl.line_type}
                  for sl, fs in db.query(StatementLine, FinancialStatement).join(FinancialStatement)
                                  .filter(FinancialStatement.period_id == period_id)]
    return {**context, "journals": journals, "statement_lines": stmt_lines}


# ── Layer 1: deterministic TFRS-for-SMEs rule checks ────────────────────────
def _f(rule_code, rule_name, section_ref, category, status, severity,
       finding, recommendation="", affected=None, evidence=None, conf=0.95):
    return {
        "standard": STANDARD, "section_ref": section_ref,
        "rule_code": rule_code, "rule_name": rule_name, "category": category,
        "status": status, "severity": severity,
        "finding": finding, "recommendation": recommendation,
        "affected_entities": affected or [], "evidence": evidence or {},
        "confidence": conf, "source": "rule",
    }


_COMPARISON = re.compile(r"^([^\W\d]\w*)\s*(<=|>=|==|!=|<|>)\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))$")
_OPS = {"<": operator.lt, "<=": operator.le, ">": operator.gt,
        ">=": operator.ge, "==": operator.eq, "!=": operator.ne}


def _present(value):
    return value is not None and (not isinstance(value, str) or bool(value.strip()))


def _numeric_test(value, op, threshold):
    try:
        number = Decimal(str(value).strip())
        return number.is_finite() and _OPS[op](number, threshold)
    except (InvalidOperation, ValueError):
        return False


def _source_evidence(raw, column=None):
    result = {k: v for k, v in raw.items() if k != "data"}
    if column is not None:
        result.update(source_column=column, value=raw["data"].get(column))
    return result


def _declared_checks(constraints):
    """Each primary key is a required, unique attribute. Other required/unique fields are independent."""
    if not isinstance(constraints, dict):
        yield "UNSUPPORTED", "", str(constraints), None
        return
    pk = constraints.get("primary_key")
    for key, code in (("required", "REQUIRED"), ("unique", "UNIQUE"), ("value_rules", "VALUE")):
        values = constraints.get(key) or []
        values = values if isinstance(values, list) else [values]
        if pk and code != "VALUE":
            values = [pk, *values]
        seen = set()
        for item in values:
            if not isinstance(item, str) or not item.strip():
                yield "UNSUPPORTED", "", str(item), None
                continue
            item = item.strip()
            if item in seen:
                continue
            seen.add(item)
            if code != "VALUE":
                yield code, item, item, None
                continue
            match = _COMPARISON.fullmatch(item)
            if match:
                field, op, bound = match.groups()
                yield code, field, item, (op, Decimal(bound))
            else:
                yield "UNSUPPORTED", "", item, None
    for key in sorted(set(constraints) - {"primary_key", "required", "unique", "value_rules", "references"}):
        yield "UNSUPPORTED", "", key, None


def _check_constraints(ctx):
    out = []
    for design in ctx["designs"]:
        entity = design.entity_key
        columns = {fid: {field["attribute"]: field["source_column"] for field in meaning["fields"]}
                   for fid, meaning in ctx["meanings"].items() if meaning["entity_key"] == entity}
        if not design.constraints:
            continue
        if not columns:
            # A master or related node without source row bindings cannot be tested row-by-row.
            out.append(_constraint_finding(entity, "SCOPE", "row bindings", "not_checked",
                       "No approved source maps one row to this entity.", {}))
            continue
        for code, field, declaration, numeric in _declared_checks(design.constraints):
            if code == "UNSUPPORTED":
                out.append(_constraint_finding(entity, code, declaration, "not_checked",
                           "This declaration requires manual review.", {}))
                continue
            missing = [fid for fid, mapping in columns.items() if field not in mapping]
            if missing:
                out.append(_constraint_finding(entity, code + "_UNBOUND", declaration, "not_checked",
                           f"The approved field {field!r} is unbound in {len(missing)} source(s).",
                           {"file_ids": missing}))
            checked = 0
            invalid = []
            values = defaultdict(list)
            for fid, mapping in columns.items():
                if field not in mapping:
                    continue
                col = mapping[field]
                for raw in ctx["raw_by_file"][fid]:
                    value = raw["data"].get(col)
                    if code != "REQUIRED" and not _present(value):
                        continue
                    checked += 1
                    if code == "UNIQUE":
                        # Column values from the same field in CSV and Excel should compare alike.
                        values[str(value).strip()].append((raw, col))
                    elif (code == "REQUIRED" and not _present(value)) or (
                            code == "VALUE" and not _numeric_test(value, *numeric)):
                        invalid.append((raw, col))
            if code == "UNIQUE":
                invalid = [pair for batch in values.values() if len(batch) > 1 for pair in batch]
            if checked or len(missing) < len(columns):
                status = "fail" if invalid else ("pass" if checked else "not_checked")
                text = (f"{len(invalid)} of {checked} evaluated source rows violate this constraint."
                        if invalid else f"{checked} source rows evaluated.")
                out.append(_constraint_finding(entity, code, declaration, status, text, {
                    "checked": checked, "count": len(invalid),
                    "source_digest": hashlib.sha256(json.dumps(
                        [(r["raw_record_id"], c, r["data"].get(c)) for r, c in invalid],
                        ensure_ascii=False, default=str).encode()).hexdigest(),
                    "rows": [_source_evidence(raw, col) for raw, col in invalid[:25]],
                }))
    return out


def _constraint_finding(entity, code, declaration, status, text, evidence):
    finding = _f("ONTOLOGY_" + code, f"{entity} · {declaration}", "Approved entity design", "ontology",
                 status, "warning" if status == "fail" else "info", text,
                 "Review the source row or revise the entity constraint." if status != "pass" else "",
                 affected=[entity], evidence={"scope": json.dumps([entity, code, declaration]),
                                               "constraint": declaration, **evidence}, conf=1.0)
    finding["standard"] = "Company ontology"
    return finding


def _link_record_evidence(findings, ctx):
    raw_for = {raw["record_id"]: raw for rows in ctx["raw_by_file"].values()
               for raw in rows if raw["record_id"] is not None}
    record_by_id = {r["id"]: r for r in ctx["records"]}
    keys = {d.entity_key for d in ctx["designs"]}
    for finding in findings:
        if finding["category"] in {"ontology", "process"}:
            continue
        ev = finding["evidence"]
        ids = ev.get("record_ids", [])
        role = ev.pop("role", None)
        entities = set()
        rows = []
        for rid in ids:
            record = record_by_id.get(rid)
            if not record:
                continue
            meaning = ctx["meanings"].get(record["file_id"], {})
            entity = meaning.get("entity_key")
            if entity:
                entities.add(entity)
            raw = raw_for.get(rid)
            if raw:
                column = next((field["source_column"] for field in meaning.get("fields", [])
                               if role and field.get("role") == role), None)
                rows.append(_source_evidence(raw, column))
        finding["affected_entities"] = sorted(entities | (keys & set(finding["affected_entities"])))
        if rows:
            ev["rows"] = rows


def _check_source_coverage(ctx):
    results = []
    for fid, meaning in ctx["meanings"].items():
        # The extractors skip blank or zero invoice/sale amounts. Retain their
        # original cells for review even though no business-record ID exists.
        role = {"sales": "sales_amount", "purchase": "total_amount"}.get(meaning["record_kind"])
        if not role:
            continue
        skipped = [raw for raw in ctx["raw_by_file"][fid] if raw["record_id"] is None]
        if not skipped:
            continue
        col = next((field["source_column"] for field in meaning["fields"] if field.get("role") == role), None)
        finding = _f("SOURCE_UNEXTRACTED", "Source rows without an accounting record", "Approved source meaning",
                     "ontology", "warning", "warning",
                     f"{len(skipped)} source row(s) produced no {meaning['record_kind']} record.",
                     "Review the original amounts and decide whether these rows belong in the books.",
                     affected=[meaning["entity_key"]],
                     evidence={"scope": str(fid), "count": len(skipped), "role": role,
                               "rows": [_source_evidence(raw, col) for raw in skipped[:25]]})
        finding["standard"] = "Company ontology"
        results.append(finding)
    return results


def _check_revenue_recognition(ctx) -> List[Dict]:
    """TFRS for SMEs Section 23 — Revenue.  Revenue is recognised when the
    significant risks and rewards have transferred and the amount can be
    measured reliably."""
    out = []
    sales = [r for r in ctx["records"] if r["record_type"] == "SalesTransaction"]
    if not sales:
        return out

    # 23.a — every sale must carry a recognition date
    no_date = [r["id"] for r in sales if parse_posting_date(r.get("date")) is None]
    if no_date:
        out.append(_f(
            "REV_NO_DATE", "Sales without a recognition date",
            "Section 23 Revenue", "revenue", "fail", "critical",
            f"{len(no_date)} sales record(s) have no transaction date, so the "
            f"period in which revenue should be recognised cannot be determined.",
            "Add a transaction/recognition date to every sales row before posting.",
            affected=["SalesTxn"], evidence={"record_ids": no_date[:25], "count": len(no_date), "role": "date"},
        ))

    # 23.b — zero / negative amounts cannot be reliably-measured revenue
    bad_amt = [r["id"] for r in sales
               if (r["nd"].get("sales_amount", r["amount"]) or 0) <= 0]
    if bad_amt:
        out.append(_f(
            "REV_NON_POSITIVE", "Sales with zero or negative amount",
            "Section 23 Revenue", "revenue", "fail", "critical",
            f"{len(bad_amt)} sales record(s) have a zero or negative amount — "
            f"revenue cannot be measured reliably.",
            "Investigate these rows; reclassify refunds/returns as contra-revenue.",
            affected=["SalesTxn"], evidence={"record_ids": bad_amt[:25], "count": len(bad_amt), "role": "sales_amount"},
        ))

    # 23.c — every recognised sale should generate a journal entry
    sale_ids = {r["id"] for r in sales}
    journaled = {j["source_record_id"] for j in ctx["journals"] if j["source_record_id"]}
    unposted = sorted(sale_ids - journaled)
    if unposted:
        out.append(_f(
            "REV_UNPOSTED", "Recognised sales not posted to the ledger",
            "Section 23 Revenue", "completeness", "fail", "critical",
            f"{len(unposted)} sales record(s) were extracted but no journal "
            f"entry was created. Review the source amount and posting eligibility.",
            "Re-run the mapping stage; confirm the accounting mapper handles "
            "every sales record type.",
            affected=["SalesTxn", "Journal"],
            evidence={"record_ids": unposted[:25], "count": len(unposted)},
        ))
    else:
        out.append(_f(
            "REV_POSTED_OK", "All recognised sales are posted",
            "Section 23 Revenue", "completeness", "pass", "info",
            f"All {len(sales)} sales records have a corresponding journal entry.",
            evidence={"record_ids": sorted(sale_ids)[:25], "count": len(sales), "role": "sales_amount"}, conf=0.99,
        ))
    return out


def _check_inventory_valuation(ctx) -> List[Dict]:
    """TFRS for SMEs Section 13 — Inventories.  Measured at the lower of cost
    and estimated selling price less costs to complete and sell (NRV)."""
    out = []
    inv = [r for r in ctx["records"] if r["record_type"] == "InventoryMovement"]
    sales = [r for r in ctx["records"] if r["record_type"] == "SalesTransaction"]

    if not inv:
        return out
    prices = defaultdict(list)
    costs = defaultdict(list)
    for r in sales:
        nd = r["nd"]
        if nd.get("sku_id") and (nd.get("quantity_sold") or 0) > 0 and (nd.get("sales_amount") or 0) > 0:
            prices[nd["sku_id"]].append((nd["sales_amount"] / nd["quantity_sold"], r["id"]))
    # Use all observed sales for the SKU; this is a screening signal, not an NRV estimate.
    max_prices = {sku: max(values) for sku, values in prices.items()}
    above, negative = [], []
    for r in inv:
        nd = r["nd"]
        sku, cost = nd.get("sku_id"), nd.get("unit_cost") or 0
        if sku and cost > 0:
            costs[sku].append((cost, r["id"]))
            if sku in max_prices and cost > max_prices[sku][0]:
                above.append((r["id"], max_prices[sku][1]))
        if nd.get("ending_stock") is not None and nd["ending_stock"] < 0:
            negative.append(r["id"])
    if above:
        out.append(_f("INV_NRV", "Unit cost exceeds observed selling prices", "Section 13 Inventories",
                      "inventory", "warning", "warning", f"{len(above)} cost observation(s) exceed all "
                      "positive unit selling prices recorded for their SKU.",
                      "Review comparable sales and costs to complete and sell before deciding on a write-down.",
                      evidence={"record_ids": [rid for pair in above[:12] for rid in pair], "count": len(above)}))
    inconsistent = []
    for batch in costs.values():
        lo, hi = min(batch), max(batch)
        if hi[0] / lo[0] > 1.5:
            inconsistent.append((lo[1], hi[1]))
    if inconsistent:
        out.append(_f("INV_COST_CONSISTENCY", "Unit cost spread exceeds 50%", "Section 13 Inventories",
                      "inventory", "warning", "warning", f"{len(inconsistent)} SKU(s) have unit costs varying "
                      "by more than 50% during this period.", "Check the source units and costing method.",
                      evidence={"record_ids": [rid for pair in inconsistent[:12] for rid in pair],
                                "role": "unit_cost", "count": len(inconsistent)}))
    if negative:
        out.append(_f("INV_NEGATIVE", "Negative reported ending stock", "Section 13 Inventories", "inventory",
                      "fail", "critical", f"{len(negative)} inventory row(s) report negative ending stock.",
                      "Reconcile the quantities to the source inventory ledger.",
                      evidence={"record_ids": negative[:25], "count": len(negative), "role": "ending_stock"}))
    if not any((above, inconsistent, negative)):
        closing = [r["id"] for r in inv if r["nd"].get("ending_stock") is not None]
        if closing:
            out.append(_f("INV_OK", "Reported closing quantities are non-negative", "Section 13 Inventories",
                          "inventory", "pass", "info", f"{len(closing)} reported closing quantities were checked.",
                          evidence={"record_ids": closing[:25], "count": len(closing), "role": "ending_stock"}))
        else:
            out.append(_f("INV_NO_CLOSE", "Closing quantities unavailable", "Section 13 Inventories",
                          "inventory", "not_checked", "info", "No reported closing quantities were available to check."))
    return out


def _check_cutoff(ctx, period) -> List[Dict]:
    """Period cut-off — transactions must be recorded in the period in which
    they occur (TFRS for SMEs Section 2 accrual basis)."""
    out = []
    start, end = parse_posting_date(period.start_date), parse_posting_date(period.end_date)
    if not start or not end or start > end:
        return out
    transactions = [r for r in ctx["records"]
                    if r["record_type"] in {"SalesTransaction", "SupplierInvoice", "InventoryMovement"}]
    dated = [(r["id"], parse_posting_date(r["date"])) for r in transactions]
    invalid = [rid for rid, d in dated if d is None]
    before = [rid for rid, d in dated if d and d < start]
    after = [rid for rid, d in dated if d and d > end]
    for code, ids, issue, status in (("CUTOFF_UNDATED", invalid, "have no usable date", "warning"),
                                     ("CUTOFF_OUTSIDE", before, "precede the period start", "warning"),
                                     ("CUTOFF_FUTURE", after, "follow the period end", "fail")):
        if ids:
            out.append(_f(code, "Check transaction dates", "Section 2 Accrual basis", "cutoff", status,
                          "critical" if status == "fail" else "warning",
                          f"{len(ids)} transaction(s) {issue}.", "Verify source dates and reporting boundaries.",
                          evidence={"record_ids": ids[:25], "count": len(ids), "role": "date",
                                    "period": [start.isoformat(), end.isoformat()]}))
    if transactions and not out:
        out.append(_f("CUTOFF_OK", "Recorded dates fall within the period", "Section 2 Accrual basis",
                      "cutoff", "pass", "info", f"All {len(transactions)} transaction dates fall between "
                      f"{start} and {end}.", evidence={"count": len(transactions)}))
    return out


def _check_completeness(ctx) -> List[Dict]:
    """Double-entry completeness — every journal entry must balance and the
    trial balance as a whole must balance (TFRS for SMEs Section 2)."""
    out = []
    journals = ctx["journals"]
    if not journals:
        expected = [r["id"] for r in ctx["records"] if r["record_type"] in {"SalesTransaction", "SupplierInvoice"}
                    or (r["record_type"] == "InventoryMovement" and (r["nd"].get("quantity_waste") or 0) > 0
                        and (r["nd"].get("unit_cost") or 0) > 0)]
        if not expected:
            return []
        out.append(_f(
            "COMPLETE_NO_JOURNALS", "No journal entries for the period",
            "Section 2 Accrual basis", "completeness", "fail", "critical",
            "The period has data but no journal entries were posted — no "
            "financial statements can be produced.",
            "Run the full pipeline; check the accounting mapper.",
            affected=["Journal"], evidence={"record_ids": expected[:25], "count": len(expected)},
        ))
        return out

    unbalanced = []
    total_debit = total_credit = 0.0
    for j in journals:
        d = sum(l["debit"] for l in j["lines"])
        c = sum(l["credit"] for l in j["lines"])
        total_debit += d
        total_credit += c
        if abs(d - c) > 0.01:
            unbalanced.append({"entry_id": j["id"], "debit": round(d, 2),
                               "credit": round(c, 2)})
    if unbalanced:
        out.append(_f(
            "COMPLETE_UNBALANCED_ENTRY", "Unbalanced journal entries",
            "Section 2 Accrual basis", "completeness", "fail", "critical",
            f"{len(unbalanced)} journal entry(ies) do not balance (debit != "
            f"credit) — the books cannot be relied upon.",
            "Fix the accounting mapping for the affected source records.",
            affected=["Journal", "Account"],
            evidence={"entries": unbalanced[:20], "count": len(unbalanced)},
        ))
    if abs(total_debit - total_credit) > 0.01:
        out.append(_f(
            "COMPLETE_TB_IMBALANCE", "Trial balance does not balance",
            "Section 2 Accrual basis", "completeness", "fail", "critical",
            f"Total debits ({total_debit:,.2f}) do not equal total credits "
            f"({total_credit:,.2f}); difference {total_debit - total_credit:,.2f}.",
            "Resolve the unbalanced entries above; the trial balance must net "
            "to zero before statements are issued.",
            affected=["Account", "Journal"],
            evidence={"total_debit": round(total_debit, 2),
                      "total_credit": round(total_credit, 2),
                      "difference": round(total_debit - total_credit, 2)},
        ))
    else:
        out.append(_f(
            "COMPLETE_TB_OK", "Trial balance balances",
            "Section 2 Accrual basis", "completeness", "pass", "info",
            f"Total debits equal total credits ({total_debit:,.2f}); "
            f"double-entry integrity holds across {len(journals)} entries.",
            conf=0.99,
        ))
    return out


def _check_classification(ctx) -> List[Dict]:
    """Statement classification — every posted account must land on a
    statement (TFRS for SMEs Section 3-8 presentation)."""
    out = []
    posted_codes = set()
    for j in ctx["journals"]:
        for l in j["lines"]:
            if l["account_code"]:
                posted_codes.add(l["account_code"])
    classified = {sl["account_code"] for sl in ctx["statement_lines"] if sl["account_code"]}
    # Balance-sheet lines are derived on demand. Only inspect saved income lines for
    # accounts mapped to that statement; still surface entirely unmapped codes.
    unclassified = sorted(c for c in posted_codes if c not in classified
                          and DEFAULT_ACCOUNTS.get(c, {}).get("statement") != "BS")
    # Only meaningful once statements exist
    if ctx["statement_lines"] and unclassified:
        out.append(_f(
            "CLASS_UNMAPPED", "Posted accounts missing from the statements",
            "Section 3 Financial statement presentation", "classification",
            "warning", "warning",
            f"{len(unclassified)} account code(s) appear in journal lines but "
            f"on no financial statement line — they are silently dropped.",
            "Map every GL account to a statement category (asset / liability / "
            "equity / income / expense).",
            affected=["Account"],
            evidence={"account_codes": unclassified[:30], "count": len(unclassified)},
        ))
    elif ctx["statement_lines"] and posted_codes:
        out.append(_f(
            "CLASS_OK", "All posted accounts are classified",
            "Section 3 Financial statement presentation", "classification",
            "pass", "info",
            "All posted accounts have an income-statement line or a balance-sheet mapping.",
            conf=0.96,
        ))
    return out


# ── Layer 2: native LLM agent reasoning over the SQ2 graph ──────────────────
_AGENT_PROMPT = """You are a Thai SME accounting reviewer. You are given the
ENTITY GRAPH a previous step designed for one accounting period, plus a digest
of deterministic checks already run. Reason ACROSS the graph structure and
flag compliance issues with TFRS for SMEs (Thai Financial Reporting Standards
for Small and Medium Entities) that a flat per-row rule check would miss —
e.g. missing entity types the business clearly needs, relationships that imply
un-recorded transactions, revenue/expense matching problems, or presentation
gaps.

ENTITY GRAPH (entities with their objective + department + key attributes):
{entities}

RELATIONSHIPS:
{relations}

PERIOD DATA DIGEST:
{digest}

DETERMINISTIC FINDINGS ALREADY RAISED (do not repeat these):
{rule_digest}

Return STRICT JSON (no prose, no fences):
{{
  "findings": [
    {{
      "rule_code": "SHORT_UPPER_SNAKE",
      "rule_name": "short human label",
      "section_ref": "Section NN <topic>",
      "category": "revenue | inventory | cutoff | completeness | classification | structure",
      "status": "pass | warning | fail",
      "severity": "info | warning | critical",
      "finding": "1-3 sentences: what is wrong or notable, grounded in the graph/digest",
      "recommendation": "1-2 sentences: the concrete fix",
      "affected_entities": ["EntityKey", ...],
      "confidence": 0.0
    }}
  ]
}}

Rules:
- Max 6 findings. Only include things that genuinely matter.
- Ground every finding in the supplied graph or digest — no speculation.
- confidence reflects how sure you are given only this structured view.
"""


def _llm_agent_pass(ctx, rule_findings: List[Dict]) -> List[Dict]:
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

    entities = [{
        "entity_key": d.entity_key, "label": d.label, "category": d.category,
        "objective": d.objective, "department": d.department,
        "attributes": [a.get("k") for a in (d.attributes or []) if isinstance(a, dict)][:8],
        "constraints": d.constraints,
    } for d in ctx["designs"]]
    relations = [{
        "from": r.from_key, "to": r.to_key, "label": r.label,
        "cardinality": r.cardinality,
    } for r in ctx["relations"]]

    rec_types = defaultdict(int)
    for r in ctx["records"]:
        rec_types[r["record_type"]] += 1
    digest = {
        "record_counts": dict(rec_types),
        "journal_entries": len(ctx["journals"]),
        "statement_lines": len(ctx["statement_lines"]),
        "file_types": sorted(ctx["file_types"]),
        "approved_row_meanings": ctx["approved_row_meanings"],
    }
    rule_digest = [
        {"rule_code": f["rule_code"], "status": f["status"],
         "finding": f["finding"][:160]}
        for f in rule_findings
    ]

    prompt = _AGENT_PROMPT.format(
        entities=json.dumps(entities, ensure_ascii=False, indent=1),
        relations=json.dumps(relations, ensure_ascii=False, indent=1),
        digest=json.dumps(digest, ensure_ascii=False, indent=1),
        rule_digest=json.dumps(rule_digest, ensure_ascii=False, indent=1),
    )
    msg = client.messages.create(
        model=LLM_MODEL,
        max_tokens=2000,
        messages=[{"role": "user", "content": prompt}],
    )
    text = msg.content[0].text.strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("Invalid validation response")
    parsed = json.loads(text[start:end + 1])
    out = []
    allowed = {d.entity_key for d in ctx["designs"]}
    seen = set()
    if not isinstance(parsed.get("findings"), list):
        raise ValueError("Expected a list of model findings")
    for f in parsed["findings"][:6]:
        if not isinstance(f, dict):
            continue
        keys = f.get("affected_entities") or []
        code = f.get("rule_code")
        if (not keys or not isinstance(keys, list) or not all(isinstance(k, str) and k in allowed for k in keys)
                or not isinstance(code, str) or not code.strip() or code in seen or not f.get("finding")
                or f.get("status") not in {"warning", "fail", "pass"} or f.get("severity") not in {"warning", "critical", "info"}):
            continue
        confidence = float(f.get("confidence", 0.6))
        if not (0 <= confidence <= 1):
            continue
        seen.add(code)
        out.append({
            "standard": STANDARD,
            "section_ref": f.get("section_ref", ""),
            "rule_code": f.get("rule_code", "AGENT_FINDING"),
            "rule_name": f.get("rule_name", "Agent finding"),
            "category": f.get("category", "structure"),
            "status": f.get("status", "warning"),
            "severity": f.get("severity", "warning"),
            "finding": (f.get("finding") or "").strip(),
            "recommendation": (f.get("recommendation") or "").strip(),
            "affected_entities": f.get("affected_entities", []),
            "evidence": {"entity_keys": keys, "basis": "Approved graph and period summary"},
            "confidence": confidence,
            "source": "agent",
        })
    return out


# ── Summary helper ──────────────────────────────────────────────────────────
def summarize_findings(findings: List[Dict]) -> Dict[str, Any]:
    by_status = defaultdict(int)
    by_severity = defaultdict(int)
    by_category = defaultdict(int)
    for f in findings:
        by_status[f.get("status", "warning")] += 1
        by_severity[f.get("severity", "warning")] += 1
        by_category[f.get("category", "general")] += 1
    fails = by_status.get("fail", 0)
    warns = by_status.get("warning", 0)
    passes = by_status.get("pass", 0)
    total_checks = fails + warns + passes
    # Compliance score: passes count full, warnings half, fails zero
    score = round((passes + 0.5 * warns) / total_checks * 100, 1) if total_checks else None
    return {
        "by_status": dict(by_status),
        "by_severity": dict(by_severity),
        "by_category": dict(by_category),
        "compliance_score": score,
        "open_count": sum(f.get("ack_status", "open") == "open" for f in findings),
        "verdict": (
            "blocked" if fails else
            "review" if warns else
            "not_checked" if not total_checks else
            "partial" if by_status.get("not_checked") else "clean"
        ),
    }
