import unittest
from unittest.mock import patch

from backend.services.entity_designer import design_from_file, design_from_interpretation
from backend.services.interpretation import (
    fallback_interpretation, is_familiar_template, validate_interpretation,
)


def proposal(kind="sales"):
    return {
        "entity_key": "TillMovement", "record_kind": kind, "description": "The net sale for one till movement.",
        "fields": [
            {"source_column": "Ant gain", "attribute": "settled_turnover", "role": "sales_amount",
             "description": "Recorded net sale from this movement."},
            {"source_column": "Depot", "attribute": "dispatch_hub", "role": "branch_id",
             "description": "Depot identifier."},
        ],
    }


class InterpretationContractTests(unittest.TestCase):
    headers = ["Ant gain", "Depot", "分店"]

    def test_meanings_can_be_nonstandard_while_accounting_roles_remain_explicit(self):
        cleaned = validate_interpretation(proposal(), self.headers, for_approval=True)
        self.assertEqual(cleaned["fields"][0]["attribute"], "settled_turnover")
        self.assertEqual(cleaned["fields"][0]["role"], "sales_amount")
        custom = proposal("custom")
        custom["entity_key"] = "DispatchEvent"
        for field in custom["fields"]:
            field["role"] = None
        custom["fields"].append({"source_column": "分店", "attribute": "分店"})
        result = validate_interpretation(custom, self.headers, for_approval=True)
        self.assertTrue(all(field["role"] is None for field in result["fields"]))

    def test_company_memory_rebuilds_only_the_approved_file_node(self):
        payload = validate_interpretation(proposal(), self.headers, for_approval=True)
        design = design_from_interpretation(payload, 42)
        self.assertEqual(design["source"], "company_template")
        self.assertEqual(design["interpretation"], payload)
        node, = design["entities"]
        self.assertEqual((node["entity_key"], node["source_file_id"]), ("TillMovement", 42))
        self.assertEqual([a["source_column"] for a in node["attributes"]], ["Ant gain", "Depot"])
        self.assertEqual(design["relations"], [])

    def test_invalid_source_and_conflicting_bindings_are_rejected(self):
        for edit in ({"source_column": "Ant Gain"}, {"source_column": "Ant gain"},
                     {"attribute": "settled_turnover"}, {"role": "sales_amount"},
                     {"role": "total_amount"}, {"attribute": "net()"}):
            with self.subTest(edit=edit):
                data = proposal()
                data["fields"][1].update(edit)
                with self.assertRaises(ValueError):
                    validate_interpretation(data, self.headers)

    def test_uncertain_and_nonposting_meanings_cannot_produce_posting_roles(self):
        with self.assertRaises(ValueError):
            validate_interpretation(proposal("custom"), self.headers)
        unknown = fallback_interpretation("unknown", self.headers)
        self.assertEqual(unknown["record_kind"], "unknown")
        self.assertTrue(all(field["role"] is None for field in unknown["fields"]))
        with self.assertRaises(ValueError):
            validate_interpretation(unknown, self.headers, for_approval=True)
        data = proposal()
        data["fields"].pop(0)
        validate_interpretation(data, self.headers)
        with self.assertRaises(ValueError):
            validate_interpretation(data, self.headers, for_approval=True)

    def test_known_fallback_keeps_auditable_column_bindings_and_distinguishes_generic_amounts(self):
        columns = ["ยอดขาย", "ต้นทุน", "Return amount", "column_4", "column 4"]
        self.assertTrue(is_familiar_template("sales", columns))
        self.assertFalse(is_familiar_template("sales", ["Amount", "Cost"]))
        self.assertEqual(fallback_interpretation("sales", ["Amount", "Cost"])["record_kind"], "unknown")
        self.assertFalse(is_familiar_template("purchase", ["Amount", "วันที่"]))
        meaning = validate_interpretation(fallback_interpretation("sales", columns), columns, for_approval=True)
        roles = {f["source_column"]: f["role"] for f in meaning["fields"]}
        self.assertEqual(roles["ยอดขาย"], "sales_amount")
        self.assertEqual(roles["ต้นทุน"], "cost_amount")
        self.assertIsNone(roles["Return amount"])

    @patch("backend.services.entity_designer.ANTHROPIC_API_KEY", "test")
    @patch("backend.services.design_memory.lookup", side_effect=AssertionError("legacy cache consulted"))
    @patch("backend.services.entity_designer._llm_design")
    def test_fresh_design_supplies_row_bindings_and_graph_without_legacy_memory(self, llm, old_cache):
        llm.return_value = {"interpretation": proposal(), "entities": [{"entity_key": "TillMovement"}], "relations": []}
        design = design_from_file(db=None, file_type="unknown", columns=self.headers,
                                  sample_rows=[{"Ant gain": 80, "Depot": "west"}], file_id=15)
        self.assertEqual(design["source"], "llm")
        self.assertEqual(design["entities"][0]["source_file_id"], 15)
        self.assertEqual(design["entities"][0]["attributes"][0]["role"], "sales_amount")
        self.assertEqual(design["interpretation"]["entity_key"], "TillMovement")
        old_cache.assert_not_called()
        llm.assert_called_once()

    @patch("backend.services.entity_designer.ANTHROPIC_API_KEY", "test")
    @patch("backend.services.entity_designer._llm_design")
    def test_invented_header_or_disconnected_entity_falls_back_to_review(self, llm):
        for source_column, entity_key in [("Nonexistent amount", "TillMovement"), ("Ant gain", "OtherNode")]:
            with self.subTest(source_column=source_column, entity_key=entity_key):
                meaning = proposal()
                meaning["fields"][0]["source_column"] = source_column
                llm.return_value = {"interpretation": meaning, "entities": [{"entity_key": entity_key}]}
                result = design_from_file(db=None, file_type="unknown", columns=self.headers, sample_rows=[])
                self.assertEqual(result["source"], "fallback")
                self.assertEqual(result["interpretation"]["record_kind"], "unknown")
                self.assertEqual(result["entities"][0]["confidence"], 0.0)
                self.assertEqual(result["relations"], [])
