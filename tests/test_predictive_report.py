"""Integration checks for the predictive report using a separate, in-memory ledger."""
import unittest
from datetime import date, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database import (
    AgentValidation, Base, BusinessRecord, Company, EntityDesign, File, FileInterpretation, JournalEntry, PeriodOntologyApproval,
    JournalLine, Period, User, get_db,
)
from backend.main import app
from backend.services.auth_service import create_access_token


class PredictiveReportTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine, expire_on_commit=False)
        self.db = sessions()
        self.addCleanup(self.db.close)

        def test_db():
            with sessions() as db:
                yield db

        app.dependency_overrides[get_db] = test_db
        self.addCleanup(app.dependency_overrides.pop, get_db)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

        owner = User(name="Owner", email="owner@example.test", password_hash="unused")
        other = User(name="Other", email="other@example.test", password_hash="unused")
        company = Company(name="Fixture Retail", owner=owner, currency="THB")
        self.period = self.new_period(company)
        self.other_period = self.new_period(company)
        self.foreign = self.new_period(Company(name="Other Retail", owner=other))
        self.db.commit()
        token = create_access_token(owner.id, owner.email)
        self.headers = {"Authorization": f"Bearer {token}"}
        self.files = {}

    def new_period(self, company):
        period = Period(
            company=company, label="1–14 January", start_date="2026-01-01",
            end_date="2026-01-14",
        )
        self.db.add(period)
        return period

    def post(self, period, day, record_type, data, lines, status="posted"):
        file_type = {"SalesTransaction": "sales", "SupplierInvoice": "purchase"}[record_type]
        key = (period.id, file_type)
        if key not in self.files:
            source = File(period_id=period.id, file_type=file_type, filename=f"{file_type}.csv")
            self.db.add(source)
            self.db.flush()
            self.files[key] = source
            self.db.add(EntityDesign(period_id=period.id, entity_key=record_type, status="approved"))
            self.db.add(FileInterpretation(file_id=source.id, status="approved", source="user",
                                           signature=file_type, payload={"entity_key": record_type, "record_kind": file_type}))
            self.db.flush()
            from backend.services.ontology_review import review_state
            self.db.merge(PeriodOntologyApproval(period_id=period.id, signature=review_state(self.db, period.id)["signature"]))
        source = self.files[key]
        record = BusinessRecord(
            file_id=source.id, date=day, record_type=record_type,
            normalized_data=data, amount=data.get("sales_amount", data.get("total_amount")),
        )
        self.db.add(record)
        self.db.flush()
        entry = JournalEntry(
            period_id=period.id, source_record_id=record.id, date=day, status=status,
            lines=[JournalLine(account_code=code, debit=debit, credit=credit)
                   for code, debit, credit in lines],
        )
        self.db.add(entry)
        self.db.flush()
        return {"entry_id": entry.id, "record_id": record.id, "file_id": source.id}

    def sale(self, period, day, *, cost=60.03, status="posted"):
        lines = [("1100", 100.05, 0), ("4000", 0, 100.05)]
        if cost:
            lines.extend([("5000", cost, 0), ("1300", 0, cost)])
        return self.post(
            period, day, "SalesTransaction", {"sales_amount": 100.05, "cost_amount": cost},
            lines, status=status,
        )

    def purchase(self, period, day):
        return self.post(
            period, day, "SupplierInvoice", {"total_amount": 300.01},
            [("1300", 300.01, 0), ("2100", 0, 300.01)],
        )

    def report(self, period):
        self.db.commit()
        response = self.client.get(f"/api/reports/{period.id}/predictive", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def populate_window(self, skip_day=None, missing_cost_day=None):
        self.purchase(self.period, "2026-01-01")
        for offset in range(14):
            day = date(2026, 1, 1) + timedelta(days=offset)
            if day.day != skip_day:
                self.sale(self.period, day.isoformat(), cost=0 if day.day == missing_cost_day else 60.03)

    def test_requires_authenticated_owner(self):
        endpoint = "/api/reports/{}/predictive"
        self.assertEqual(self.client.get(endpoint.format(self.period.id)).status_code, 401)
        foreign = self.client.get(endpoint.format(self.foreign.id), headers=self.headers)
        missing = self.client.get(endpoint.format(1000000), headers=self.headers)
        self.assertEqual(foreign.status_code, 404)
        self.assertEqual(foreign.json(), missing.json())

    def test_empty_period_does_not_borrow_another_periods_journals(self):
        self.sale(self.other_period, "2026-01-04")
        self.purchase(self.foreign, "2026-01-05")
        result = self.report(self.period)
        self.assertEqual(result["status"], "empty")
        self.assertEqual(result["coverage"]["entry_count"], 0)
        self.assertEqual(result["daily"], [])
        self.assertFalse(result["outlook"]["available"])

    def test_posted_movements_tie_to_evidence_and_exclude_drafts(self):
        purchase = self.purchase(self.period, "2026-01-01")
        sale = self.sale(self.period, "2026-01-02")
        self.sale(self.period, "2026-01-02", status="draft")
        self.sale(self.other_period, "2026-01-02")
        result = self.report(self.period)
        self.assertEqual(result["currency"], "THB")
        amounts = {m["key"]: m["amount"] for m in result["metrics"]}
        self.assertEqual(amounts["inventory"], 239.98)
        # The inventory purchase on credit contributes zero to working capital.
        self.assertEqual(amounts["working_capital"], 40.02)
        self.assertEqual(result["coverage"]["entry_count"], 2)
        days = result["daily"]
        self.assertEqual([d["date"] for d in days], ["2026-01-01", "2026-01-02"])
        for row, expected in zip(days, [purchase, sale]):
            self.assertEqual(len(row["evidence"]), 1)
            self.assertEqual({k: row["evidence"][0][k] for k in expected}, expected)
        reversals = [p for p in result["turning_points"] if p["metric"] == "inventory"]
        self.assertEqual([(p["date"], p["amount"]) for p in reversals], [("2026-01-02", -60.03)])
        self.assertFalse(result["outlook"]["available"])

    def test_seven_day_projection_rounds_half_cents_and_labels_dates(self):
        self.populate_window()
        result = self.report(self.period)
        # 14 sales x (100.05 - 60.03), and a 300.01 inventory purchase on credit.
        outlook = result["outlook"]
        self.assertTrue(outlook["available"], outlook["reason"])
        self.assertEqual(outlook["horizon_days"], 7)
        self.assertEqual((outlook["start_date"], outlook["end_date"]), ("2026-01-15", "2026-01-21"))
        self.assertEqual(outlook["working_capital"], 280.14)
        self.assertEqual(outlook["inventory"], -270.21)

    def test_sparse_dates_withhold_projection(self):
        self.populate_window(skip_day=8)
        result = self.report(self.period)
        self.assertFalse(result["outlook"]["available"])
        self.assertIsNone(result["outlook"]["inventory"])
        self.assertIsNone(result["outlook"]["working_capital"])

    def test_unbalanced_journal_is_excluded_from_actuals_and_blocks_projection(self):
        self.populate_window()
        self.post(
            self.period, "2026-01-13", "SupplierInvoice", {"total_amount": 999},
            [("1300", 999, 0), ("2100", 0, 9)],
        )
        result = self.report(self.period)
        amounts = {item["key"]: item["amount"] for item in result["metrics"]}
        self.assertEqual(amounts["inventory"], -540.41)
        self.assertEqual(amounts["working_capital"], 560.28)
        self.assertEqual(result["coverage"]["entry_count"], 15)
        self.assertFalse(result["outlook"]["available"])

    def test_missing_sale_cost_withholds_projection(self):
        self.populate_window(missing_cost_day=8)
        result = self.report(self.period)
        self.assertFalse(result["outlook"]["available"])
        self.assertTrue(result["risks"])

    def test_balanced_duplicate_journal_lines_do_not_inflate_report(self):
        self.populate_window()
        self.post(self.period, "2026-01-12", "SupplierInvoice", {"total_amount": 50},
                  [("1300", 50, 0), ("2100", 0, 50)] * 2)
        result = self.report(self.period)
        self.assertEqual(result["coverage"]["entry_count"], 15)
        self.assertIn("source_amount_mismatch", {risk["code"] for risk in result["risks"]})
        self.assertFalse(result["outlook"]["available"])

    def test_critical_findings_are_scoped_and_resolution_releases_projection(self):
        self.populate_window()
        foreign_finding = AgentValidation(period_id=self.foreign.id, severity="critical", status="fail")
        self.db.add(foreign_finding)
        self.assertTrue(self.report(self.period)["outlook"]["available"])
        finding = AgentValidation(period_id=self.period.id, severity="critical", status="fail")
        self.db.add(finding)
        self.assertFalse(self.report(self.period)["outlook"]["available"])
        finding.ack_status = "acknowledged"
        self.assertFalse(self.report(self.period)["outlook"]["available"])
        finding.ack_status = "fixed"
        self.assertTrue(self.report(self.period)["outlook"]["available"])


if __name__ == "__main__":
    unittest.main()
