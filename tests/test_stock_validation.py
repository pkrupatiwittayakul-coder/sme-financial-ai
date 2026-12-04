import unittest
from pathlib import Path

from backend.services.file_parser import parse_file
from backend.services.record_extractor import extract_records
from backend.services.schema_mapper import map_columns_rule_based
from backend.services.validation_engine import validate_records


def check_rows(rows):
    headers = list(dict.fromkeys(key for row in rows for key in row))
    records = extract_records("inventory", rows, map_columns_rule_based("inventory", headers), 1)
    for record in records:
        record["id"] = record["row_number"] + 1
    return records, validate_records(records, "inventory", 1)


class StockValidationTests(unittest.TestCase):
    def test_january_snapshots_reconcile_at_each_branch_and_warehouse(self):
        path = Path(__file__).resolve().parents[1] / "sample_data" / "inventory_jan2026.xlsx"
        rows, _, _ = parse_file(str(path))
        records, findings = check_rows(rows)
        self.assertEqual(len(records), 75)
        self.assertFalse([x for x in findings if x["severity"] == "critical" or
                          x["validation_type"] == "stock_balance_mismatch"])
        stock = next(r["normalized_data"] for r in records
                     if r["normalized_data"]["sku_id"] == "HLD-002" and
                     r["normalized_data"]["branch_id"] == "BKK-03")
        self.assertEqual((stock["beginning_stock"] + stock["quantity_in"] + stock["transfer_in"]
                          - stock["quantity_out"] - stock["transfer_out"] - stock["quantity_waste"]), 18)
        self.assertEqual(stock["ending_stock"], 18)

    def test_dated_movements_use_only_their_location_and_follow_calendar_order(self):
        rows = [
            {"date": "2026-01-03", "sku_id": "A", "branch_id": "B", "warehouse": "W", "quantity_out": 5},
            {"date": "2026-01-01", "sku_id": "A", "branch_id": "B", "warehouse": "W", "closing_stock": 8},
            {"date": "2026-01-02", "sku_id": "A", "branch_id": "B", "warehouse": "W", "transfer_out": 4},
            {"date": "2026-01-02", "sku_id": "A", "branch_id": "C", "warehouse": "W", "transfer_in": 4},
            {"date": "2026-01-03", "sku_id": "A", "branch_id": "B", "warehouse": "W2", "closing_stock": 50},
        ]
        _, findings = check_rows(rows)
        critical = [x for x in findings if x["severity"] == "critical"]
        self.assertEqual([x["business_record_id"] for x in critical], [1])
        self.assertIn("-1", critical[0]["message"])

    def test_missing_opening_is_unknown_but_an_explicit_zero_or_negative_close_is_evidence(self):
        _, findings = check_rows([
            {"date": "2026-01-01", "sku_id": "A", "quantity_out": 3},
            {"sku_id": "B", "opening_stock": 0, "quantity_out": 3},
            {"sku_id": "C", "closing_stock": -2},
            {"sku_id": "D", "opening_stock": 1, "quantity_out": 3, "closing_stock": 4},
        ])
        self.assertEqual([(f["business_record_id"], f["validation_type"])
                          for f in findings if f["severity"] == "critical"],
                         [(3, "negative_stock"), (2, "running_negative_stock")])
        self.assertIn((4, "stock_balance_mismatch"),
                      [(f["business_record_id"], f["validation_type"]) for f in findings])

    def test_legacy_zero_placeholders_and_undated_totals_cannot_anchor_later_movements(self):
        legacy = {"sku_id": "A", "beginning_stock": 0, "ending_stock": 0, "quantity_out": 100}
        rows = [
            {"id": 1, "normalized_data": {"sku_id": "A", "ending_stock": 2}},
            {"id": 2, "date": "2026-01-01", "normalized_data": legacy},
        ]
        self.assertFalse([f for f in validate_records(rows, "inventory", 1) if f["severity"] == "critical"])


if __name__ == "__main__":
    unittest.main()
