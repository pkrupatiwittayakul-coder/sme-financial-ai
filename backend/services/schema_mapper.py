"""Map raw/messy column names to standard schema fields."""
import re
from typing import Dict, List
import anthropic
from backend.config import ANTHROPIC_API_KEY, LLM_MODEL

# Standard fields per file type with known aliases (Thai + English)
STANDARD_FIELD_ALIASES: Dict[str, Dict[str, List[str]]] = {
    "sales": {
        "date":            ["วันที่", "date", "transaction_date", "sale_date", "วันขาย", "วันที"],
        "branch_id":       ["สาขา", "branch", "branch_id", "branch_code", "รหัสสาขา"],
        "sku_id":          ["รหัสสินค้า", "sku", "sku_id", "product_code", "item_code", "รหัส"],
        "product_name":    ["ชื่อสินค้า", "product_name", "item_name", "description", "สินค้า"],
        "quantity_sold":   ["จำนวนขาย", "qty", "quantity", "quantity_sold", "จำนวน", "qty_sold"],
        "sales_amount":    ["ยอดขาย", "sales", "revenue", "net_sales", "net_revenue", "total_sales", "sales_total", "amount", "total", "sales_amount", "ยอด"],
        "cost_amount":     ["ต้นทุน", "cost", "cogs", "cost_amount", "ต้นทุนขาย"],
        "discount":        ["ส่วนลด", "discount_amount", "discount", "disc"],
        "vat":             ["ภาษี", "vat", "tax", "vat_amount"],
        "customer_id":     ["ลูกค้า", "customer", "customer_id", "cust_id"],
        "payment_method":  ["วิธีชำระ", "payment_method", "payment_type", "cash_card"],
    },
    "purchase": {
        "date":            ["วันที่", "date", "invoice_date", "po_date"],
        "supplier_id":     ["ผู้ขาย", "supplier", "vendor", "supplier_id", "vendor_id", "ผู้จำหน่าย"],
        "supplier_name":   ["ชื่อผู้ขาย", "supplier_name", "vendor_name"],
        "invoice_number":  ["เลขใบแจ้งหนี้", "invoice_no", "invoice_number", "inv_no", "reference"],
        "po_number":       ["เลขใบสั่งซื้อ", "po_number", "po_no", "purchase_order"],
        "sku_id":          ["รหัสสินค้า", "sku", "item_code", "product_code"],
        "quantity":        ["จำนวน", "quantity", "qty"],
        "unit_price":      ["ราคาต่อหน่วย", "unit_price", "price", "rate"],
        "total_amount":    ["ยอดรวม", "total", "amount", "total_amount", "invoice_amount"],
        "vat_amount":      ["ภาษี", "vat", "tax", "vat_amount"],
        "payment_status":  ["สถานะ", "status", "payment_status", "paid"],
    },
    "inventory": {
        "date":            ["วันที่", "date", "movement_date"],
        "sku_id":          ["รหัสสินค้า", "sku", "item_code", "product_code", "รหัส"],
        "product_name":    ["ชื่อสินค้า", "product_name", "item_name", "description"],
        "movement_type":   ["ประเภท", "type", "movement_type", "transaction_type", "รับ/จ่าย"],
        "quantity_in":     ["รับเข้า", "qty_in", "quantity_in", "received"],
        "quantity_out":    ["จ่ายออก", "qty_out", "quantity_out", "issued", "sold"],
        "quantity_waste":  ["เสียหาย", "waste", "damaged", "scrap"],
        "unit_cost":       ["ต้นทุนต่อหน่วย", "unit_cost", "cost_per_unit"],
        "beginning_stock": ["สต็อกต้น", "beginning", "opening_stock", "begin_qty"],
        "ending_stock":    ["สต็อกปลาย", "ending", "closing_stock", "end_qty"],
        "branch_id":       ["สาขา", "branch", "branch_code", "รหัสสาขา"],
        "transfer_in":     ["รับโอน", "transfers_in", "transfer_in_qty"],
        "transfer_out":    ["โอนออก", "transfers_out", "transfer_out_qty"],
        "warehouse":       ["คลัง", "warehouse", "location", "store"],
    },
    "coa": {
        "account_code":    ["รหัสบัญชี", "account_code", "code", "acc_code"],
        "account_name":    ["ชื่อบัญชี", "account_name", "name", "description"],
        "account_type":    ["ประเภท", "type", "account_type", "category"],
        "statement_type":  ["งบ", "statement", "statement_type", "report_type"],
        "normal_balance":  ["ยอดปกติ", "normal_balance", "debit_credit"],
    },
    "bank": {
        "date":            ["วันที่", "date", "transaction_date"],
        "description":     ["รายการ", "description", "detail", "narrative"],
        "debit":           ["เดบิต", "debit", "withdrawal", "charge"],
        "credit":          ["เครดิต", "credit", "deposit"],
        "balance":         ["ยอดคงเหลือ", "balance", "running_balance"],
        "reference":       ["อ้างอิง", "reference", "ref_no", "cheque_no"],
    },
}


def _header(name: str) -> str:
    """Treat case, whitespace, and ordinary column separators as presentation."""
    return re.sub(r"[\s_./-]+", " ", name.strip().casefold()).strip()


def _match(raw: str, field: str, aliases: List[str]):
    """Return (confidence, alias preference) for a semantic header match."""
    if raw == _header(field):
        return 1.0, 0
    names = [_header(alias) for alias in aliases]
    if raw in names:
        return 0.98, -names.index(raw)

    # A currency/unit suffix is common in ERP exports. Keep other qualifiers
    # meaningful: return_amount and sales_amount are different measures.
    base = re.sub(r"\s*[(\[]?(thb|baht|บาท|usd|eur|cny)[)\]]?$", "", raw).strip()
    if base and base != raw:
        if base == _header(field):
            return 0.95, 0
        if base in names:
            return 0.93, -names.index(base)
    return 0.0, 0


def _unique_targets(mappings, file_type=None):
    """Assign each target once, including for mappings saved by older versions."""
    winners = {}
    aliases = STANDARD_FIELD_ALIASES.get(file_type, {})
    for mapping in mappings:
        raw = mapping["raw_column"]
        field = mapping["standard_field"]
        if not field or field == "unknown":
            continue
        header = _header(raw)
        semantic_score, alias_order = _match(header, field, aliases.get(field, []))
        # Persisted manual choices with a unique target are preserved. When an
        # older mapping contains duplicates, prefer the actual field or alias.
        rule_match = mapping.get("source") == "rule_based" and mapping.get("confidence", 0) > 0
        priority = (-semantic_score, -int(rule_match), -float(mapping.get("confidence", 0)),
                    -alias_order, header, raw)
        if field not in winners or priority < winners[field][0]:
            winners[field] = (priority, raw)

    result = []
    for mapping in mappings:
        winner = winners.get(mapping["standard_field"])
        if winner and mapping["raw_column"] != winner[1]:
            result.append({**mapping, "standard_field": "unknown", "confidence": 0.0})
        else:
            result.append(mapping)
    return result


def resolve_extraction_mapping(file_type: str, mappings: List[Dict]) -> Dict[str, str]:
    """Resolve persisted, approved mappings once per file before extracting rows."""
    return {m["raw_column"]: m["standard_field"] for m in _unique_targets(mappings, file_type)}


def map_columns_rule_based(file_type: str, raw_columns: List[str]) -> List[Dict]:
    """Map whole headers to standard fields and keep competing measures separate."""
    aliases = STANDARD_FIELD_ALIASES.get(file_type, {})
    results = []
    for col in raw_columns:
        raw = _header(col)
        matches = [(_match(raw, field, names), field) for field, names in aliases.items()]
        (confidence, _), field = max(matches, default=((0.0, 0), "unknown"))
        results.append({"raw_column": col, "standard_field": field if confidence else "unknown",
                        "confidence": confidence, "source": "rule_based"})
    return _unique_targets(results, file_type)


def map_columns_with_llm(
    file_type: str, raw_columns: List[str], sample_rows: List[Dict]
) -> List[Dict]:
    """
    Use Claude Haiku to suggest mappings for low-confidence/unknown columns.
    Only called when rule-based confidence < 0.6.
    """
    if not ANTHROPIC_API_KEY:
        return []

    std_fields = list(STANDARD_FIELD_ALIASES.get(file_type, {}).keys())
    sample_str = "\n".join(
        [str(row) for row in sample_rows[:3]]
    )

    prompt = f"""You are a financial data analyst mapping columns from a Thai SME {file_type} file to standard fields.

Standard fields available: {std_fields}

Raw column names: {raw_columns}

Sample data rows:
{sample_str}

For each raw column, suggest the best matching standard field (or "unknown" if no match).
Respond as JSON array: [{{"raw_column": "...", "standard_field": "...", "confidence": 0.0-1.0}}]
Only include columns that are not already clearly mapped. Be conservative with confidence scores."""

    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        msg = client.messages.create(
            model=LLM_MODEL,
            max_tokens=1024,
            messages=[{"role": "user", "content": prompt}],
        )
        import json
        text = msg.content[0].text.strip()
        # Extract JSON from response
        start = text.find("[")
        end = text.rfind("]") + 1
        if start >= 0 and end > start:
            mappings = json.loads(text[start:end])
            for m in mappings:
                m["source"] = "llm"
            return mappings
    except Exception:
        pass
    return []


def merge_mappings(rule_mappings: List[Dict], llm_mappings: List[Dict]) -> List[Dict]:
    """Merge rule-based and LLM mappings, preferring higher confidence."""
    llm_index = {m["raw_column"]: m for m in llm_mappings}
    final = []
    for rm in rule_mappings:
        lm = llm_index.get(rm["raw_column"])
        if lm and rm["confidence"] < 0.6 and lm.get("confidence", 0) > rm["confidence"]:
            final.append({**rm, **lm, "source": "llm"})
        else:
            final.append(rm)
    return _unique_targets(final)
