"""Rebuilding the same records must not attach old ledger lines to new postings."""
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.api.pipeline import run_pipeline_internal
from backend.api.entity_design import approve_design
from backend.api.records import extract_business_records, full_process_period
from backend.services.record_extractor import extract_coa_records, extract_sales_records, parse_posting_date
from backend.services.validation_engine import validate_records
from backend.api.statements import generate_statements, get_income_statement
from backend.database import (
    Base, BusinessRecord, ColumnMapping, Company, File, JournalEntry, JournalLine, Period, RawRecord, StatementLine,
)


class RepostingTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine('sqlite://')
        self.addCleanup(engine.dispose)
        with engine.connect() as connection:
            connection.execute(text("PRAGMA foreign_keys = ON"))
        Base.metadata.create_all(engine)
        self.db = Session(engine)
        self.addCleanup(self.db.close)
        company = Company(name='Example', currency='THB')
        period = Period(company=company, label='January')
        file = File(period=period, file_type='sales', filename='sales.csv')
        self.db.add(file)
        self.db.flush()
        row = {'date': '2026-01-01', 'sku_id': 'A', 'branch_id': 'B', 'sales_amount': 120, 'cost_amount': 45}
        sale = RawRecord(file_id=file.id, row_number=1, raw_data=row)
        skipped = RawRecord(file_id=file.id, row_number=0, raw_data={**row, 'sales_amount': 0})
        self.db.add_all([sale, skipped])
        self.db.flush()
        self.sale_raw_id = sale.id
        self.db.add_all(ColumnMapping(file_id=file.id, raw_column=key, standard_field=key, approved=1) for key in row)
        self.period_id, self.file_id = period.id, file.id
        self.db.commit()
        proposal = run_pipeline_internal(self.period_id, self.db)
        self.assertEqual(proposal["status"], "needs_ontology_approval")
        approve_design(self.period_id, db=self.db, period=period)

    def assert_single_sale(self):
        self.assertEqual(1, self.db.query(JournalEntry).count())
        self.assertEqual(4, self.db.query(JournalLine).count())
        inventory = self.db.query(JournalLine).filter_by(account_code='1300').one()
        self.assertEqual(45, inventory.credit)
        self.assertEqual(self.sale_raw_id, self.db.query(BusinessRecord).one().raw_record_id)

    @patch('backend.services.entity_designer.ANTHROPIC_API_KEY', '')
    @patch('backend.services.validation_agent.ANTHROPIC_API_KEY', '')
    def test_pipeline_can_repost_a_period(self):
        for _ in range(2):
            result = run_pipeline_internal(self.period_id, self.db)
            self.assertEqual(120, result['income_statement']['summary']['revenue'])
            self.assert_single_sale()
            self.assertEqual(len(result['income_statement']['lines']),
                             len(get_income_statement(self.period_id, self.db)['lines']))

    def test_regenerating_statements_replaces_the_previous_lines(self):
        extract_business_records(self.file_id, db=self.db)
        full_process_period(self.period_id, db=self.db)
        for _ in range(2):
            statement = generate_statements(self.period_id, self.db)['income_statement']
            stored = get_income_statement(self.period_id, self.db)
            self.assertEqual(statement['lines'], stored['lines'])

    @patch('backend.services.entity_designer.ANTHROPIC_API_KEY', '')
    @patch('backend.services.validation_agent.ANTHROPIC_API_KEY', '')
    def test_new_entries_do_not_inherit_legacy_orphan_lines(self):
        self.db.execute(text('PRAGMA foreign_keys = OFF'))
        self.db.add_all([
            JournalLine(entry_id=1, account_code='4000', credit=60),
            StatementLine(statement_id=1, line_name='Legacy revenue', amount=60),
        ])
        self.db.commit()
        self.db.execute(text('PRAGMA foreign_keys = ON'))
        report = run_pipeline_internal(self.period_id, self.db)
        self.assertEqual(120, report['income_statement']['summary']['revenue'])
        self.assertEqual(report['income_statement']['lines'], get_income_statement(self.period_id, self.db)['lines'])
        self.assert_single_sale()

    def test_reextracting_before_processing_can_repost_a_period(self):
        for _ in range(2):
            extract_business_records(self.file_id, db=self.db)
            full_process_period(self.period_id, db=self.db)
            self.assert_single_sale()

    def test_import_date_cannot_become_a_transaction_date(self):
        sale = extract_sales_records([{'sales_amount': 100}], {'sales_amount': 'sales_amount'}, self.file_id)[0]
        account = extract_coa_records([{'account_code': '1100'}], {'account_code': 'account_code'}, self.file_id)[0]
        self.assertIsNone(sale['date'])
        self.assertIsNone(account['date'])
        self.assertIsNone(parse_posting_date('2026-01'))
        self.assertEqual('2026-01-02', parse_posting_date('2026-01-02 00:00:00').isoformat())

    def test_same_sale_amount_on_different_days_is_not_a_duplicate(self):
        sale = {'id': 1, 'date': '2026-01-01', 'normalized_data': {
            'sales_amount': 120, 'sku_id': 'A', 'branch_id': 'B'}}
        rows = [sale, {**sale, 'id': 2, 'date': '2026-01-02'}, {**sale, 'id': 3}]
        findings = validate_records(rows, 'sales', self.period_id)
        duplicate_ids = [v['business_record_id'] for v in findings if v['validation_type'] == 'duplicate_sales']
        self.assertEqual(duplicate_ids, [3])


if __name__ == '__main__':
    unittest.main()
