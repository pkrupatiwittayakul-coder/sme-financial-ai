# SME MiroFish Financial Reporting

SME MiroFish turns Excel and CSV exports into financial statements. The company’s approved ontology defines what each row represents, what its columns mean, and which values enter the ledger. Every reported income figure can be traced back to its journal and imported row.

## Run locally

From the project folder, use Python 3.11 or 3.12 in a virtual environment. Copy `.env.example` to `.env` to keep the SQLite database in the project folder. Start the server with these commands.

```sh
python -m pip install -r requirements.txt
python -m uvicorn backend.main:app --reload
```

Open the [dashboard](http://localhost:8000). The [interactive API reference](http://localhost:8000/docs) lists the routes and their inputs. An optional `ANTHROPIC_API_KEY` enables model-assisted suggestions. Set a private `SECRET_KEY` to keep sign-in sessions valid across restarts.

## Work through a reporting period

1. **Interpret the source.** Choose a company and period, upload a CSV or workbook, then open **File meanings**. Each populated worksheet can have its own row type and field meanings. Choose **Operational record only** for data such as inspections that should never create a journal.
2. **Approve the graph.** Review the fields, constraints and relationships. Approving the period graph issues the results. A staged correction leaves the last issued figures available until you approve it.
3. **Validate the evidence.** Open **Validation** to inspect exceptions. For an invoice linked to a receipt, use order and item identifiers to find the matching line, then compare billed and received quantities. An ambiguous or missing match stays visible.
4. **Read the reports.** Open an income-statement line to inspect the journal and original row. The trial balance and movement reports show posted activity. Ending balances require opening balances. The seven-day outlook requires 14 consecutive days of postings through period end, costed sales and purchases, and sufficient data quality.
5. **Ask about a change.** In Chat, choose a second period from the same company to see how changes in revenue and cost explain the change in gross profit. Follow the cited rows to check the figures.

For a cross-file check, add the relationship in the graph and put the field mapping in the invoice entity’s constraints. Use the attribute names you approved for the two files.

```json
{
  "references": [{
    "entity": "GoodsReceiptLine",
    "on": {"order_ref": "order_no", "item": "item_code"},
    "compare": {"quantity": "received_qty"}
  }]
}
```

The posting rules treat supported sales as cash and supported purchases as inventory bought on account. Bank imports provide reconciliation evidence. Negative sales and purchase amounts stay available for review.

## Verify with the till export

Upload the till sample to an empty THB period. [Download the sample CSV](sample_data/till_export_2026-01.csv). Choose sales and give these columns their business meanings.

| Source column | Meaning | Accounting role |
|---|---|---|
| `FD0` | Transaction date | `date` |
| `M17` | Catalogue value before discounts | Leave unassigned |
| `M42` | Amount realized after discounts | `sales_amount` |
| `C88` | Cost of goods sold | `cost_amount` |
| `Z09` | Shift code | Leave unassigned |

Approve the file meaning and graph. The income statement should show **THB 840 revenue, THB 500 cost and THB 340 gross profit**. Using `M17` for sales instead would produce THB 1,200 revenue. Open **Revenue** to see which column produced the issued amount.

Run `python -m unittest discover` for the reconciliation and workflow tests. The [original design report](docs/MVP_v2_Report.pdf) records the reasoning behind the ontology and graph.
