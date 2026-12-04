"""Exercise the five sequences through the same HTTP routes used by a company owner."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.database import Base, get_db
from backend.main import app
from tests.test_ontology_flow import EXPORT, till_meaning


class FrameworkClientCase(TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch("backend.api.upload.UPLOAD_DIR", folder))
        for service in ("schema_mapper", "entity_designer", "validation_agent", "chat_agent"):
            self.enterContext(patch(f"backend.services.{service}.ANTHROPIC_API_KEY", ""))
        self.engine = create_engine(f"sqlite:///{Path(folder) / 'journey.db'}")
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        sessions = sessionmaker(bind=self.engine)

        def test_db():
            with sessions() as db:
                yield db

        self.enterContext(patch.dict(app.dependency_overrides, {get_db: test_db}))
        self.client = TestClient(app, raise_server_exceptions=False)
        self.addCleanup(self.client.close)
        user = self.request("POST", "/api/auth/register", json={
            "name": "Retail owner", "email": "owner@example.test", "password": "fixture-password",
        })
        self.client.headers["Authorization"] = "Bearer " + user["access_token"]
        self.company = self.request("POST", "/api/companies/", json={
            "name": "Horizon Retail", "currency": "THB",
        })["id"]

    def request(self, method, url, **kwargs):
        response = self.client.request(method, url, **kwargs)
        self.assertTrue(response.is_success, f"{method} {url}: {response.status_code} {response.text}")
        return response.json()

    def design(self):
        return self.request("GET", f"/api/design/{self.period}")

    def edit_meaning(self, meaning):
        file, = self.request("GET", f"/api/interpretations/{self.period}")["files"]
        self.request("PUT", f"/api/interpretations/files/{self.file}",
                     json={"version": file["version"], "interpretation": meaning})

    def approve_graph(self):
        review = self.design()["review"]
        self.assertEqual(review["status"], "needs_ontology_approval")
        result = self.request("POST", f"/api/design/{self.period}/approve", json={"signature": review["signature"]})
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(self.design()["review"]["status"], "approved")

    def amounts(self):
        statement = self.request("GET", f"/api/statements/income/{self.period}")
        return {line["line_type"]: line["amount"] for line in statement["lines"]}


class FrameworkJourneyTests(FrameworkClientCase):
    def test_review_correction_propagates_to_validation_reports_and_chat(self):
        self.upload = self.request("POST", "/api/upload/auto", data={"company_id": self.company},
                                   files={"file": ("till_export_2026-01.csv", EXPORT, "text/csv")})
        self.period = self.upload["period_id"]
        self.file = self.upload["file_id"]
        self.assertEqual(self.upload["status"], "needs_interpretation")
        self.assertEqual(self.request("GET", f"/api/records/list/{self.period}"), [])

        meaning = till_meaning()
        self.edit_meaning(meaning)
        design = self.design()
        till = next(node for node in design["graph"]["nodes"] if node["id"] == "DailyTillEvent")
        stale = design["review"]["signature"]
        constraint = "realized_value <= 800"
        self.request("PATCH", f"/api/design/entity/{till['design_id']}", json={
            "constraints": {"value_rules": [constraint]},
            "objective": "Review unusually large settlements before the retail close.",
        })
        stale_response = self.client.post(f"/api/design/{self.period}/approve", json={"signature": stale})
        self.assertEqual(stale_response.status_code, 409)
        self.assertEqual(self.request("GET", f"/api/records/list/{self.period}"), [])
        self.approve_graph()
        self.assertEqual(self.amounts()["revenue"], 1200)

        # The reviewer realizes M17 is catalogue value. The issued books continue
        # to show the previous approval until the corrected graph is confirmed.
        for field in meaning["fields"]:
            if field["source_column"] == "M17":
                field["role"] = None
            elif field["source_column"] == "M42":
                field["role"] = "sales_amount"
        self.edit_meaning(meaning)
        self.assertEqual(self.amounts()["revenue"], 1200)
        previous = self.request("GET", f"/api/statements/income/{self.period}/evidence/revenue")
        issued = self.request("GET", previous["items"][0]["detail_url"])
        issued_sales, = [field for field in issued["fields"] if field["role"] == "sales_amount"]
        self.assertEqual(issued_sales["source_column"], "M17")
        self.approve_graph()
        self.assertEqual(self.amounts()["revenue"], 840)
        self.assertEqual(self.amounts()["gross_profit"], 340)

        # The constraint belongs to the company's named concept and field. Its
        # evidence must identify the original imported row and its opaque column.
        checked = self.request("POST", f"/api/validate/{self.period}/run")
        failure = next(f for f in checked["findings"] if f["rule_code"] == "ONTOLOGY_VALUE"
                       and f["status"] == "fail" and f["evidence"]["constraint"] == constraint)
        self.assertIn("DailyTillEvent", failure["affected_entities"])
        row, = failure["evidence"]["rows"]
        self.assertEqual((row["file_id"], row["source_row"], row["source_column"]), (self.file, 1, "M42"))
        self.assertEqual(float(row["value"]), 840)

        evidence = self.request("GET", f"/api/statements/income/{self.period}/evidence/revenue")
        self.assertTrue(evidence["reconciled"])
        self.assertEqual((evidence["statement_amount"], evidence["journal_amount"], evidence["total"]), (840, 840, 1))
        entry, = evidence["items"]
        self.assertEqual((entry["file_id"], entry["source_row"], entry["entity_key"]),
                         (self.file, 1, "DailyTillEvent"))
        detail = self.request("GET", entry["detail_url"])
        self.assertEqual(detail["raw_data"]["M42"], "840")
        sales_field, = [field for field in detail["fields"] if field["role"] == "sales_amount"]
        self.assertEqual(sales_field["source_column"], "M42")
        self.assertEqual(self.request("GET", entry["source_url"])["raw_data"]["M42"], "840")

        report = self.request("GET", f"/api/reports/{self.period}/predictive")
        day, = report["daily"]
        self.assertEqual((day["inventory"], day["working_capital"]), (-500, 340))
        self.assertEqual(day["evidence"][0]["entry_id"], entry["entry_id"])
        self.assertFalse(report["outlook"]["available"])
        chat = self.request("POST", "/api/chat/", json={"period_id": self.period, "message": "What is revenue for this period?"})
        self.assertIn("840.00", chat["answer"])
        source = next(item for item in chat["sources"] if item["kind"] == "journal")
        self.assertEqual((source["journal_id"], source["file_id"], source["source_row"]), (entry["entry_id"], self.file, 1))

        self.request("POST", f"/api/pipeline/{self.period}")
        replay = self.request("GET", f"/api/statements/income/{self.period}/evidence/revenue")
        self.assertEqual((replay["journal_amount"], replay["total"]), (840, 1))
