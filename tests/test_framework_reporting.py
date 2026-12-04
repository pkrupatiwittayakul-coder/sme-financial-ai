"""Reporting must explain the amounts in the issued ledger under the interpretation used at posting."""
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api.statements import save_income_statement
from backend.database import (
    Base, BusinessRecord, Company, File, FileInterpretation, JournalEntry,
    JournalLine, Period, RawRecord, User, get_db,
)
from backend.main import app
from backend.services.auth_service import create_access_token
from backend.services.statement_generator import generate_income_statement


class FrameworkReportingTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.sessions = sessionmaker(bind=engine, expire_on_commit=False)
        self.db = self.sessions()
        self.addCleanup(self.db.close)

        def test_db():
            with self.sessions() as db:
                yield db

        app.dependency_overrides[get_db] = test_db
        self.addCleanup(app.dependency_overrides.pop, get_db)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        owner = User(name="Finance", email="owner@test.local", password_hash="unused")
        other = User(name="Other", email="other@test.local", password_hash="unused")
        self.period = Period(company=Company(name="Retail & Sons", owner=owner, currency="THB"), label="December")
        self.foreign = Period(company=Company(name="Other", owner=other), label="December")
        self.db.add_all([self.period, self.foreign])
        self.db.flush()
        self.headers = {"Authorization": "Bearer " + create_access_token(owner.id, owner.email)}
        self.file = File(period_id=self.period.id, filename="till.csv", file_type="unknown")
        self.db.add(self.file)
        self.db.flush()
        raw = RawRecord(file_id=self.file.id, row_number=0, raw_data={"V42": 100, "V77": 70})
        self.db.add(raw)
        self.db.flush()
        self.record = BusinessRecord(file_id=self.file.id, raw_record_id=raw.id, record_type="SalesTransaction",
                                     amount=100, normalized_data={"ontology": {"entity_key": "TillClose", "version": 1,
                                     "roles": {"V42": {"attribute": "takings", "role": "sales_amount"}}}})
        self.db.add(self.record)
        self.db.flush()
        self.interpretation = FileInterpretation(file_id=self.file.id, version=1, signature="layout", status="approved",
                     source="reviewer", payload={"record_kind": "sales", "entity_key": "TillClose",
                       "fields": [{"attribute": "takings", "role": "sales_amount", "source_column": "V42"}]})
        self.db.add(self.interpretation)
        entry = self.entry(self.period, self.record.id, [("1100", 100, 0), ("4000", 0, 100), ("5000", 60, 0), ("1300", 0, 60)])
        self.entry_id = entry.id
        self.entry(self.period, self.record.id, [("1100", 0, 10), ("4000", 10, 0)])
        self.entry(self.period, self.record.id, [("1100", 200, 0), ("4000", 0, 200)], status="draft")
        self.foreign_entry = self.entry(self.foreign, None, [("1100", 7, 0), ("4000", 0, 7)]).id
        posted = self.db.query(JournalEntry).filter_by(period_id=self.period.id, status="posted").all()
        data = [{"source_record_id": entry.source_record_id,
                 "lines": [{"account_code": l.account_code, "debit": l.debit, "credit": l.credit}
                           for l in entry.lines]} for entry in posted]
        save_income_statement(self.db, self.period.id, generate_income_statement(data, "December")["lines"])
        self.db.commit()

    def entry(self, period, record_id, lines, status="posted"):
        entry = JournalEntry(period_id=period.id, status=status, date="2026-12-01", source_record_id=record_id,
                             lines=[JournalLine(account_code=code, account_name=code, debit=debit, credit=credit)
                                    for code, debit, credit in lines])
        self.db.add(entry)
        self.db.flush()
        return entry

    def get(self, path):
        r = self.client.get(path, headers=self.headers)
        self.assertEqual(r.status_code, 200, r.text[:200])
        return r.json()

    def test_line_reconciles_signed_amounts_and_drills_to_as_posted_source(self):
        url = f"/api/statements/income/{self.period.id}/evidence/"
        evidence = self.get(url + "revenue?limit=1")
        self.assertEqual((90, 90, True, 2), (evidence["statement_amount"], evidence["journal_amount"],
                                            evidence["reconciled"], evidence["total"]))
        self.assertEqual(self.get(url + "revenue?limit=1&offset=1")["items"][0]["amount"], -10)
        detail = self.get(evidence["items"][0]["detail_url"])
        self.assertEqual(("TillClose", 1, 1), (detail["entity_key"], detail["interpretation_version"], detail["source_row"]))
        self.assertEqual(("V42", "sales_amount", 100), tuple(detail["fields"][0][k] for k in ["source_column", "role", "value"]))
        self.assertEqual(self.get(url + "gross_profit")["journal_amount"], 30)
        self.assertEqual(self.client.get(detail["detail_url"].replace("interpretation_version=1", "interpretation_version=2"),
                                         headers=self.headers).status_code, 409)
        report = self.get(f"/api/reports/{self.period.id}/predictive")
        self.assertEqual(report["coverage"]["files"][0]["records_with_postings"], 1)
        self.assertEqual(report["coverage"]["files"][0]["proposed_entity_key"], "TillClose")

        self.interpretation.version = 2
        self.interpretation.payload = {**self.interpretation.payload, "fields": [
            {"attribute": "takings", "role": "sales_amount", "source_column": "V77"}]}
        self.db.commit()
        old = self.get(evidence["items"][0]["detail_url"])
        self.assertEqual(("V42", 100), (old["fields"][0]["source_column"], old["fields"][0]["value"]))

    def test_unextracted_raw_row_is_visible_and_blocks_projection(self):
        row = RawRecord(file_id=self.file.id, row_number=1, raw_data={"V42": "", "V77": "4"})
        self.db.add(row)
        self.file.row_count = 2
        self.db.commit()
        report = self.get(f"/api/reports/{self.period.id}/predictive")
        risk = next(item for item in report["risks"] if item["code"] == "unextracted_rows")
        self.assertEqual((1, 2, row.id), (risk["count"], risk["evidence"][0]["source_row"],
                                         risk["evidence"][0]["raw_record_id"]))
        self.assertTrue(risk["blocks_outlook"])
        self.assertFalse(report["outlook"]["available"])

    def test_cancelling_unbalanced_entries_do_not_reissue_a_statement(self):
        # Each bad journal offsets the other. An aggregate debit/credit test misses both.
        self.entry(self.period, self.record.id, [("4000", 0, 8)])
        self.entry(self.period, self.record.id, [("1100", 8, 0)])
        from backend.database import EntityDesign, PeriodOntologyApproval
        from backend.services.ontology_review import review_state
        self.db.add(EntityDesign(period_id=self.period.id, entity_key="TillClose", status="approved"))
        self.db.flush()
        self.db.merge(PeriodOntologyApproval(period_id=self.period.id, signature=review_state(self.db, self.period.id)["signature"]))
        self.db.commit()
        response = self.client.post(f"/api/statements/generate/{self.period.id}", headers=self.headers)
        self.assertEqual(response.status_code, 409)
        self.assertIn("does not balance", response.json()["detail"])
        self.assertEqual(self.get(f"/api/statements/income/{self.period.id}")["lines"][0]["amount"], 90)

    def test_balance_movements_and_all_pdf_variants(self):
        bs = self.get(f"/api/statements/balance-sheet/{self.period.id}")
        self.assertEqual(bs["basis"], "period_movements")
        self.assertEqual({r["account_code"]: r["amount"] for r in bs["assets"]}, {"1100": 90, "1300": -60})
        self.assertEqual(bs["totals"]["total_equity"], 30)
        self.assertTrue(bs["totals"]["balanced"])
        self.assertIn("opening", bs["scope_note"])
        for kind in ["balance_sheet", "income_statement", "trial_balance"]:
            r = self.client.get(f"/api/statements/export-pdf/{self.period.id}?type={kind}", headers=self.headers)
            self.assertEqual(r.status_code, 200, r.text[:70] if r.status_code != 200 else "")
            self.assertTrue(r.content.startswith(b"%PDF"))

    def test_pending_gate_restricts_regeneration_and_cross_company_reads(self):
        pid = self.period.id
        req = self.client.post(f"/api/statements/generate/{pid}", headers=self.headers)
        self.assertEqual(req.status_code, 409)
        for path in ["income", "trial-balance", "balance-sheet", "exceptions", "export-pdf"]:
            self.assertIn(self.client.get(f"/api/statements/{path}/{pid}").status_code, (401, 403))
            self.assertEqual(self.client.get(f"/api/statements/{path}/{self.foreign.id}", headers=self.headers).status_code, 404)
        self.assertEqual(self.client.get(f"/api/reports/{pid}/entries/{self.foreign_entry}", headers=self.headers).status_code, 404)
        # Corrupt legacy references must never reveal a different tenant's raw data.
        foreign_file = File(period_id=self.foreign.id, filename="private.csv")
        self.db.add(foreign_file)
        self.db.flush()
        foreign_record = BusinessRecord(file_id=foreign_file.id, record_type="SalesTransaction",
                                       normalized_data={"ontology": {"entity_key": "private"}})
        self.db.add(foreign_record)
        self.db.flush()
        self.db.get(JournalEntry, self.entry_id).source_record_id = foreign_record.id
        self.db.commit()
        detail = self.get(f"/api/reports/{pid}/entries/{self.entry_id}")
        self.assertIsNone(detail["record_id"])
        self.assertIsNone(detail["fields"])
        evidence = self.get(f"/api/statements/income/{pid}/evidence/revenue")["items"][0]
        self.assertIsNone(evidence["record_id"])
        self.assertIsNone(evidence["filename"])
        self.assertEqual(evidence["amount"], 100)
