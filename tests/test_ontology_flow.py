"""Exercise new file meanings from the real upload API through persisted journals."""
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.database import Base, BusinessRecord, JournalEntry, JournalLine, RawRecord, get_db
from backend.main import app


EXPORT = (Path(__file__).resolve().parents[1] / "sample_data" / "till_export_2026-01.csv").read_bytes()


def field(column, attribute, role, description):
    return {"source_column": column, "attribute": attribute, "role": role, "description": description}


def till_meaning():
    return {
        "entity_key": "DailyTillEvent", "record_kind": "sales",
        "description": "A single store till settlement with catalogue and realized values.",
        "fields": [
            field("FD0", "event_day", "date", "Day recorded at the till"),
            field("M17", "catalogue_value", "sales_amount", "Catalogue value"),
            field("M42", "realized_value", None, "Amount realized after discounts"),
            field("C88", "inventory_cost", "cost_amount", "Inventory cost of the sale"),
            field("Z09", "shift_code", None, "Operator shift identifier"),
        ],
    }


class OntologyFlowTests(TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch("backend.api.upload.UPLOAD_DIR", folder))
        self.enterContext(patch("backend.services.schema_mapper.ANTHROPIC_API_KEY", ""))
        self.enterContext(patch("backend.services.validation_agent.ANTHROPIC_API_KEY", ""))
        self.enterContext(patch("backend.services.entity_designer.ANTHROPIC_API_KEY", ""))
        engine = create_engine(f"sqlite:///{folder}/review.db")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.sessions = sessionmaker(bind=engine)

        def test_db():
            with self.sessions() as db:
                yield db

        self.enterContext(patch.dict(app.dependency_overrides, {get_db: test_db}))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.headers = self.register("owner")
        self.company = self.company_for(self.headers, "Branch operator")

    def register(self, name):
        response = self.client.post("/api/auth/register", json={
            "name": name, "email": f"{name}@example.test", "password": "fixture-password",
        })
        response.raise_for_status()
        return {"Authorization": "Bearer " + response.json()["access_token"]}

    def company_for(self, headers, name):
        response = self.client.post("/api/companies/", headers=headers, json={"name": name, "currency": "THB"})
        response.raise_for_status()
        return response.json()["id"]

    def upload(self, raw=EXPORT, *, name="ledgerX.csv", company=None, headers=None):
        response = self.client.post("/api/upload/auto", headers=headers or self.headers,
                                    data={"company_id": company or self.company},
                                    files={"file": (name, raw, "text/csv")})
        response.raise_for_status()
        return response.json()

    def file_review(self, upload):
        response = self.client.get(f"/api/interpretations/{upload['period_id']}", headers=self.headers)
        response.raise_for_status()
        return next(f for f in response.json()["files"] if f["file_id"] == upload["file_id"])

    def submit(self, rev, meaning, headers=None):
        return self.client.put(f"/api/interpretations/files/{rev['file_id']}", headers=headers or self.headers,
                               json={"version": rev["version"], "interpretation": meaning})

    def confirm(self, upload):
        period = upload["period_id"]
        review = self.client.get(f"/api/design/{period}", headers=self.headers).json()["review"]
        result = self.client.post(f"/api/design/{period}/approve", headers=self.headers,
                                  json={"signature": review["signature"]})
        result.raise_for_status()
        return result.json()

    def assert_no_postings(self, period):
        with self.sessions() as db:
            self.assertEqual(db.query(JournalEntry).filter_by(period_id=period).count(), 0)

    def assert_sale(self, upload, expected_revenue):
        period = upload["period_id"]
        response = self.client.get(f"/api/statements/income/{period}", headers=self.headers)
        response.raise_for_status()
        amounts = {line["line_type"]: line["amount"] for line in response.json()["lines"]}
        self.assertEqual(amounts["revenue"], expected_revenue)
        self.assertEqual(amounts["gross_profit"], expected_revenue - 500)
        with self.sessions() as db:
            entry = db.query(JournalEntry).filter_by(period_id=period).one()
            record = db.get(BusinessRecord, entry.source_record_id)
            raw = db.get(RawRecord, record.raw_record_id)
            self.assertEqual((raw.file_id, raw.row_number), (upload["file_id"], 0))
            self.assertEqual(raw.raw_data["M42"], "840")
            self.assertEqual(record.normalized_data["ontology"]["entity_key"], "DailyTillEvent")
            self.assertEqual(record.normalized_data["ontology"]["attributes"]["shift_code"], "A1")
            revenue = db.query(JournalLine).filter_by(entry_id=entry.id, account_code="4000").one()
            self.assertEqual(revenue.credit, expected_revenue)

    def test_new_model_meaning_requires_approval_and_correction_changes_the_ledger(self):
        meaning = till_meaning()
        proposal = {"entities": [{"entity_key": meaning["entity_key"], "category": "Event"}],
                    "relations": [], "interpretation": meaning}
        with patch("backend.services.entity_designer.ANTHROPIC_API_KEY", "offline-fixture"), \
             patch("backend.services.entity_designer._llm_design", return_value=proposal) as designer:
            upload = self.upload()
        designer.assert_called_once()
        self.assertEqual(upload["status"], "needs_interpretation")
        self.assert_no_postings(upload["period_id"])
        review = self.file_review(upload)
        self.assertEqual(review["status"], "proposed")
        self.assertEqual(review["interpretation"]["entity_key"], "DailyTillEvent")
        self.assertEqual(review["sample_rows"][0]["M17"], "1200")

        # A retry or lower-level processing route must not turn a proposal into a posting.
        for path in (f"/api/pipeline/{upload['period_id']}", f"/api/records/extract/{upload['file_id']}",
                     f"/api/records/process/{upload['period_id']}"):
            response = self.client.post(path, headers=self.headers)
            self.assertIn(response.status_code, (200, 409))
            self.assert_no_postings(upload["period_id"])

        self.submit(review, meaning).raise_for_status()
        self.assert_no_postings(upload["period_id"])
        self.confirm(upload)
        self.assert_sale(upload, 1200)
        corrected = deepcopy(meaning)
        corrected["fields"][1]["role"] = None
        corrected["fields"][2]["role"] = "sales_amount"
        approved = self.file_review(upload)
        self.submit(approved, corrected).raise_for_status()
        self.assert_sale(upload, 1200)
        self.confirm(upload)
        self.assert_sale(upload, 840)
        self.assertEqual(self.submit(review, meaning).status_code, 409)
        self.assert_sale(upload, 840)

    def test_reclassifying_financial_rows_clears_the_previous_statement(self):
        upload = self.upload()
        self.submit(self.file_review(upload), till_meaning()).raise_for_status()
        self.confirm(upload)
        self.assert_sale(upload, 1200)
        correction = till_meaning()
        correction.update(record_kind="custom", entity_key="SalesTransaction",
                          description="Till simulation used in staff training")
        for binding in correction["fields"]:
            binding["role"] = None
        self.submit(self.file_review(upload), correction).raise_for_status()
        self.confirm(upload)
        self.assert_no_postings(upload["period_id"])
        self.assertEqual(self.client.get(f"/api/statements/income/{upload['period_id']}",
                                         headers=self.headers).status_code, 404)
        with self.sessions() as db:
            record = db.query(BusinessRecord).filter_by(file_id=upload["file_id"]).one()
            self.assertEqual(record.record_type, "OntologyRecord")
            self.assertEqual(record.normalized_data["ontology"]["entity_key"], "SalesTransaction")

    def test_nonnumeric_monetary_correction_keeps_last_approved_revenue(self):
        upload = self.upload()
        meaning = till_meaning()
        self.submit(self.file_review(upload), meaning).raise_for_status()
        self.confirm(upload)
        approved = self.file_review(upload)
        bad = deepcopy(meaning)
        bad["fields"][1]["role"] = None
        bad["fields"][-1]["role"] = "sales_amount"  # shift code A1
        response = self.submit(approved, bad)
        self.assertEqual(422, response.status_code)
        self.assertIn("data row 1", response.json()["detail"])
        self.assertIn("Z09", response.json()["detail"])
        self.assertEqual(approved["version"], self.file_review(upload)["version"])
        self.assert_sale(upload, 1200)

    def test_nonfinite_amount_on_familiar_upload_is_kept_for_review(self):
        export = b"date,sku_id,branch_id,sales_amount,cost_amount\n2026-01-07,S1,B1,inf,15\n"
        upload = self.upload(export, name="sales.csv")
        self.assertEqual(upload["status"], "needs_interpretation")
        self.assertIn("sales_amount", upload["warning"])
        self.assertIn("row 1", upload["warning"])
        view = self.file_review(upload)
        self.assertEqual("proposed", view["status"])
        self.assertEqual("inf", view["sample_rows"][0]["sales_amount"])
        self.assert_no_postings(upload["period_id"])

    def test_unfamiliar_nonfinancial_data_preserves_custom_meaning_and_raw_rows(self):
        upload = self.upload(b"W77,F02\nB-08,97\nB-09,83\n", name="qualityX.csv")
        review = self.file_review(upload)
        self.assertEqual(review["interpretation"]["record_kind"], "unknown")
        self.assertEqual(review["status"], "proposed")
        self.assert_no_postings(upload["period_id"])
        meaning = {
            "entity_key": "ColdChainInspection", "record_kind": "custom",
            "description": "An inspection score measured at the branch.",
            "fields": [field("W77", "branch_tag", None, "Branch identifier"),
                       field("F02", "inspection_score", None, "Inspection score out of 100")],
        }
        self.submit(review, meaning).raise_for_status()
        self.confirm(upload)
        graph = self.client.get(f"/api/companies/{self.company}/ontology", headers=self.headers)
        graph.raise_for_status()
        nodes = {node["id"]: node for node in graph.json()["nodes"]}
        node = nodes["ColdChainInspection"]
        self.assertEqual(node["count"], 2)
        self.assertEqual({attr["k"] for attr in node["attrs"]}, {"branch_tag", "inspection_score"})
        self.assertEqual(node["interpretation_files"][0]["file_id"], upload["file_id"])
        self.assertNotIn("UnresolvedRow", nodes)
        with self.sessions() as db:
            rows = (db.query(BusinessRecord, RawRecord)
                    .join(RawRecord, BusinessRecord.raw_record_id == RawRecord.id)
                    .filter(BusinessRecord.file_id == upload["file_id"]).order_by(RawRecord.row_number).all())
            self.assertEqual(len(rows), 2)
            for record, raw in rows:
                ontology = record.normalized_data["ontology"]
                self.assertEqual(ontology["entity_key"], "ColdChainInspection")
                self.assertEqual(ontology["attributes"]["branch_tag"], raw.raw_data["W77"])
                self.assertEqual(Decimal(str(ontology["attributes"]["inspection_score"])),
                                 Decimal(raw.raw_data["F02"]))
        self.assert_no_postings(upload["period_id"])

    def test_unresolved_upload_preserves_prior_approved_statement(self):
        familiar = b"date,branch_id,sku_id,sales_amount,cost_amount\n2026-01-07,B1,K2,150,50\n"
        first = self.upload(familiar, name="sales.csv")
        self.confirm(first)
        pending = self.upload()
        self.assertEqual(pending["period_id"], first["period_id"])
        self.assertEqual(pending["pending_file_ids"], [pending["file_id"]])
        self.assertEqual(pending["status"], "needs_interpretation")
        with self.sessions() as db:
            self.assertEqual(db.query(JournalEntry).filter_by(period_id=first["period_id"]).count(), 1)
            self.assertEqual(db.query(BusinessRecord).filter_by(file_id=pending["file_id"]).count(), 0)
        response = self.client.get(f"/api/statements/income/{first['period_id']}", headers=self.headers)
        response.raise_for_status()
        revenue = next(line for line in response.json()["lines"] if line["line_type"] == "revenue")
        self.assertEqual(revenue["amount"], 150)

    def test_another_company_cannot_inherit_or_approve_a_private_meaning(self):
        upload = self.upload()
        review = self.file_review(upload)
        other = self.register("other")
        self.assertIn(self.client.get(f"/api/interpretations/{upload['period_id']}", headers=other).status_code,
                      (403, 404))
        self.assertIn(self.submit(review, till_meaning(), other).status_code, (403, 404))
        self.assert_no_postings(upload["period_id"])
        self.submit(review, till_meaning()).raise_for_status()
        second_company = self.company_for(self.headers, "Separate company with different ledger codes")
        second = self.upload(company=second_company)
        self.assertEqual(self.file_review(second)["status"], "proposed")
        self.assert_no_postings(second["period_id"])

    def test_graph_move_keeps_approval_and_rejection_blocks_row_while_old_books_survive(self):
        upload = self.upload()
        period = upload["period_id"]
        self.submit(self.file_review(upload), till_meaning()).raise_for_status()
        first = self.confirm(upload)
        graph_url = f"/api/design/{period}"
        graph = self.client.get(graph_url, headers=self.headers).json()
        till = next(node for node in graph["graph"]["nodes"] if node["id"] == "DailyTillEvent")
        node_url = f"/api/design/entity/{till['design_id']}"
        self.client.patch(node_url, headers=self.headers, json={"position_x": 77}).raise_for_status()
        self.assertEqual(self.client.get(graph_url, headers=self.headers).json()["review"], first["review"])
        second = self.confirm(upload)
        self.assertTrue(second["already_approved"])
        self.client.patch(node_url, headers=self.headers, json={"status": "rejected"}).raise_for_status()
        blocked = self.client.get(graph_url, headers=self.headers).json()
        self.assertEqual(blocked["review"]["pending_file_ids"], [upload["file_id"]])
        self.assertNotIn("DailyTillEvent", [node["id"] for node in blocked["graph"]["nodes"]])
        self.assertEqual(self.client.post(graph_url + "/approve", headers=self.headers).status_code, 409)
        self.assert_sale(upload, 1200)

    def test_failed_publication_keeps_previous_approval_and_ledger(self):
        upload = self.upload()
        period = upload["period_id"]
        meaning = till_meaning()
        self.submit(self.file_review(upload), meaning).raise_for_status()
        self.confirm(upload)
        meaning["fields"][1]["role"] = None
        meaning["fields"][2]["role"] = "sales_amount"
        self.submit(self.file_review(upload), meaning).raise_for_status()
        with patch("backend.api.pipeline.run_validation_agent", side_effect=RuntimeError("test failure")):
            with self.assertRaisesRegex(RuntimeError, "test failure"):
                self.confirm(upload)
        self.assert_sale(upload, 1200)
        review = self.client.get(f"/api/design/{period}", headers=self.headers).json()["review"]
        self.assertEqual(review["status"], "needs_ontology_approval")
        self.confirm(upload)
        self.assert_sale(upload, 840)

    def test_trusted_layout_restores_reviewed_constraints_in_a_new_period_but_waits_to_post(self):
        upload = self.upload(name="ledgerX_2026-01.csv")
        meaning = till_meaning()
        rev = self.file_review(upload)
        self.client.put(f"/api/interpretations/files/{rev['file_id']}", headers=self.headers,
                        json={"version": rev["version"], "interpretation": meaning,
                              "auto_apply": True}).raise_for_status()
        graph = self.client.get(f"/api/design/{upload['period_id']}", headers=self.headers).json()["graph"]
        node = next(n for n in graph["nodes"] if n["id"] == "DailyTillEvent")
        config = {"objective": "Review the shift settlement.", "constraints": {"required": ["shift_code"]}}
        self.client.patch(f"/api/design/entity/{node['design_id']}", headers=self.headers, json=config).raise_for_status()
        self.confirm(upload)

        period = self.client.post(f"/api/companies/{self.company}/periods", headers=self.headers,
                                  json={"label": "February", "start_date": "2026-02-01",
                                        "end_date": "2026-02-28"}).json()
        response = self.client.post("/api/upload/auto", headers=self.headers,
                                    data={"company_id": self.company, "period_id": period["id"]},
                                    files={"file": ("ledgerX_2026-02.csv", EXPORT, "text/csv")})
        response.raise_for_status()
        self.assertEqual(response.json()["status"], "needs_ontology_approval")
        graph = self.client.get(f"/api/design/{period['id']}", headers=self.headers).json()["graph"]
        recalled = next(n for n in graph["nodes"] if n["id"] == "DailyTillEvent")
        self.assertEqual(recalled["objective"], config["objective"])
        self.assertEqual(recalled["constraints"], config["constraints"])
        self.assert_no_postings(period["id"])

    def test_bank_statement_remains_reconciliation_evidence(self):
        raw = b"transaction_date,bank_ref,debit_amount,credit_amount,running_balance\n2026-01-12,R1,0,900,3600\n"
        result = self.upload(raw, name="bank_statement.csv")
        view = self.file_review(result)
        self.assertEqual(result["status"], "needs_interpretation")
        self.assertEqual(view["interpretation"]["entity_key"], "BankStatementLine")
        self.submit(view, view["interpretation"]).raise_for_status()
        self.confirm(result)
        self.assert_no_postings(result["period_id"])
        with self.sessions() as db:
            record = db.query(BusinessRecord).filter_by(file_id=result["file_id"]).one()
            attrs = record.normalized_data["ontology"]["attributes"]
            self.assertEqual((attrs["bank_ref"], float(attrs["credit_amount"])), ("R1", 900.0))

    def test_posted_account_links_only_to_a_unique_reviewed_chart_row(self):
        sale = self.upload(b"date,sku_id,sales_amount,cost_amount\n2026-01-07,S,120,30\n", name="sales.csv")
        chart = self.upload(b"account_code,account_name,account_type\n"
                            b"4000,Owner revenue description,Liability\n"
                            b"1100,Cash A,Asset\n1100,Cash B,Asset\n", name="chart_of_accounts.csv")
        self.confirm(chart)
        with self.sessions() as db:
            sales_raw = db.query(RawRecord).filter_by(file_id=sale["file_id"]).one().id
            chart_raw = db.query(RawRecord).filter_by(file_id=chart["file_id"], row_number=0).one().id
            line = db.query(JournalLine).filter_by(account_code="4000").one()
            self.assertEqual(line.credit, 120)
            self.assertNotEqual(line.account_name, "Owner revenue description")

        base = f"/api/records/{sale['period_id']}/source/"
        source = self.client.get(base + str(sales_raw), headers=self.headers).json()
        accounts = {link["target"]["account_code"]: link["target"] for link in source["relationships"]
                    if link["type"] == "posts_to"}
        self.assertEqual(accounts["4000"]["raw_record_id"], chart_raw)
        self.assertEqual(accounts["4000"]["file_id"], chart["file_id"])
        master = self.client.get(accounts["4000"]["source_url"], headers=self.headers).json()
        self.assertEqual(master["raw_data"]["account_name"], "Owner revenue description")
        self.assertNotIn("raw_record_id", accounts["1100"])  # ambiguous
        self.assertNotIn("raw_record_id", accounts["1300"])  # unmatched

    def test_rejected_posting_link_must_be_reconciled_with_the_source_treatment(self):
        raw = b"date,sku_id,sales_amount,cost_amount\n2026-01-07,S1,90,60\n"
        upload = self.upload(raw, name="sales.csv")
        period = upload["period_id"]
        self.confirm(upload)
        graph_url = f"/api/design/{period}"
        graph = self.client.get(graph_url, headers=self.headers).json()["graph"]
        generates = next(e for e in graph["edges"] if e["label"] == "generates")
        self.client.delete(f"/api/design/relation/{generates['rel_id']}", headers=self.headers).raise_for_status()
        rejected = self.client.post(graph_url + "/approve", headers=self.headers)
        self.assertEqual(rejected.status_code, 409)
        self.assertIn("generates", rejected.json()["detail"]["message"])
        self.assertEqual(rejected.json()["detail"]["pending_file_ids"], [upload["file_id"]])
        with self.sessions() as db:
            self.assertEqual(db.query(JournalEntry).filter_by(period_id=period).count(), 1)
        self.client.post(graph_url + "/relation", headers=self.headers, json={
            "from_key": generates["from"], "to_key": generates["to"], "label": "generates",
            "cardinality": generates["card"], "objective": generates["objective"],
        }).raise_for_status()
        self.confirm(upload)
