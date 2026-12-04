"""Check workbook, period and graph evidence through the owner's application routes."""
from io import BytesIO

from openpyxl import Workbook

from tests.test_framework_journey import FrameworkClientCase


def workbook_bytes(sheets):
    workbook = Workbook()
    workbook.remove(workbook.active)
    for name, rows in sheets.items():
        sheet = workbook.create_sheet(name)
        for row in rows:
            sheet.append(row)
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


class FrameworkSourceTests(FrameworkClientCase):
    def period_for(self, label="January close", start="2026-01-01", end="2026-01-31"):
        return self.request("POST", f"/api/companies/{self.company}/periods", json={
            "label": label, "start_date": start, "end_date": end,
        })["id"]

    def upload_book(self, period, data):
        return self.client.post("/api/upload/auto", data={"company_id": self.company, "period_id": period},
                                files={"file": ("branch-close.xlsx", data,
                                               "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})

    def test_named_sheets_preserve_physical_row_period_and_issued_graph_on_failed_rebuild(self):
        self.period = self.period_for()
        other = self.period_for("February close", "2026-02-01", "2026-02-28")
        headings = ["date", "branch_id", "sku_id", "sales_amount", "cost_amount"]
        book = workbook_bytes({
            "Sales A": [headings, [], ["2026-01-07", "A04", "L-9", 840, 500]],
            "Notes": [["Empty worksheet"]],
            "Sales B": [headings, ["2026-01-08", "B01", "X-8", 125, 75]],
        })
        upload = self.upload_book(self.period, book)
        self.assertTrue(upload.is_success, upload.text)
        sheets = {f["sheet_name"]: f["file_id"] for f in upload.json()["files"]}
        self.assertEqual(set(sheets), {"Sales A", "Sales B"})
        self.assertNotEqual(sheets["Sales A"], sheets["Sales B"])
        self.approve_graph()
        self.assertEqual(self.amounts()["revenue"], 965)
        self.assertEqual(self.request("GET", f"/api/records/list/{other}"), [])

        periods = {p["id"]: p for p in self.request("GET", f"/api/companies/{self.company}/periods")}
        self.assertEqual((periods[self.period]["label"], periods[self.period]["start_date"], periods[self.period]["end_date"]),
                         ("January close", "2026-01-01", "2026-01-31"))
        records = self.request("GET", f"/api/records/list/{self.period}")
        self.assertEqual(len(records), 2)
        original = next(row for row in records if row["file_id"] == sheets["Sales A"])
        raw_id = original["raw_record_id"]
        source_url = f"/api/records/{self.period}/source/{raw_id}"
        source = self.request("GET", source_url)
        self.assertEqual((source["source_row"], source["worksheet_row"], source["raw_data"]["sku_id"]), (2, 3, "L-9"))
        self.assertEqual(self.client.get(f"/api/records/{other}/source/{raw_id}").status_code, 404)
        branch, = [link for link in source["relationships"] if link["type"] == "sold_at"]
        self.assertEqual((branch["source"]["type"], branch["source"]["name"], branch["target"]["type"]),
                         ("Branch", "A04", "SalesTxn"))
        self.assertTrue(any(link["type"] == "generates" and link["target"]["type"] == "Journal"
                            for link in source["relationships"]))
        self.assertTrue(any(link["type"] == "posts_to" and link["target"]["type"] == "Account"
                            for link in source["relationships"]))

        # The source still points to the original signed-off graph while deletion
        # of one relationship is being reviewed. Abort a real SQL write midway
        # through posting and verify both the numbers and links survive.
        graph = self.design()["graph"]
        relation = next(e for e in graph["edges"] if e["label"] == "sold_at")
        self.request("DELETE", f"/api/design/relation/{relation['rel_id']}")
        state = self.design()["review"]
        self.assertEqual(state["status"], "needs_ontology_approval")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("CREATE TRIGGER prevent_journal_write BEFORE INSERT ON journal_lines "
                                       "BEGIN SELECT RAISE(ABORT, 'integration test failure'); END")
        try:
            failed = self.client.post(f"/api/design/{self.period}/approve", json={"signature": state["signature"]})
            self.assertGreaterEqual(failed.status_code, 500, failed.text)
        finally:
            with self.engine.begin() as connection:
                connection.exec_driver_sql("DROP TRIGGER prevent_journal_write")
        self.assertEqual(self.amounts()["revenue"], 965)
        last_links = self.request("GET", source_url)["relationships"]
        self.assertIn(branch, last_links)
        self.approve_graph()
        links = self.request("GET", source_url)["relationships"]
        self.assertFalse(any(link["type"] == "sold_at" for link in links))
        self.assertEqual(self.amounts()["revenue"], 965)

    def test_period_ownership_and_workbook_rejection_are_atomic(self):
        self.period = self.period_for()
        self.assertEqual(self.period_for(), self.period)
        invalid = self.client.post(f"/api/companies/{self.company}/periods", json={
            "label": "Inverted", "start_date": "2026-02-20", "end_date": "2026-02-01",
        })
        self.assertEqual(invalid.status_code, 422)
        broken = workbook_bytes({"Good": [["k", "v"], [1, 2]], "Bad": [["value", "value"], [1, 2]]})
        self.assertEqual(self.upload_book(self.period, broken).status_code, 400)
        self.assertEqual(self.request("GET", f"/api/upload/files/{self.period}"), [])

        second_company = self.request("POST", "/api/companies/", json={"name": "Another shop"})["id"]
        cross_company = self.client.post("/api/upload/auto", data={"company_id": second_company, "period_id": self.period},
                                         files={"file": ("export.csv", b"A,B\n1,2\n", "text/csv")})
        self.assertEqual(cross_company.status_code, 404)
        peer = self.request("POST", "/api/auth/register", json={
            "name": "Other user", "email": "peer@example.test", "password": "fixture-password",
        })
        self.client.headers["Authorization"] = "Bearer " + peer["access_token"]
        self.assertEqual(self.client.get(f"/api/companies/{self.company}/periods").status_code, 404)
        self.assertEqual(self.client.get(f"/api/records/list/{self.period}").status_code, 404)
        self.assertEqual(self.upload_book(self.period, broken).status_code, 404)

    def test_signed_credit_rows_require_review_and_real_waste_posts_despite_zero_net_units(self):
        self.period = self.period_for()
        day = "2026-01-18"
        workbook = workbook_bytes({
            "Sales": [
                ["date", "sku_id", "sales_amount", "cost_amount"],
                [day, "S1", 300, 100], [day, "S1", -90, -30],
            ],
            "Purchases": [
                ["date", "supplier_id", "invoice_number", "total_amount"],
                [day, "SUP-1", "CREDIT-2", -45],
            ],
            "Inventory": [
                ["date", "sku_id", "quantity_in", "quantity_waste", "unit_cost"],
                [day, "S1", 1, 1, 15],
            ],
        })
        upload = self.upload_book(self.period, workbook)
        self.assertTrue(upload.is_success, upload.text)
        self.approve_graph()
        self.assertEqual(self.amounts()["revenue"], 300)
        self.assertEqual(self.amounts()["net_profit"], 185)
        records = self.request("GET", f"/api/records/list/{self.period}")
        signed = [r for r in records if r["amount"] < 0]
        self.assertEqual({r["amount"] for r in signed}, {-90, -45})
        for row in signed:
            source = self.request("GET", f"/api/records/{self.period}/source/{row['raw_record_id']}")
            self.assertFalse(any(edge["type"] == "generates" for edge in source["relationships"]))
        report = self.request("GET", f"/api/reports/{self.period}/predictive")
        unposted = next(r for r in report["risks"] if r["code"] == "unposted_sources")
        self.assertEqual(unposted["count"], 2)
        self.assertTrue(unposted["blocks_outlook"])
        self.assertEqual(report["daily"][0]["entry_count"], 2)
        self.assertEqual(report["daily"][0]["inventory"], -115)

    def test_half_cent_event_uses_same_cent_on_each_journal_side(self):
        self.period = self.period_for()
        upload = self.client.post("/api/upload/auto",
            data={"company_id": self.company, "period_id": self.period},
            files={"file": ("sales.csv", b"date,branch_id,sku_id,sales_amount,cost_amount\n2026-01-07,A04,L-9,1.005,0.005\n", "text/csv")})
        upload.raise_for_status()
        self.approve_graph()
        amounts = self.amounts()
        self.assertEqual((amounts["revenue"], amounts["cogs"], amounts["gross_profit"]), (1.01, 0.01, 1.0))
