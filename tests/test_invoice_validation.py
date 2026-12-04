import unittest
from pathlib import Path

from backend.services.file_parser import parse_file
from backend.services.record_extractor import extract_records
from backend.services.schema_mapper import map_columns_rule_based
from backend.services.validation_engine import validate_period_records


def purchase(row_id, file_id=1, **fields):
    data = {
        "invoice_number": "INV-9", "supplier_id": "SUP-1", "supplier_name": "North",
        "sku_id": "Rice", "quantity": 2, "unit_price": 100, "vat_amount": 14,
        "total_amount": 214, "po_number": "PO-1",
    }
    return {"id": row_id, "file_id": file_id, "normalized_data": {**data, **fields}}


def duplicate_checks(*rows):
    findings = validate_period_records(list(rows), {r["file_id"]: "purchase" for r in rows}, 1)
    return [(f["business_record_id"], f["validation_type"], f["status"], f["severity"])
            for f in findings if f["validation_type"] in ("duplicate_invoice", "invoice_line_review")]


class PurchaseValidationTests(unittest.TestCase):
    def test_january_purchase_lines_and_reuploaded_line(self):
        path = Path(__file__).resolve().parents[1] / "sample_data" / "purchases_jan2026.xlsx"
        rows, headers, _ = parse_file(str(path))
        records = extract_records("purchase", rows, map_columns_rule_based("purchase", headers), 1)
        self.assertEqual(len(records), 87)
        for record in records:
            record["id"] = record["row_number"] + 1
        documents = {(r["normalized_data"]["supplier_id"], r["normalized_data"]["invoice_number"])
                     for r in records}
        self.assertEqual(len(documents), 38)
        self.assertEqual(duplicate_checks(*records), [])
        copy = {**records[0], "file_id": 2, "id": 88}
        self.assertEqual(duplicate_checks(*records, copy), [(88, "duplicate_invoice", "failed", "critical")])

    def test_distinct_item_lines_and_distinct_suppliers_may_share_invoice_number(self):
        rows = [purchase(1), purchase(2, sku_id="Tea"), purchase(3, supplier_id="SUP-2")]
        self.assertEqual(duplicate_checks(*rows), [])

    def test_copied_line_is_detected_across_uploads_despite_changed_payment_status(self):
        original = purchase(1, payment_status="Pending")
        copy = purchase(2, file_id=2, payment_status="Paid", supplier_id="", supplier_name=" NORTH ")
        self.assertEqual(duplicate_checks(original, copy), [(2, "duplicate_invoice", "failed", "critical")])

    def test_repeated_item_with_different_quantities_requires_source_line_review(self):
        distinct_amount = purchase(2, quantity=3, vat_amount=21, total_amount=321)
        self.assertEqual(duplicate_checks(purchase(1), distinct_amount),
                         [(2, "invoice_line_review", "failed", "warning")])

    def test_incomplete_item_details_and_repeated_header_total_require_review(self):
        for changes in ({"sku_id": None}, {"sku_id": "Tea", "quantity": 0},
                        {"sku_id": "Tea", "quantity": 8, "total_amount": 214}):
            with self.subTest(changes=changes):
                self.assertEqual(duplicate_checks(purchase(1), purchase(2, **changes)),
                                 [(2, "invoice_line_review", "failed", "warning")])

    def test_identical_names_with_distinct_supplier_ids_are_kept_separate(self):
        ambiguous = purchase(3, supplier_id=None)
        self.assertEqual(duplicate_checks(purchase(1), purchase(2, supplier_id="SUP-2"), ambiguous),
                         [(3, "invoice_line_review", "failed", "warning")])

    def test_two_name_only_rows_with_identical_amounts_still_trigger_duplicate_check(self):
        self.assertEqual(duplicate_checks(purchase(1, supplier_id=None), purchase(2, supplier_id=None)),
                         [(2, "duplicate_invoice", "failed", "critical")])

    def test_sales_checks_keep_their_original_file_scope(self):
        records = [{"id": i, "file_id": i, "normalized_data": {
            "branch_id": "B1", "sku_id": "Rice", "sales_amount": 100, "cost_amount": 80,
        }} for i in (1, 2)]
        findings = validate_period_records(records, {1: "sales", 2: "sales"}, 1)
        self.assertEqual([f["validation_type"] for f in findings], ["sales_basic_check"] * 2)
