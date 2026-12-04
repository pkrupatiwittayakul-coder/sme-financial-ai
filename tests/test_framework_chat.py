from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.database import (
    AgentValidation, Base, BusinessRecord, Company, Entity, Relationship, File, FileInterpretation, FinancialStatement,
    ImportanceScore, JournalEntry, JournalLine, Period, RawRecord, StatementLine, get_db,
)
from backend.main import app


class GroundedChatTests(TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        engine = create_engine(f"sqlite:///{folder}/chat.db")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.session = sessionmaker(bind=engine)
        def test_db():
            with self.session() as db:
                yield db
        self.enterContext(patch.dict(app.dependency_overrides, {get_db: test_db}))
        self.enterContext(patch("backend.services.chat_agent.ANTHROPIC_API_KEY", ""))
        self.client = self.enterContext(TestClient(app, raise_server_exceptions=True))
        self.owner = self.login("owner")
        self.other = self.login("another")
        with self.session.begin() as db:
            company = Company(name="Company", user_id=1, currency="THB")
            other = Company(name="Other company", user_id=2, currency="THB")
            db.add_all([company, other])
            db.flush()
            self.jan = self.books(db, company, "January", 840)
            self.dec = self.books(db, company, "December", 700)
            self.private = self.books(db, other, "Foreign", 998877)
            self.empty = Period(company_id=company.id, label="Empty")
            db.add(self.empty)
            db.flush()
            self.empty_id = self.empty.id

    def login(self, name):
        result = self.client.post("/api/auth/register", json={"name": name, "email": name+"@test.example", "password":"test-password"})
        result.raise_for_status()
        return {"Authorization": "Bearer "+result.json()["access_token"]}

    def books(self, db, company, label, amount):
        period = Period(company_id=company.id, label=label)
        db.add(period)
        db.flush()
        file = File(period_id=period.id, filename=label+".csv")
        db.add(file)
        db.flush()
        meaning = {"entity_key":"TillSale", "record_kind":"sales",
                   "fields":[{"source_column":"M42","attribute":"realized","role":"sales_amount","description":"Realized at till"}]}
        db.add(FileInterpretation(file_id=file.id, signature=label, status="approved", version=2, source="manual", payload=meaning))
        raw = RawRecord(file_id=file.id, row_number=0, raw_data={"M42":amount})
        db.add(raw)
        db.flush()
        record = BusinessRecord(file_id=file.id, raw_record_id=raw.id, record_type="SalesTransaction", normalized_data={
            "ontology":{"entity_key":"TillSale","version":2,"attributes":{"realized":amount}}})
        db.add(record)
        db.flush()
        entry = JournalEntry(period_id=period.id, source_record_id=record.id, status="posted")
        stmt = FinancialStatement(period_id=period.id, statement_type="income_statement")
        finding = AgentValidation(period_id=period.id, severity="warning", status="warning", ack_status="open",
                                  rule_code="TEST", finding=label+" warning")
        db.add_all([entry,stmt,finding])
        db.flush()
        db.add_all([JournalLine(entry_id=entry.id,account_code="1100",account_name="Cash",debit=amount,credit=0),
                    JournalLine(entry_id=entry.id,account_code="4000",account_name="Revenue",debit=0,credit=amount),
                    StatementLine(statement_id=stmt.id, account_code="4000",line_type="revenue",line_name="Revenue",amount=amount),
                    ImportanceScore(object_id=record.id, object_type=record.record_type, total_score=90, level="High", reason=label+" risk")])
        return {"period":period.id,"entry":entry.id,"record":record.id,"statement":stmt.id,"finding":finding.id}

    def ask(self, question, **params):
        return self.client.post("/api/chat/", headers=self.owner, json={"message":question,"period_id":self.jan["period"],**params})

    def test_issued_amount_source_meaning_and_ledger_drilldown(self):
        response = self.ask("What is revenue for this period?").json()
        self.assertIn("THB 840.00", response["answer"])
        self.assertIn("last issued", response["answer"])
        self.assertEqual(response["model"], "local")
        self.assertEqual(response["sources"][0]["statement_id"], self.jan["statement"])
        entry = next(s for s in response["sources"] if s["kind"]=="journal")
        self.assertEqual((entry["source_row"],entry["record_id"],entry["filename"]),(1,self.jan["record"],"January.csv"))
        meaning = self.ask("What does M42 mean?").json()
        self.assertIn("TillSale.realized (sales_amount)", meaning["answer"])
        self.assertIn("Data row 1: M42 = 840", meaning["answer"])
        source_follow = self.ask("Show the evidence", session_id=meaning["session_id"]).json()
        self.assertEqual(source_follow["sources"], meaning["sources"])
        detail = self.ask("Journal #"+str(entry["journal_id"])).json()
        self.assertIn("4000 Revenue",detail["answer"])
        self.assertIn("realized: 840",detail["answer"])
        self.assertIn("January warning",self.ask("Any flagged exceptions?").json()["answer"])
        self.assertNotIn("Foreign",self.ask("Top risk records").json()["answer"])

    def test_followup_comparison_and_fresh_evidence(self):
        result = self.ask("Compare revenue", compare_period_id=self.dec["period"]).json()
        self.assertIn("THB 140.00",result["answer"])
        self.assertEqual({s["period_id"] for s in result["sources"]},{self.jan["period"],self.dec["period"]})
        with self.session.begin() as db:
            line = db.query(StatementLine).filter_by(statement_id=self.jan["statement"]).one()
            line.amount = 930
        follow = self.ask("Where did that come from?", session_id=result["session_id"]).json()
        self.assertIn("THB 930.00",follow["answer"])
        self.assertIn("does not reconcile",follow["answer"])
        self.assertNotIn("Change in",follow["answer"])
        history = self.client.get(f"/api/chat/history/{result['session_id']}",headers=self.owner).json()
        self.assertEqual(len(history),4)
        self.assertEqual(history[-1]["sources"],follow["sources"])

    def test_no_cross_company_or_cross_period_reuse(self):
        result = self.ask("Any flagged exceptions?").json()
        session_id = result["session_id"]
        self.assertEqual(self.ask("Revenue?",compare_period_id=self.private["period"]).status_code,404)
        self.assertEqual(self.ask("Revenue?",period_id=self.private["period"]).status_code,404)
        self.assertEqual(self.ask("Revenue?",session_id=session_id,period_id=self.dec["period"]).status_code,404)
        self.assertEqual(self.client.get(f"/api/chat/history/{session_id}",headers=self.other).status_code,404)
        self.assertEqual(self.client.get(f"/api/chat/history/{session_id}").status_code,401)
        self.assertEqual(self.client.post("/api/chat/",json={"period_id":1,"message":"Revenue?"}).status_code,401)
        for kind, key in (("journal","entry"),("record","record"),("finding","finding")):
            foreign = self.ask(f"{kind} #{self.private[key]}").json()
            self.assertEqual(foreign["sources"],[])
            self.assertNotIn("Foreign",foreign["answer"])

    def test_missing_ambiguous_and_unsupported_are_not_totals(self):
        none = self.ask("Revenue?",period_id=self.empty_id).json()
        self.assertIn("no issued",none["answer"])
        self.assertNotIn("0.00",none["answer"])
        for q in ("What profit did we make?", "Compare revenue", "Which branch had the highest revenue?",
                  "How much revenue last Tuesday?", "What did the CEO earn?"):
            result = self.ask(q).json()
            self.assertEqual(result["sources"],[],q)
            self.assertNotIn("840",result["answer"])
        self.assertIn("4000 Revenue",self.ask("Trial balance").json()["answer"])

    def test_margin_and_provider_route_are_calculated_from_issued_figures(self):
        with self.session.begin() as db:
            db.add(StatementLine(statement_id=self.jan["statement"], account_code="", line_type="gross_profit",
                                 line_name="Gross Profit", amount=840))
        margin = self.ask("What's the gross profit margin?").json()
        self.assertIn("100.00%", margin["answer"])
        self.assertIn("gross profit ÷ revenue", margin["answer"])
        self.assertIn("calculation", {s["kind"] for s in margin["sources"]})
        with patch("backend.services.chat_agent.ANTHROPIC_API_KEY", "test"), patch(
                "backend.services.chat_agent.anthropic.Anthropic") as provider:
            response = provider.return_value.__enter__.return_value.messages.create.return_value
            response.content = [type("Text", (), {"text": "revenue"})()]
            routed = self.ask("How big was the top line?").json()
            self.assertIn("840.00", routed["answer"])
            self.assertTrue(routed["sources"])
            response.content[0].text = "invented amount 20000"
            invalid = self.ask("Unknown question?").json()
            self.assertNotIn("20000", invalid["answer"])
            self.assertEqual(invalid["sources"], [])

    def test_gross_profit_change_reconciles_to_revenue_and_cogs(self):
        with self.session.begin() as db:
            for books, cost, gross in ((self.jan, 500, 340), (self.dec, 440, 260)):
                db.add_all([
                    JournalLine(entry_id=books["entry"], account_code="5000", account_name="COGS", debit=cost, credit=0),
                    JournalLine(entry_id=books["entry"], account_code="1300", account_name="Inventory", debit=0, credit=cost),
                    StatementLine(statement_id=books["statement"], account_code="5000", line_name="Cost of Goods Sold",
                                  line_type="cogs", amount=cost),
                    StatementLine(statement_id=books["statement"], account_code="", line_name="Gross Profit",
                                  line_type="gross_profit", amount=gross),
                ])
        question = "Why did gross profit change?"
        missing = self.ask(question).json()
        self.assertIn("second reporting period", missing["answer"])
        self.assertFalse(missing["sources"])
        result = self.ask(question, compare_period_id=self.dec["period"]).json()
        self.assertIn("revenue changed by THB +140.00 and COGS by THB +60.00", result["answer"])
        self.assertIn("gross profit change of THB +80.00", result["answer"])
        self.assertEqual({(s["period_id"],s["line_key"]) for s in result["sources"] if s["kind"]=="statement_line"},
                         {(p,k) for p in (self.jan["period"],self.dec["period"]) for k in ("revenue","cogs","gross_profit")})
        journals = [s for s in result["sources"] if s["kind"]=="journal"]
        self.assertEqual(len(journals),2)
        for item in journals:
            self.assertTrue(item["raw_record_id"])
            self.assertTrue(item["source_url"])

    def test_record_drilldown_links_observed_cross_file_rows(self):
        with self.session.begin() as db:
            sales = db.get(BusinessRecord, self.jan["record"])
            deposit = File(period_id=self.jan["period"], filename="bank.csv")
            db.add(deposit)
            db.flush()
            raw = RawRecord(file_id=deposit.id, row_number=2, raw_data={"Deposit":840})
            db.add(raw)
            db.flush()
            deposit_id = raw.id
            left = Entity(period_id=self.jan["period"], entity_type="TillSale", entity_name="Sale 1",
                          attributes={"raw_record_id":sales.raw_record_id,"record_id":sales.id,"file_id":sales.file_id})
            right = Entity(period_id=self.jan["period"], entity_type="BankDeposit", entity_name="Deposit 1",
                           attributes={"raw_record_id":raw.id,"file_id":deposit.id})
            db.add_all([left,right])
            db.flush()
            db.add(Relationship(source_entity_id=left.id, target_entity_id=right.id, relationship_type="settles",
                                evidence="Comparison: matched", business_record_id=sales.id))
        result = self.ask(f"record #{self.jan['record']}").json()
        self.assertIn("Deposit 1 (settles). Comparison: matched", result["answer"])
        linked = next(s for s in result["sources"] if s.get("raw_record_id")==deposit_id)
        row = self.client.get(linked["detail_url"],headers=self.owner).json()
        self.assertEqual(row["raw_data"],{"Deposit":840})
