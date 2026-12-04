"""Cover competing ERP measures that previously overwrote posted amounts and dates."""
import unittest

from backend.services.record_extractor import extract_records
from backend.services.schema_mapper import map_columns_rule_based, merge_mappings


class SchemaMappingTests(unittest.TestCase):
    def test_canonical_amount_wins_over_aliases_in_either_header_order(self):
        headers = ["ยอดขาย", "Sales Amount", "amount", "total", "return_amount"]
        for ordered in (headers, list(reversed(headers))):
            mappings = map_columns_rule_based("sales", ordered)
            sales = [m["raw_column"] for m in mappings if m["standard_field"] == "sales_amount"]
            self.assertEqual(sales, ["Sales Amount"])

    def test_currency_suffix_keeps_a_valid_alias_but_not_other_measures(self):
        headers = ["ยอดขาย (บาท)", "return_amount", "discount_pct", "discount_amount", "return_qty"]
        fields = {m["raw_column"]: m["standard_field"] for m in map_columns_rule_based("sales", headers)}
        self.assertEqual(fields, {"ยอดขาย (บาท)": "sales_amount", "return_amount": "unknown",
                                  "discount_pct": "unknown", "discount_amount": "discount",
                                  "return_qty": "unknown"})

    def test_purchase_date_and_stock_quantities_keep_their_units(self):
        purchase = ["expiry_date", "invoice_date", "due_date", "payment_date"]
        fields = [m["raw_column"] for m in map_columns_rule_based("purchase", purchase)
                  if m["standard_field"] == "date"]
        self.assertEqual(fields, ["invoice_date"])
        headers = ["quantity_waste", "waste_value", "unit_cost", "unit", "period", "expiry_date"]
        mappings = {m["raw_column"]: m["standard_field"] for m in map_columns_rule_based("inventory", headers)}
        self.assertEqual(mappings["quantity_waste"], "quantity_waste")
        self.assertEqual(mappings["unit_cost"], "unit_cost")
        for col in ["waste_value", "unit", "period", "expiry_date"]:
            self.assertEqual(mappings[col], "unknown")

    def test_llm_guess_cannot_replace_a_known_rule_alias(self):
        rule = map_columns_rule_based("sales", ["revenue", "return_amount"])
        model = [{"raw_column": "return_amount", "standard_field": "sales_amount", "confidence": 0.99}]
        result = merge_mappings(rule, model)
        self.assertEqual([m["standard_field"] for m in result], ["sales_amount", "unknown"])

    def test_legacy_collisions_and_explicit_mapping_overrides(self):
        legacy = [{"raw_column": c, "standard_field": "sales_amount"}
                  for c in ("sales_amount", "total_amount", "return_amount")]
        row = {"sales_amount": "120", "total_amount": "128.40", "return_amount": "3"}
        self.assertEqual(extract_records("sales", [row], legacy, 1)[0]["amount"], 120)
        manual = [{"raw_column": "return_amount", "standard_field": "sales_amount"}]
        self.assertEqual(extract_records("sales", [row], manual, 1)[0]["amount"], 3)
