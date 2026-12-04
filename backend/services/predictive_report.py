"""Build a period outlook from posted, source-linked journals without writing to the ledger."""
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session, joinedload, selectinload

from backend.database import AgentValidation, BusinessRecord, File, JournalEntry, Period, RawRecord, ValidationResult
from backend.services.record_extractor import parse_posting_date


CENT = Decimal("0.01")
TRACKED_ACCOUNTS = {"1100", "1200", "1300", "2100"}
METRICS = {
    "inventory": (
        "Inventory movement",
        "Debits less credits to the inventory account (1300), valued in the company currency.",
    ),
    "working_capital": (
        "Tracked working capital movement",
        "Change in posted cash/bank (1100), receivables (1200) and inventory (1300), less the change in payables (2100).",
    ),
}
HISTORY_DAYS = 14
HORIZON_DAYS = 7
SAMPLE_SIZE = 3


def _account_movements(lines):
    """Return signed movements in cents; reject the whole entry if it cannot reconcile."""
    movements = defaultdict(Decimal)
    total_debits = total_credits = Decimal(0)
    for line in lines:
        try:
            debit = Decimal(str(line.debit)).quantize(CENT, rounding=ROUND_HALF_UP)
            credit = Decimal(str(line.credit)).quantize(CENT, rounding=ROUND_HALF_UP)
        except InvalidOperation:
            return None
        if not debit.is_finite() or not credit.is_finite():
            return None
        if not line.account_code or debit < 0 or credit < 0 or (debit and credit):
            return None
        total_debits += debit
        total_credits += credit
        if debit or credit:
            movements[line.account_code] += debit - credit
    return movements if total_debits and total_debits == total_credits else None


def _as_amount(value):
    return float(value.quantize(CENT, rounding=ROUND_HALF_UP)) if value is not None else None


class _Day:
    def __init__(self):
        self.totals = defaultdict(Decimal)
        self.counts = Counter()
        self.examples = defaultdict(list)
        self.sources = set()

    def add(self, movements, entry, record):
        evidence = {
            "entry_id": entry.id, "record_id": record.id, "file_id": record.file_id,
            "filename": record.filename, "raw_record_id": record.raw_id,
            "source_row": record.row_number + 1 if record.row_number is not None else None,
        }
        covered = {"working_capital": sum(v for k, v in movements.items() if k in TRACKED_ACCOUNTS)}
        if "1300" in movements:
            covered["inventory"] = movements["1300"]
        for key, amount in covered.items():
            self.totals[key] += amount
            self.counts[key] += 1
            if len(self.examples[key]) < SAMPLE_SIZE:
                self.examples[key].append(evidence)
        self.sources.add(record.record_type)


def _detect_turns(dates, days):
    turns = []
    for previous, current in zip(dates, dates[1:]):
        if current - previous != timedelta(days=1):
            continue
        for key, (label, _) in METRICS.items():
            before = days[previous].totals.get(key)
            after = days[current].totals.get(key)
            if before and after and before.is_signed() != after.is_signed():
                turns.append({
                    "date": current.isoformat(), "metric": key,
                    "label": f"{label} turned {'negative' if after < 0 else 'positive'}",
                    "amount": _as_amount(after), "previous_date": previous.isoformat(),
                    "previous_amount": _as_amount(before), "entry_count": days[current].counts[key],
                    "evidence": days[current].examples[key],
                })
    return turns


def _outlook(dates, days, period_end, risks):
    result = {
        "available": False, "horizon_days": HORIZON_DAYS, "start_date": None, "end_date": None,
        "inventory": None, "working_capital": None,
        "method": "Seven-day movement at the average daily posting rate of the final 14 calendar days. "
                  "Assumes the same transaction mix and posting pace, with no seasonal adjustment.",
    }
    if not dates:
        result["reason"] = "No qualifying postings for the tracked accounts."
        return result
    last = dates[-1]
    window = [d for d in dates if (last - d).days < HISTORY_DAYS]
    if len(window) != HISTORY_DAYS:
        result["reason"] = "The outlook needs tracked postings on each of the final 14 calendar days."
    elif not period_end or last != period_end:
        result["reason"] = "The posting history does not reach the recorded period end."
    elif any(risk["blocks_outlook"] for risk in risks):
        result["reason"] = "Resolve the reported data issues before using a seven-day outlook."
    elif not {"SalesTransaction", "SupplierInvoice"}.issubset(set().union(*(days[d].sources for d in window))):
        result["reason"] = "The final 14 days need both costed sales and inventory purchases."
    elif (date.max - last).days < HORIZON_DAYS:
        result["reason"] = "The seven-day horizon falls outside the supported date range."
    else:
        for key in METRICS:
            total = sum(days[d].totals.get(key, 0) for d in window)
            result[key] = _as_amount(total * Decimal(HORIZON_DAYS) / HISTORY_DAYS)
        result.update(available=True, start_date=(last + timedelta(days=1)).isoformat(),
                      end_date=(last + timedelta(days=HORIZON_DAYS)).isoformat(),
                      reason="Conditional run rate from 14 consecutive days of source-linked postings.")
    return result


def build_predictive_report(db: Session, period: Period) -> dict:
    records = (db.query(BusinessRecord.id, BusinessRecord.file_id, BusinessRecord.record_type, BusinessRecord.amount, File.filename,
                        RawRecord.id.label("raw_id"), RawRecord.row_number)
               .join(File, File.id == BusinessRecord.file_id)
               .outerjoin(RawRecord, and_(RawRecord.id == BusinessRecord.raw_record_id,
                                          RawRecord.file_id == BusinessRecord.file_id))
               .filter(File.period_id == period.id).all())
    source_by_id = {r.id: r for r in records}
    entries = (db.query(JournalEntry).options(selectinload(JournalEntry.lines))
               .filter(JournalEntry.period_id == period.id, JournalEntry.status == "posted")
               .order_by(JournalEntry.id).yield_per(500))
    start, end = parse_posting_date(period.start_date), parse_posting_date(period.end_date)
    issues = Counter()
    days = defaultdict(_Day)
    undated = _Day()
    posted_sources = Counter()
    for entry in entries:
        source = source_by_id.get(entry.source_record_id)
        if source is None:
            issues["unlinked_entries"] += 1
            continue
        posted_sources[source.id] += 1
        day = parse_posting_date(entry.date)
        if day and ((start and day < start) or (end and day > end)):
            issues["outside_period"] += 1
            continue
        movements = _account_movements(entry.lines)
        if movements is None:
            issues["invalid_journals"] += 1
            continue
        # Old ledger rebuilds could attach duplicate lines to a single journal.
        # Those entries still balance, so check the posted total against its source.
        source_account = {"SalesTransaction": "4000", "SupplierInvoice": "2100"}.get(source.record_type)
        if source_account in movements and source.amount is not None:
            expected = Decimal(str(source.amount))
            if not expected.is_finite() or abs(expected + movements[source_account]) > CENT:
                issues["source_amount_mismatch"] += 1
                continue
        if source.record_type == "SalesTransaction" and (
            movements.get("5000", 0) <= 0 or movements.get("1300", 0) != -movements.get("5000", 0)
        ):
            issues["missing_sale_cost"] += 1
        if source.record_type == "SupplierInvoice" and movements.get("1300", 0) <= 0:
            issues["missing_purchase_value"] += 1
        if TRACKED_ACCOUNTS.intersection(movements):
            if day is None:
                issues["invalid_dates"] += 1
                undated.add(movements, entry, source)
            else:
                days[day].add(movements, entry, source)

    issues["repeated_sources"] = sum(n > 1 for n in posted_sources.values())
    issues["unposted_sources"] = sum(r.record_type in ("SalesTransaction", "SupplierInvoice")
                                     and r.id not in posted_sources for r in records)
    waste_records = (db.query(BusinessRecord.id).join(File, File.id == BusinessRecord.file_id)
                    .filter(File.period_id == period.id, BusinessRecord.record_type == "InventoryMovement",
                            BusinessRecord.normalized_data["quantity_waste"].as_float() > 0))
    issues["unposted_waste"] = sum(r.id not in posted_sources for r in waste_records)
    # New files can be staged after the last ledger run. A partial file can also
    # contain skipped rows; the existing extractors bypass rows with zero amounts.
    files = db.query(File).options(joinedload(File.interpretation)).filter(File.period_id == period.id).all()
    financial_files = [file for file in files if file.effective_kind in ("sales", "purchase")]
    issues["pending_meanings"] = sum(1 for file in files if file.interpretation and file.interpretation.status != "approved")
    records_per_file = Counter(r.file_id for r in records if r.record_type in ("SalesTransaction", "SupplierInvoice"))
    issues["unextracted_rows"] = sum(max(0, (f.row_count or 0) - records_per_file[f.id])
                                      for f in financial_files)
    issues["failed_checks"] = (db.query(ValidationResult).filter(ValidationResult.period_id == period.id,
        or_(ValidationResult.status == "failed", ValidationResult.severity == "critical")).count())
    issues["critical_findings"] = (db.query(AgentValidation).filter(AgentValidation.period_id == period.id,
        AgentValidation.severity == "critical", AgentValidation.ack_status.in_(["open", "acknowledged"])).count())

    messages = {
        "pending_meanings": "New or changed file meanings await review. These movements represent the last processed records.",
        "unlinked_entries": "Posted entries excluded because they have no source record in this period.",
        "invalid_dates": "These postings have no usable transaction day. Their amounts appear separately under undated postings.",
        "outside_period": "Posted entries dated outside this period are excluded.",
        "invalid_journals": "Entries excluded because their debit and credit lines are missing, invalid or unbalanced.",
        "source_amount_mismatch": "Entries excluded because posted revenue or payables disagree with the source amount. Review the source and rebuild the period if needed.",
        "missing_sale_cost": "Posted sales lack matching COGS and inventory costs. Inventory and capital movements may be overstated.",
        "missing_purchase_value": "Supplier invoices lack an inventory debit. Review their classification before projecting stock.",
        "repeated_sources": "Source records have multiple posted journals. Check for duplicate accounting entries.",
        "unposted_waste": "Inventory records show waste quantities without a posted write-off. Check the recorded unit cost.",
        "unposted_sources": "Sales or purchase records have no posted journal.",
        "unextracted_rows": "Sales or purchase file rows have no corresponding extracted sale or invoice. Review omitted rows.",
        "failed_checks": "Failed or critical record validations affect this period. The historical figures still reflect posted entries.",
        "critical_findings": "Critical SQ3 findings remain open or acknowledged. Review them in Validation.",
    }
    risks = [{"code": code, "message": message, "count": issues[code], "blocks_outlook": True}
             for code, message in messages.items() if issues[code]]
    warnings = (db.query(AgentValidation.rule_code, AgentValidation.rule_name,
                         func.count(AgentValidation.id).label("count"))
                .filter(AgentValidation.period_id == period.id, AgentValidation.severity == "warning",
                        AgentValidation.ack_status.in_(["open", "acknowledged"]))
                .group_by(AgentValidation.rule_code, AgentValidation.rule_name)
                .order_by(AgentValidation.rule_code, AgentValidation.rule_name))
    for warning in warnings:
        risks.append({"code": f"sq3_{warning.rule_code or 'warning'}",
                      "message": f"SQ3 flagged {warning.rule_name or 'a finding for review'}.",
                      "count": warning.count, "blocks_outlook": False})
    dates = sorted(days)
    daily = [{"date": d.isoformat(), **{key: _as_amount(days[d].totals.get(key)) for key in METRICS},
              "entry_count": days[d].counts["working_capital"], "evidence": days[d].examples["working_capital"]}
             for d in dates]
    metrics = []
    for key, (label, description) in METRICS.items():
        observed = [day for day in days.values() if day.counts[key]]
        metrics.append({"key": key, "label": label, "description": description,
                        "amount": _as_amount(sum(day.totals[key] for day in observed)) if observed else None,
                        "entry_count": sum(day.counts[key] for day in observed), "posting_days": len(observed)})
    outlook = _outlook(dates, days, end, risks)
    return {
        "period_id": period.id, "period_label": period.label, "currency": period.company.currency,
        "status": "ready" if dates else "empty",
        "coverage": {"first_date": daily[0]["date"] if daily else None,
                     "last_date": daily[-1]["date"] if daily else None,
                     "posting_days": len(dates), "entry_count": sum(row["entry_count"] for row in daily)},
        "metrics": metrics, "daily": daily, "turning_points": _detect_turns(dates, days),
        "undated": {
            "entry_count": undated.counts["working_capital"],
            **{key: _as_amount(undated.totals.get(key)) for key in METRICS},
            "evidence": undated.examples["working_capital"],
        } if undated.counts else None,
        "outlook": outlook, "risks": risks,
        "confidence": {"level": "moderate" if outlook["available"] else "limited", "reason":
                       "Posting coverage supports the run rate. Future transaction mix and timing can change."
                       if outlook["available"] else outlook["reason"]},
        "methodology": "Figures measure movement on the four tracked ledger accounts. Opening balances, physical "
                       "stock levels and bank reconciliation are outside this report. A blank indicates no "
                       "qualifying posting for that metric. Older journals use stored posting dates, which may be import defaults. Each date shows up to "
                       "three source entries. Source row numbers count imported data rows from one, excluding headers.",
    }
