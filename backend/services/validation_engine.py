"""Deterministic validation rules for business records."""
from collections import defaultdict
from decimal import Decimal
from typing import List, Dict, Any

from backend.services.record_extractor import parse_posting_date


def validate_records(
    records: List[Dict], file_type: str, period_id: int
) -> List[Dict]:
    """
    Run validation checks against all business records.
    Returns list of ValidationResult dicts.
    """
    results = []
    validators = {
        "sales": _validate_sales,
        "purchase": _validate_purchase,
        "inventory": _validate_inventory,
        "coa": _validate_coa,
    }
    fn = validators.get(file_type)
    if not fn:
        return results

    for rec in records:
        results.extend(fn(rec, period_id))

    # Cross-record checks
    if file_type == "sales":
        results.extend(_check_duplicate_sales(records, period_id))
    elif file_type == "purchase":
        results.extend(_check_duplicate_invoices(records, period_id))
    elif file_type == "inventory":
        results.extend(_check_negative_stock(records, period_id))

    return results


def validate_period_records(records: List[Dict], file_types: Dict[int, str], period_id: int) -> List[Dict]:
    """Check invoice lines across all purchase uploads; other checks keep their file boundaries."""
    groups = defaultdict(list)
    for record in records:
        file_id = record["file_id"]
        file_type = file_types[file_id]
        groups[(file_type, None if file_type == "purchase" else file_id)].append(record)
    return [issue for (file_type, _), batch in groups.items()
            for issue in validate_records(batch, file_type, period_id)]


def _validate_sales(rec: Dict, period_id: int) -> List[Dict]:
    issues = []
    nd = rec.get("normalized_data", {})
    rec_id = rec.get("id")

    if not nd.get("branch_id"):
        issues.append(_result(period_id, rec_id, "missing_branch", "warning",
                              "warning", "Sales record missing branch_id"))
    if not nd.get("sku_id"):
        issues.append(_result(period_id, rec_id, "missing_sku", "warning",
                              "warning", "Sales record missing SKU/product code"))
    if nd.get("sales_amount", 0) <= 0:
        issues.append(_result(period_id, rec_id, "zero_sales", "failed",
                              "critical", "Sales amount is zero or negative"))
    if nd.get("cost_amount", 0) > nd.get("sales_amount", 0) and nd.get("sales_amount", 0) > 0:
        issues.append(_result(period_id, rec_id, "cost_exceeds_sales", "warning",
                              "warning", "Cost amount exceeds sales amount (negative margin)"))
    if nd.get("discount", 0) > nd.get("sales_amount", 0) * 0.5:
        issues.append(_result(period_id, rec_id, "abnormal_discount", "warning",
                              "warning", "Discount exceeds 50% of sales amount"))
    if not issues:
        issues.append(_result(period_id, rec_id, "sales_basic_check", "passed",
                              "info", "Basic sales validation passed"))
    return issues


def _validate_purchase(rec: Dict, period_id: int) -> List[Dict]:
    issues = []
    nd = rec.get("normalized_data", {})
    rec_id = rec.get("id")

    if not nd.get("supplier_id") and not nd.get("supplier_name"):
        issues.append(_result(period_id, rec_id, "missing_supplier", "warning",
                              "warning", "Purchase record missing supplier"))
    if not nd.get("invoice_number"):
        issues.append(_result(period_id, rec_id, "missing_invoice_no", "warning",
                              "warning", "Purchase record missing invoice number"))
    if nd.get("total_amount", 0) <= 0:
        issues.append(_result(period_id, rec_id, "zero_purchase", "failed",
                              "critical", "Purchase amount is zero or negative"))
    if not nd.get("po_number"):
        issues.append(_result(period_id, rec_id, "missing_po", "warning",
                              "info", "Purchase has no matching PO number"))
    if not issues:
        issues.append(_result(period_id, rec_id, "purchase_basic_check", "passed",
                              "info", "Basic purchase validation passed"))
    return issues


def _validate_inventory(rec: Dict, period_id: int) -> List[Dict]:
    issues = []
    nd = rec.get("normalized_data", {})
    rec_id = rec.get("id")

    if not nd.get("sku_id"):
        issues.append(_result(period_id, rec_id, "missing_sku", "warning",
                              "warning", "Inventory record missing SKU"))
    ending = nd.get("ending_stock", 0)
    if ending < 0:
        issues.append(_result(period_id, rec_id, "negative_stock", "failed",
                              "critical", f"Negative ending stock: {ending}"))
    waste_pct = 0
    qty_out = nd.get("quantity_out", 0)
    if qty_out > 0:
        waste_pct = nd.get("quantity_waste", 0) / qty_out * 100
    if waste_pct > 20:
        issues.append(_result(period_id, rec_id, "high_waste", "warning",
                              "warning", f"Waste rate {waste_pct:.1f}% exceeds 20%"))
    if not issues:
        issues.append(_result(period_id, rec_id, "inventory_basic_check", "passed",
                              "info", "Basic inventory validation passed"))
    return issues


def _validate_coa(rec: Dict, period_id: int) -> List[Dict]:
    issues = []
    nd = rec.get("normalized_data", {})
    rec_id = rec.get("id")

    if not nd.get("account_code"):
        issues.append(_result(period_id, rec_id, "missing_account_code", "warning",
                              "warning", "Account missing code"))
    if not nd.get("account_name"):
        issues.append(_result(period_id, rec_id, "missing_account_name", "warning",
                              "warning", "Account missing name"))
    valid_types = {"asset", "liability", "equity", "revenue", "expense",
                   "สินทรัพย์", "หนี้สิน", "ส่วนของผู้ถือหุ้น", "รายได้", "ค่าใช้จ่าย"}
    atype = str(nd.get("account_type") or "").lower()
    if atype and atype not in valid_types:
        issues.append(_result(period_id, rec_id, "unknown_account_type", "warning",
                              "info", f"Unknown account type: {atype}"))
    if not issues:
        issues.append(_result(period_id, rec_id, "coa_basic_check", "passed",
                              "info", "COA validation passed"))
    return issues


def _check_duplicate_sales(records: List[Dict], period_id: int) -> List[Dict]:
    seen = {}
    issues = []
    for rec in records:
        nd = rec.get("normalized_data", {})
        day = rec.get("date") or nd.get("date")
        if not day:
            continue
        key = (day, nd.get("branch_id"), nd.get("sku_id"), nd.get("sales_amount"))
        if key in seen:
            issues.append(_result(period_id, rec.get("id"), "duplicate_sales",
                                  "warning", "warning",
                                  f"Possible duplicate sales row (date/branch/sku/amount match)"))
        seen[key] = True
    return issues


def _check_duplicate_invoices(records: List[Dict], period_id: int) -> List[Dict]:
    by_invoice = defaultdict(list)
    for record in records:
        nd = record.get("normalized_data", {})
        invoice = str(nd.get("invoice_number") or "").strip().casefold()
        if invoice:
            by_invoice[invoice].append(record)

    issues = []
    for invoice, rows in by_invoice.items():
        if len(rows) < 2:
            continue
        supplier_ids = defaultdict(set)
        identified_rows = []
        for row in rows:
            data = row["normalized_data"]
            code = str(data.get("supplier_id") or "").strip().casefold()
            name = str(data.get("supplier_name") or "").strip().casefold()
            if code and name:
                supplier_ids[name].add(code)
            identified_rows.append((row, code, name))

        unnamed_supplier_ids = any(code and not name for _, code, name in identified_rows)
        suppliers = defaultdict(list)
        for row, code, name in identified_rows:
            if not code and len(supplier_ids[name]) == 1:
                code = next(iter(supplier_ids[name]))
            if code:
                suppliers[("id", code)].append(row)
            elif name and not supplier_ids[name] and not unnamed_supplier_ids:
                suppliers[("name", name)].append(row)
            else:
                issues.append(_result(period_id, row.get("id"), "invoice_line_review", "failed", "warning",
                    f"Invoice {invoice} recurs. Confirm the supplier identity against the source invoices."))

        for rows_for_supplier in suppliers.values():
            if len(rows_for_supplier) > 1:
                issues.extend(_check_invoice_lines(rows_for_supplier, period_id))
    return issues


def _check_invoice_lines(rows, period_id):
    """Different, costed SKUs support a multi-line invoice. Repeated or unclear lines need review."""
    issues = []
    seen = {}
    seen_skus = set()
    for row in rows:
        data = row["normalized_data"]
        invoice = data["invoice_number"]
        sku = str(data.get("sku_id") or "").strip().casefold()
        quantity, price, vat, total = (
            Decimal(str(data.get(k) or 0)) for k in ("quantity", "unit_price", "vat_amount", "total_amount")
        )
        signature = (sku, quantity, price, vat, total)
        reconciles = (
            all(value.is_finite() for value in (quantity, price, vat, total))
            and quantity > 0 and price > 0
            and abs(quantity * price + vat - total) <= Decimal("0.01")
        )
        if sku and signature in seen:
            issues.append(_result(period_id, row.get("id"), "duplicate_invoice", "failed", "critical",
                f"Invoice {invoice} repeats the SKU and amounts of record {seen[signature]}. "
                "Check the supplier invoice for a repeated posting."))
        elif not sku or sku in seen_skus or not reconciles:
            issues.append(_result(period_id, row.get("id"), "invoice_line_review", "failed", "warning",
                f"Invoice {invoice} has a repeated SKU or lacks distinct, reconcilable line detail. "
                "Compare the supplier's item lines, quantities, prices and tax with this posting."))
        seen.setdefault(signature, row.get("id"))
        seen_skus.add(sku)
    return issues


def _check_negative_stock(records: List[Dict], period_id: int) -> List[Dict]:
    """Check reported snapshots independently; roll dated movements from a known balance."""
    issues = []
    by_location = defaultdict(lambda: defaultdict(list))
    for rec in records:
        nd = rec.get("normalized_data", {})
        sku = nd.get("sku_id")
        if not sku:
            continue
        key = (sku, nd.get("branch_id"), nd.get("warehouse"))
        label = " / ".join(str(part) for part in key if part)
        reported = nd.get("reported_balances")
        if reported is None:
            # Legacy imports cannot distinguish missing balances from zero.
            reported = [field for field in ("beginning_stock", "ending_stock") if nd.get(field)]
        opening = Decimal(str(nd["beginning_stock"])) if "beginning_stock" in reported else None
        closing = Decimal(str(nd["ending_stock"])) if "ending_stock" in reported else None
        change = sum(Decimal(str(nd.get(field) or 0)) * sign for field, sign in (
            ("quantity_in", 1), ("transfer_in", 1), ("quantity_out", -1),
            ("transfer_out", -1), ("quantity_waste", -1)))
        implied = opening + change if opening is not None else None
        if implied is not None and implied < 0 and closing is None:
            issues.append(_result(period_id, rec.get("id"), "running_negative_stock", "failed", "critical",
                                  f"{label} movements exceed opening stock; implied closing stock {implied:g}"))
        elif implied is not None and implied < 0 and closing >= 0:
            issues.append(_result(period_id, rec.get("id"), "stock_balance_mismatch", "warning", "warning",
                                  f"{label} reported closing stock {closing:g}; movements imply {implied:g}"))
        # _validate_inventory already checks the reported closing balance, even
        # when a period summary has no day and cannot anchor other movements.
        day = parse_posting_date(rec.get("date"))
        if day is not None:
            anchor = closing if closing is not None else implied
            by_location[key][day].append((anchor, change, rec.get("id")))

    for key, dated_rows in by_location.items():
        balance = None
        for day, rows in sorted(dated_rows.items()):
            if any(anchor is not None for anchor, _, _ in rows):
                # A date alone does not order multiple snapshots/transactions on
                # the same day. Do not guess which close the next day starts from.
                balance = rows[0][0] if len(rows) == 1 else None
            elif balance is not None:
                balance += sum(change for _, change, _ in rows)
                if balance < 0:
                    label = " / ".join(str(part) for part in key if part)
                    issues.append(_result(period_id, rows[-1][2], "running_negative_stock", "failed", "critical",
                                          f"{label} closing stock on {day} was {balance:g}"))
    return issues


def _result(period_id, rec_id, vtype, status, severity, message) -> Dict:
    return {
        "period_id": period_id,
        "business_record_id": rec_id,
        "validation_type": vtype,
        "status": status,
        "severity": severity,
        "message": message,
    }


def summarize_validations(results: List[Dict]) -> Dict:
    """Return counts of passed/warning/failed/critical."""
    counts = {"passed": 0, "warning": 0, "failed": 0, "critical": 0}
    for r in results:
        s = r.get("status", "")
        if s in counts:
            counts[s] += 1
        if r.get("severity") == "critical":
            counts["critical"] += 1
    return counts
