"""Reconcile the three bundled January workbooks through the dashboard's upload API."""
import unittest
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.database import Base, BusinessRecord, JournalEntry, JournalLine, get_db
from backend.main import app

SAMPLES = Path(__file__).resolve().parents[1] / "sample_data"


def workbook_rows(name):
    book = load_workbook(SAMPLES / name, read_only=True, data_only=True)
    try:
        values = iter(book.active.values)
        headers = next(values)
        return [dict(zip(headers, row)) for row in values]
    finally:
        book.close()


class SamplePeriodTests(unittest.TestCase):
    @patch("backend.services.schema_mapper.ANTHROPIC_API_KEY", "")
    @patch("backend.services.entity_designer.ANTHROPIC_API_KEY", "")
    @patch("backend.services.validation_agent.ANTHROPIC_API_KEY", "")
    def test_january_excel_import_reconciles_to_source_by_posting_day(self):
        sales = workbook_rows("sales_jan2026.xlsx")
        purchases = workbook_rows("purchases_jan2026.xlsx")
        stock = workbook_rows("inventory_jan2026.xlsx")
        self.assertEqual(len(sales), 2325)
        inventory, working_capital = defaultdict(Decimal), defaultdict(Decimal)
        for sale in sales:
            cost = Decimal(str(sale["cost_amount"]))
            inventory[sale["date"]] -= cost
            working_capital[sale["date"]] += Decimal(str(sale["sales_amount"])) - cost
        for purchase in purchases:
            inventory[purchase["invoice_date"]] += Decimal(str(purchase["total_amount"]))
        write_offs = [row for row in stock if row["waste_value"]]
        self.assertEqual(len(write_offs), 59)
        self.assertEqual({row["period"] for row in write_offs}, {"2026-01"})
        waste_total = sum(Decimal(str(row["waste_value"])) for row in write_offs)

        temp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch("backend.api.upload.UPLOAD_DIR", temp))
        engine = create_engine(f"sqlite:///{temp}/acceptance.db")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine)

        def test_db():
            with sessions() as session:
                yield session

        self.enterContext(patch.dict(app.dependency_overrides, {get_db: test_db}))
        client = TestClient(app)
        self.addCleanup(client.close)

        def post(path, **kwargs):
            response = client.post(path, **kwargs)
            response.raise_for_status()
            return response.json()

        user = post("/api/auth/register", json={
            "name": "Workbook test", "email": "sample@example.test", "password": "local-test-only",
        })
        client.headers["Authorization"] = "Bearer " + user["access_token"]
        company = post("/api/companies/", json={"name": "Sample Retail", "currency": "THB"})
        for name in ["purchases_jan2026.xlsx", "inventory_jan2026.xlsx", "sales_jan2026.xlsx"]:
            with (SAMPLES / name).open("rb") as workbook:
                upload = post("/api/upload/auto", data={"company_id": company["id"]},
                              files={"file": (name, workbook)})
        period = upload["period_id"]
        post(f"/api/pipeline/{period}/confirm")
        response = client.get(f"/api/reports/{period}/predictive")
        response.raise_for_status()
        report = response.json()

        with sessions() as db:
            journals = (db.query(BusinessRecord.record_type, JournalEntry.date, JournalEntry.source_record_id)
                        .join(JournalEntry, JournalEntry.source_record_id == BusinessRecord.id)
                        .filter(JournalEntry.period_id == period, JournalEntry.status == "posted").all())
            self.assertEqual(Counter(row.record_type for row in journals),
                             {"SalesTransaction": len(sales), "SupplierInvoice": len(purchases),
                              "InventoryMovement": len(write_offs)})
            self.assertEqual(len({row.source_record_id for row in journals}), len(journals))
            self.assertTrue(all(row.date is None for row in journals if row.record_type == "InventoryMovement"))
            waste_debits = (db.query(JournalLine.debit).join(JournalEntry)
                            .filter(JournalEntry.period_id == period, JournalEntry.date.is_(None),
                                    JournalLine.account_code == "5200").all())
            self.assertEqual(sum(Decimal(str(value)) for (value,) in waste_debits), waste_total)

        self.assertEqual(report["coverage"]["entry_count"], len(sales) + len(purchases))
        self.assertEqual([day["date"] for day in report["daily"]], sorted(inventory))
        expected = {"inventory": inventory, "working_capital": working_capital}
        for key, amounts in expected.items():
            for day in report["daily"]:
                self.assertEqual(Decimal(str(day[key])), amounts[day["date"]], (key, day["date"]))
            metric = next(item for item in report["metrics"] if item["key"] == key)
            self.assertEqual(Decimal(str(metric["amount"])), sum(amounts.values()))
        self.assertEqual(report["undated"]["entry_count"], len(write_offs))
        for key in expected:
            self.assertEqual(Decimal(str(report["undated"][key])), -waste_total, key)
        risk = next(item for item in report["risks"] if item["code"] == "invalid_dates")
        self.assertEqual(risk["count"], len(write_offs))
        self.assertFalse(report["outlook"]["available"])
