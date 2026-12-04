"""Coverage of learned file meanings, optimistic edits, and approval rollback."""
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database import (
    Base, BusinessRecord, ColumnMapping, Company, File, FileInterpretation,
    InterpretationTemplate, Period, RawRecord, User, get_db,
)
from backend.main import app
from backend.services.auth_service import create_access_token
from backend.services.file_interpretation import approve_interpretation, ensure_interpretation, trusted_template


class FileMeaningTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.sessions = sessionmaker(bind=engine)
        self.db = self.sessions()
        self.addCleanup(self.db.close)
        owner = User(name="One", email="one@example.test", password_hash="unused")
        self.period = Period(company=Company(name="A", owner=owner))
        self.other = Period(company=Company(name="B", owner=owner))
        self.db.add_all([self.period, self.other])
        self.db.commit()
        self.headers = {"Authorization": "Bearer " + create_access_token(owner.id, owner.email)}
        self.columns = ["A", "B"]

    def file(self, name="extract_2026-01.csv", kind="unknown", period=None, columns=None):
        cols = columns or self.columns
        file = File(filename=name, file_type=kind, period=period or self.period, row_count=1)
        self.db.add(file)
        self.db.flush()
        self.db.add(RawRecord(file_id=file.id, row_number=0, raw_data={k: "1" for k in cols}))
        self.db.flush()
        return file

    def meaning(self, kind):
        entity = "Sale" if kind == "sales" else "Invoice"
        role = "sales_amount" if kind == "sales" else "total_amount"
        return {"record_kind": kind, "entity_key": entity, "description": "Owner-confirmed field meaning",
                "fields": [{"source_column": "A", "attribute": "amount", "role": role, "description": ""}]}

    def ensure(self, file, cols=None):
        return ensure_interpretation(self.db, file, cols or self.columns, {"source": "fallback"})

    def test_company_template_is_a_suggestion_for_opaque_headers(self):
        first = self.file()
        row = self.ensure(first)
        self.assertEqual(row.status, "proposed")
        approved = approve_interpretation(self.db, first, self.columns, row.version, self.meaning("sales"))
        self.assertEqual(approved.status, "approved")
        second = self.file(name="extract_2026-02.csv")
        suggestion = self.ensure(second)
        self.assertEqual((suggestion.source, suggestion.status, suggestion.payload["record_kind"]),
                         ("company_template", "proposed", "sales"))
        for foreign in (self.file(period=self.other), self.file(name="other_export.csv")):
            self.assertEqual(self.ensure(foreign).payload["record_kind"], "unknown")
        for cols in (["A", "b"], ["B", "A"]):
            self.assertEqual(self.ensure(self.file(columns=cols), cols).payload["record_kind"], "unknown")

        approve_interpretation(self.db, second, self.columns, suggestion.version, self.meaning("purchase"))
        third = self.ensure(self.file(name="extract_2026-03.csv"))
        self.assertEqual((third.source, third.status, third.payload["record_kind"]), ("fallback", "proposed", "unknown"))

    def test_known_layout_and_legacy_edits(self):
        cols = ["date", "sales_amount", "cost_amount", "sku_id"]
        known = self.file("sales.csv", "sales", columns=cols)
        self.assertEqual(self.ensure(known, cols).status, "approved")
        edited = self.file("sales_other.csv", "sales", columns=cols)
        self.db.add(ColumnMapping(file_id=edited.id, raw_column="cost_amount", standard_field="cost_amount", approved=-1))
        self.db.flush()
        proposed = self.ensure(edited, cols)
        self.assertEqual((proposed.status, proposed.source), ("proposed", "legacy_mapping"))
        self.assertIsNone(next(f for f in proposed.payload["fields"] if f["source_column"] == "cost_amount")["role"])

    def test_owner_can_trust_then_disable_a_recurring_opaque_layout(self):
        first = self.file()
        row = self.ensure(first)
        approved = approve_interpretation(self.db, first, self.columns, row.version,
                                          self.meaning("sales"), auto_apply=True)
        second = self.file("extract_2026-02.csv")
        self.assertEqual(trusted_template(self.db, second, self.columns), approved.payload)
        contradictory_guess = {"source": "llm", "interpretation": self.meaning("purchase")}
        recurring = ensure_interpretation(self.db, second, self.columns, contradictory_guess)
        self.assertEqual((recurring.source, recurring.status, recurring.payload["record_kind"]),
                         ("company_template", "approved", "sales"))
        others = [self.file("another_2026-01.csv"), self.file(period=self.other)]
        for file in others:
            self.assertIsNone(trusted_template(self.db, file, self.columns))
        self.assertIsNone(trusted_template(self.db, second, ["B", "A"]))

        approve_interpretation(self.db, first, self.columns, approved.version, self.meaning("sales"), auto_apply=False)
        third = self.file("extract_2026-03.csv")
        self.assertIsNone(trusted_template(self.db, third, self.columns))
        self.assertEqual(self.ensure(third).status, "proposed")
        approve_interpretation(self.db, second, self.columns, recurring.version,
                               self.meaning("purchase"), auto_apply=True)
        fourth = self.file("extract_2026-04.csv")
        self.assertIsNone(trusted_template(self.db, fourth, self.columns))
        self.assertEqual(self.ensure(fourth).status, "proposed")

    def test_approval_and_pipeline_commit_are_rolled_back_together(self):
        file = self.file()
        row = self.ensure(file)
        fid, version = file.id, row.version
        self.db.commit()

        def test_db():
            with self.sessions() as session:
                yield session

        def failed_rebuild(period_id, posting):
            posting.add(BusinessRecord(file_id=fid, record_type="SimulatedIntermediateWrite"))
            posting.commit()
            raise RuntimeError("simulated rebuild failure")

        app.dependency_overrides[get_db] = test_db
        self.addCleanup(app.dependency_overrides.pop, get_db)
        client = TestClient(app, raise_server_exceptions=False)
        self.addCleanup(client.close)
        with patch("backend.api.pipeline.run_pipeline_internal", side_effect=failed_rebuild):
            response = client.put(f"/api/interpretations/files/{fid}", headers=self.headers,
                                  json={"version": version, "interpretation": self.meaning("sales")})
        self.assertEqual(response.status_code, 500)
        self.db.expire_all()
        row = self.db.get(FileInterpretation, fid)
        self.assertEqual((row.version, row.status), (version, "proposed"))
        self.assertEqual(self.db.scalar(select(func.count()).select_from(InterpretationTemplate)), 0)
        self.assertEqual(self.db.scalar(select(func.count()).select_from(BusinessRecord)), 0)


if __name__ == "__main__":
    unittest.main()
