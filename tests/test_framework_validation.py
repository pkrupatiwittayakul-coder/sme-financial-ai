"""An approved business constraint is evaluated against the original source cells."""
from unittest import TestCase
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.database import (AgentValidation, Base, BusinessRecord, EntityDesign, File,
                              FileInterpretation, Period, RawRecord)
from backend.services.validation_agent import run_validation_agent, summarize_findings


class FrameworkValidationTests(TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.db = Session(engine)
        self.addCleanup(self.db.close)
        self.enterContext(patch("backend.services.validation_agent.ANTHROPIC_API_KEY", ""))
        self.period = Period(start_date="2026-01-01", end_date="2026-01-31")
        self.db.add(self.period)
        self.db.flush()
        self.node = EntityDesign(period_id=self.period.id, entity_key="Inspection", status="approved",
                                 constraints={"primary_key": "ticket", "required": ["score"],
                                              "value_rules": ["score <= 90", "review odd scores"]})
        self.db.add(self.node)

    def source(self, name, scores, status="approved"):
        file = File(period_id=self.period.id, filename=name)
        self.db.add(file)
        self.db.flush()
        fields = [{"source_column": "N0", "attribute": "ticket", "role": None},
                  {"source_column": "X9", "attribute": "score", "role": None}]
        self.db.add(FileInterpretation(file_id=file.id, status=status, version=1, source="review",
                    signature="test", payload={"record_kind": "custom", "entity_key": "Inspection", "fields": fields}))
        for i, (ticket, score) in enumerate(scores):
            raw = RawRecord(file_id=file.id, row_number=i, raw_data={"N0": ticket, "X9": score})
            self.db.add(raw)
            self.db.flush()
            if score != "":
                self.db.add(BusinessRecord(file_id=file.id, raw_record_id=raw.id, record_type="OntologyRecord"))
        self.db.commit()
        return file.id

    def run_checks(self):
        result = run_validation_agent(self.db, self.period.id)
        self.db.commit()
        return result

    def finding(self, code, declaration):
        return next(f for f in self.db.query(AgentValidation).filter_by(rule_code=code)
                    if f.evidence["constraint"] == declaration)

    def test_checks_required_unextracted_rows_and_duplicate_keys_across_sources(self):
        first = self.source("day1.csv", [("I1", "91"), ("I2", "")])
        second = self.source("day2.csv", [("I1", 4)])
        self.source("pending.csv", [("I1", 999)], status="proposed")
        result = self.run_checks()
        self.assertEqual(result["model_status"], "not_configured")
        required = self.finding("ONTOLOGY_REQUIRED", "score")
        sample = required.evidence["rows"][0]
        self.assertEqual((sample["filename"], sample["source_row"], sample["source_column"], sample["value"]),
                         ("day1.csv", 2, "X9", ""))
        self.assertIsNotNone(sample["raw_record_id"])
        self.assertIsNone(sample["record_id"])
        unique = self.finding("ONTOLOGY_UNIQUE", "ticket")
        self.assertEqual({r["file_id"] for r in unique.evidence["rows"]}, {first, second})
        value = self.finding("ONTOLOGY_VALUE", "score <= 90")
        self.assertEqual(value.affected_entities, ["Inspection"])
        self.assertEqual(value.evidence["rows"][0]["value"], "91")
        self.assertEqual(self.finding("ONTOLOGY_UNSUPPORTED", "review odd scores").status, "not_checked")
        self.assertFalse(self.db.query(AgentValidation).filter_by(rule_code="COMPLETE_NO_JOURNALS").count())
        self.assertFalse(self.db.query(AgentValidation).filter_by(rule_code="CUTOFF_OK").count())

    def test_review_survives_identical_rerun_and_changed_evidence_reopens_finding(self):
        self.source("day.csv", [("I1", "91")])
        self.run_checks()
        first = self.finding("ONTOLOGY_VALUE", "score <= 90")
        first.ack_status, first.user_notes = "acknowledged", "Supplier queried"
        self.db.commit()
        total = self.db.query(AgentValidation).count()
        self.run_checks()
        self.assertEqual(self.db.query(AgentValidation).count(), total)
        row = self.finding("ONTOLOGY_VALUE", "score <= 90")
        self.assertEqual((row.id, row.ack_status, row.user_notes), (first.id, "acknowledged", "Supplier queried"))
        raw = self.db.query(RawRecord).one()
        raw.raw_data = {"N0": "I1", "X9": "95"}
        self.db.commit()
        self.run_checks()
        self.assertEqual(self.finding("ONTOLOGY_VALUE", "score <= 90").ack_status, "open")

    def test_sales_row_without_materialized_record_still_has_source_evidence(self):
        fid = self.source("till.csv", [("T01", "")])
        meaning = self.db.get(FileInterpretation, fid)
        payload = dict(meaning.payload)
        payload["record_kind"] = "sales"
        payload["fields"] = [{**field, "role": "sales_amount" if field["attribute"] == "score" else None}
                            for field in payload["fields"]]
        meaning.payload = payload
        self.db.commit()
        self.run_checks()
        issue = self.db.query(AgentValidation).filter_by(rule_code="SOURCE_UNEXTRACTED").one()
        self.assertEqual(issue.evidence["rows"][0]["source_column"], "X9")
        self.assertEqual(issue.evidence["rows"][0]["source_row"], 1)
        self.assertIsNone(issue.evidence["rows"][0]["record_id"])

    def test_rejected_constraints_and_model_availability(self):
        self.source("day.csv", [("I1", "91")])
        self.node.status = "rejected"
        self.db.commit()
        with patch("backend.services.validation_agent.ANTHROPIC_API_KEY", "fixture"), \
             patch("backend.services.validation_agent._llm_agent_pass", side_effect=RuntimeError):
            result = self.run_checks()
        self.assertEqual(result["model_status"], "unavailable")
        self.assertEqual(result["findings_total"], 0)
        self.assertEqual(result["summary"]["verdict"], "not_checked")
        self.assertIsNone(summarize_findings([])["compliance_score"])
        with patch("backend.services.validation_agent.ANTHROPIC_API_KEY", "fixture"), \
             patch("backend.services.validation_agent._llm_agent_pass", return_value=[]):
            result = self.run_checks()
        self.assertTrue(result["llm_used"])


class CrossFileReferenceTests(TestCase):
    def test_compares_bound_receipt_quantities_and_separates_missing_and_ambiguous(self):
        from types import SimpleNamespace

        from backend.services.validation_references import evaluate_references

        spec = {"entity": "GoodsReceipt", "on": {"purchase_order": "order_no", "item": "product_code"},
                "compare": {"billed": "received"}}
        invoice = SimpleNamespace(entity_key="VendorBill", constraints={"references": [spec]})
        receipt = SimpleNamespace(entity_key="GoodsReceipt", constraints={})
        edge = SimpleNamespace(from_key="GoodsReceipt", to_key="VendorBill", label="supports")
        def make_file(fid, concept, kind, fields, records):
            meaning = {"entity_key": concept, "record_kind": kind,
                       "fields": [{"attribute": attr, "source_column": col} for col, attr in fields.items()]}
            source_rows = [{"file_id": fid, "filename": f"export{fid}.csv", "raw_record_id": fid * 100 + pos,
                            "record_id": fid * 10 + pos, "source_row": pos,
                            "data": dict(zip(fields, values))} for pos, values in enumerate(records, 1)]
            return meaning, source_rows
        a, rows_a = make_file(1, "VendorBill", "purchase", {"F0": "purchase_order", "M": "item", "G": "billed"},
                              [("001", "A", "4.00"), ("2", "B", 10), ("4", "B", 1),
                               ("5", "A", 2), ("6", "", 2), ("7", "D", 4)])
        b, rows_b = make_file(2, "GoodsReceipt", "custom", {"ZZ": "order_no", "S7": "product_code", "Q": "received"},
                              [("001", "A", 4), ("2", "B", 3), ("5", "A", 1), ("5", "A", 1), ("7", "D", "")])
        ctx = {"designs": [invoice, receipt], "relations": [edge], "meanings": {1: a, 2: b},
               "raw_by_file": {1: rows_a, 2: rows_b}}
        findings, links = evaluate_references(ctx)
        by_code = {f["rule_code"]: f for f in findings}
        self.assertEqual(by_code["PROCESS_MATCH"]["evidence"]["count"], 1)
        mismatch = by_code["PROCESS_DIFFERENT"]
        self.assertEqual(mismatch["status"], "warning")
        ev = mismatch["evidence"]["rows"]
        self.assertEqual([(r["file_id"], r["source_row"]) for r in ev], [(1, 2), (2, 2)])
        self.assertEqual(ev[0]["cells"]["billed"], {"source_column": "G", "value": 10})
        self.assertEqual(ev[1]["cells"]["received"], {"source_column": "Q", "value": 3})
        self.assertEqual(by_code["PROCESS_UNOBSERVED"]["evidence"]["count"], 1)
        self.assertEqual(by_code["PROCESS_AMBIGUOUS"]["status"], "not_checked")
        self.assertEqual(by_code["PROCESS_MISSING"]["evidence"]["count"], 2)
        self.assertEqual({(l["source_record_id"], l["target_record_id"], l["evidence"]["comparison"]) for l in links},
                         {(21, 11, "matched"), (22, 12, "different"), (25, 16, "not_checked")})
        del spec["compare"]
        findings, links = evaluate_references(ctx)
        self.assertIn("PROCESS_REFERENCE", [f["rule_code"] for f in findings])
        self.assertNotIn("PROCESS_MATCH", [f["rule_code"] for f in findings])
        ctx["relations"] = []
        findings, links = evaluate_references(ctx)
        self.assertEqual([(f["rule_code"], f["status"]) for f in findings], [("PROCESS_SCOPE", "not_checked")])
        self.assertEqual(links, [])


class ValidationAccessTests(TestCase):
    def test_another_owner_cannot_read_run_or_acknowledge_and_pending_keeps_results(self):
        from tempfile import TemporaryDirectory
        from fastapi.testclient import TestClient
        from sqlalchemy.orm import sessionmaker
        from backend.database import Company, User, get_db
        from backend.main import app
        from backend.services.auth_service import get_current_user

        directory = self.enterContext(TemporaryDirectory())
        engine = create_engine(f"sqlite:///{directory}/access.db")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        sessions = sessionmaker(engine)
        with sessions() as db:
            owner = User(name="One", email="one@test.example", password_hash="fixture")
            other = User(name="Two", email="two@test.example", password_hash="fixture")
            db.add_all([owner, other])
            db.flush()
            company = Company(name="One", user_id=owner.id)
            db.add(company)
            db.flush()
            period = Period(company_id=company.id)
            db.add(period)
            db.flush()
            finding = AgentValidation(period_id=period.id, rule_code="OLD", ack_status="open")
            db.add(finding)
            db.flush()
            pid, fid, owner_id, other_id = period.id, finding.id, owner.id, other.id
            db.commit()
        def get_session():
            with sessions() as db:
                yield db
        self.enterContext(patch.dict(app.dependency_overrides, {get_db: get_session}))
        client = self.enterContext(TestClient(app))
        path = f"/api/validate/{pid}"
        self.assertIn(client.get(path).status_code, (401, 403))
        with patch.dict(app.dependency_overrides, {get_current_user: lambda: User(id=other_id)}):
            self.assertEqual(client.get(path).status_code, 404)
            self.assertEqual(client.post(path + "/run").status_code, 404)
            self.assertEqual(client.patch(f"/api/validate/finding/{fid}", json={"ack_status": "fixed"}).status_code, 404)
        with patch.dict(app.dependency_overrides, {get_current_user: lambda: User(id=owner_id)}):
            self.assertEqual(client.post(path + "/run").status_code, 409)
            resp = client.get(path).json()
            self.assertEqual(resp["findings"][0]["ack_status"], "open")
            self.assertEqual(resp["review"]["status"], "empty")
