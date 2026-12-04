# SME Financial Intelligence System

> Convert messy SME records (sales, purchases, inventory, bank) into
> validated, insight-rich financial statements through a **five-sequence AI pipeline**.

Live: <https://sme-financial-ai.onrender.com>
Repo: <https://github.com/pkrupatiwittayakul-coder/sme-financial-ai>

---

## The five-sequence pipeline

| Sequence | What the engine does |
|---|---|
| 1. Interpret sources | Keeps original rows from each CSV and populated Excel worksheet. Proposes a row concept, field meanings and possible accounting roles from headers and examples. A company can opt into reusing a reviewed layout. |
| 2. Approve the graph | Shows source values, editable concepts, constraints and relationships. The owner approves the period graph before any new postings. A changed file meaning or graph requires another approval. |
| 3. Validate business processes | Checks source cells against approved required fields, unique keys, numeric rules and declared document references. Built-in checks cover accounting and inventory exceptions. Findings identify evidence and distinguish unchecked items. |
| 4. Issue statements and management reports | Builds journals from supported accounting events, then calculates income, trial balance and period movements. Each income line opens its contributing journals and original source rows. The seven-day outlook requires adequate coverage. |
| 5. Ask about the books | Retrieves scoped figures, source meanings, findings and records. Compare two periods of the same company, inspect a journal or trace a reported figure to a worksheet. Supported questions work without an external model. |

### Reproduce a corrected interpretation

Upload [the synthetic till export](sample_data/till_export_2026-01.csv) into an empty period. Choose sales, bind `FD0` to the transaction date, `M17` to sales and `C88` to cost. Approve the file meaning, then the graph. The income statement shows revenue of 1,200 and cost of 500. Open the file meaning again and move the sales role to `M42`, the amount realized after discounts. The previously issued statement stays at 1,200 while this correction awaits graph approval. Approve the revised graph to issue revenue of 840 and gross profit of 340. Open Revenue to inspect the contributing journal and original cell.

A custom operational concept, such as a cold-chain inspection, can retain all its attributes without creating a journal. Source rows remain available when a posting is missing. The application flags unsupported or incomplete financial inputs. A bank statement can supply operational evidence for reconciliation. It creates no additional cash postings on import. Supported sales debit Cash & Bank and supported purchases debit inventory and credit payables. Verifying settlement, opening balances or tax treatment requires additional evidence. Negative sales and purchase amounts remain available for review.

### Check a relationship across two files

Bind the invoice and receiving files to separate row concepts. Add a relationship between them in the graph. In the invoice entity's constraints, specify the approved attribute names on each side of the join. For example, this rule compares the billed quantity with the received quantity for the same order and product.

```json
{
  "references": [
    {
      "entity": "GoodsReceiptLine",
      "on": {"order_ref": "order_no", "item": "item_code"},
      "compare": {"quantity": "received_qty"}
    }
  ]
}
```

Approve the graph and open Validation. The result distinguishes a verified comparison, a disagreement, a reference with no compared values, a missing source, and multiple possible matches. Unique matches retain evidence from both files. An invoice number or a graph line on its own does not establish receipt or settlement.

## Repository layout

```
.
├── backend/                          # FastAPI app (the deployed service)
│   ├── api/
│   │   ├── auth.py                   # JWT login / register
│   │   ├── chat.py                   # SQ5 — chat endpoint
│   │   ├── classify.py               # File type classifier
│   │   ├── companies.py              # Company + period CRUD
│   │   ├── entity_design.py          # SQ1 + SQ2 — design + graph API
│   │   ├── interpretations.py        # Review source samples, approve and replay file meanings
│   │   ├── ontology.py               # Ontology graph read + confirm
│   │   ├── pipeline.py               # Full pipeline trigger
│   │   ├── records.py                # Business record reads
│   │   ├── reports.py                # Period-owner predictive report
│   │   ├── schema.py                 # Schema mapping
│   │   ├── statements.py             # Generated financial statements
│   │   ├── upload.py                 # File upload handler
│   │   └── validation_agent.py       # SQ3 — TFRS validation API
│   ├── services/
│   │   ├── accounting_mapper.py      # Account code → chart of accounts
│   │   ├── auth_service.py           # Password hashing + JWT
│   │   ├── chat_agent.py             # SQ5 — evidence-backed chat agent
│   │   ├── design_memory.py          # SQ2 — sha1 memory cache
│   │   ├── entity_designer.py        # SQ1 — LLM entity design
│   │   ├── entity_resolver.py        # Legacy resolver (fallback)
│   │   ├── file_classifier.py        # Detect file type from headers
│   │   ├── file_parser.py            # Excel/CSV → DataFrame
│   │   ├── graph_assembler.py        # SQ2 — graph assembly
│   │   ├── importance_scorer.py      # Risk-score records
│   │   ├── interpretation.py         # Validate row concepts, source bindings and accounting roles
│   │   ├── file_interpretation.py    # Store revisions and company-owned template decisions
│   │   ├── pipeline_progress.py      # SSE progress stream
│   │   ├── predictive_report.py      # Daily posted movements and seven-day scenario
│   │   ├── record_extractor.py       # Extract structured records
│   │   ├── schema_mapper.py          # Map raw columns to schema
│   │   ├── statement_generator.py    # P&L / balance sheet / trial balance
│   │   ├── validation_agent.py       # SQ3 — TFRS rules + LLM validation
│   │   └── validation_engine.py      # Deterministic record validation
│   ├── database.py                   # SQLAlchemy models (all sequences)
│   ├── config.py                     # Settings + env vars
│   ├── dashboard.html                # Single-page UI (Ledger Spark design)
│   └── main.py                       # FastAPI entry point + router wiring
├── sample_data/                      # Excel files to try the dashboard with
├── docs/
│   ├── ADR-001-architecture-hardening.md
│   └── design_prototype.html         # "Ledger Spark" visual reference
├── scripts/
│   └── push_to_github.ps1            # One-click commit + push (Windows)
├── .env.example
├── .gitignore
├── Procfile
├── render.yaml
├── requirements.txt
├── runtime.txt
└── start.sh
```

---

## Database models (key tables)

| Table | Sequence | Purpose |
|---|---|---|
| `companies` / `periods` | — | Multi-tenant company + period scoping |
| `files` | — | Uploaded file metadata |
| `business_records` | — | Extracted, structured records |
| `journal_entries` / `journal_lines` | — | Double-entry journal |
| `financial_statements` / `statement_lines` | — | P&L, balance sheet |
| `file_interpretations` | SQ1 | Current file meaning, review state and revision |
| `interpretation_templates` | SQ2 | Company-owned layout decisions and reuse preference |
| `entity_designs` | SQ1 | LLM-designed entity definitions |
| `entity_relation_designs` | SQ2 | Relationships between entities |
| `design_memory` | SQ2 | sha1-keyed approved-design cache |
| `agent_validations` | SQ3 | TFRS findings (rule + LLM layer, with severity, section ref, evidence, confidence) |
| `chat_sessions` / `chat_messages` | SQ5 | Persistent Q&A history per period |

---

## Run locally

Use Python 3.11 or 3.12 in a virtual environment. To keep the local database in the project folder, copy `.env.example` to `.env` before starting. Install and launch from the repository root.

```sh
python -m pip install -r requirements.txt
python -m uvicorn backend.main:app --reload
```

Open http://localhost:8000. Setting `ANTHROPIC_API_KEY` enables model-assisted proposals, additional validation observations and chat intent selection. The source review, posting, reporting and supported financial questions work without it. Setting a private `SECRET_KEY` keeps login sessions valid across restarts.

## Try the flow

1. Sign in, create a company and select a reporting period. A named period keeps its chosen dates when you upload another file.
2. Upload a CSV or workbook. Open each source under **File meanings**, inspect its rows and choose the accounting treatment. Use **Operational record only** for data with no ledger impact.
3. Review the graph, including entity objectives, constraints and links. Approve the displayed revision to issue the period results. Uploads and staging edits preserve previously issued figures.
4. Open **Validation** to investigate exceptions and their source cells. Review the income statement, trial balance and predictive report. Income lines and posted journals lead back to source evidence.
5. Ask Chat where revenue came from. Select another period from the same company to compare issued figures.

## Key API endpoints

### SQ1 + SQ2 — Entity Design & Graph

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/design/{period_id}/run` | Run the LLM entity designer (SQ1) |
| `GET` | `/api/design/{period_id}` | Get the assembled graph + memory stats |
| `PATCH` | `/api/design/entity/{design_id}` | Edit any field on an entity |
| `POST` | `/api/design/{period_id}/relation` | Add a user-drawn relationship (SQ2) |
| `POST` | `/api/design/{period_id}/approve` | Approve the reviewed graph signature and atomically issue the period |
| `GET` | `/api/interpretations/{period_id}` | Read per-file proposals, revisions, available roles and source examples |
| `PUT` | `/api/interpretations/files/{file_id}` | Approve a versioned file meaning, optionally enable template reuse and stage changes for graph approval |
| `GET` | `/api/companies/{id}/ontology` | Read the ontology graph for a company |

### SQ3 — TFRS / IFRS for SMEs Validation Agent

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/validate/{period_id}/run` | Run the SQ3 validation agent (rules + LLM) |
| `GET` | `/api/validate/{period_id}` | List all findings + summary for a period |
| `PATCH` | `/api/validate/finding/{finding_id}` | Acknowledge / dismiss / mark fixed |

### SQ4 — Predictive report

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/reports/{period_id}/predictive` | Read the signed-in owner’s period movements, evidence, risk flags and conditional seven-day outlook. |

Inventory movement is the change posted to inventory (1300). Working-capital movement combines changes in cash (1100), receivables (1200) and inventory, less the change in payables (2100). Both measures describe activity on the supported accounts. Calculating ending balances also requires opening balances.

The outlook projects the average daily movement over the last 14 calendar days for seven more days. It requires postings on each of those days through the recorded period end, both costed sales and purchases, and no blocking data issues. The report shows undated postings separately. Source samples identify the journal, business record and file, plus the imported row when available.

Run `python -m unittest discover` to check the report against the bundled January sales, purchases and inventory workbooks. The test reconciles daily movements to the source columns. For an older period, review the saved field mappings first, particularly the sales amount and the inventory movement date. Rerun the pipeline on the existing uploads to rebuild postings and source links.

### SQ5 — Chat

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/chat/` | Send a message; returns a grounded AI answer + session ID |

### Pipeline & Statements

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/pipeline/{period_id}` | Prepare source proposals or replay an already approved graph |
| `GET` | `/api/statements/income/{period_id}` | Retrieve the issued income statement |

---

## Source evidence and period selection

| Route | Purpose |
|---|---|
| `GET/POST /api/companies/{company_id}/periods` | List or create a reporting period. Creation takes a label and ISO start and end dates. |
| `POST /api/upload/auto` | Upload with company ID, optional period ID and file. A multi-sheet workbook returns a file ID for each populated sheet. |
| `GET /api/statements/income/{period_id}/evidence/{key}` | Reconcile an issued line with its signed journal contributions. Supports limit and offset. |
| `GET /api/reports/{period_id}/entries/{entry_id}` | Read a posted journal, its field bindings and original row. |
| `GET /api/records/{period_id}/source/{raw_record_id}` | Read a stable source row, sheet, worksheet row and linked graph instances. |

Run `python -m unittest discover` for the integration and reconciliation suite. The January workbook tests compare daily posted movements to source values. The framework journey exercises approval, correction, validation, statement evidence and chat through the HTTP endpoints.

[Original two-sequence implementation report](docs/MVP_v2_Report.pdf) · [Architecture decision record](docs/ADR-001-architecture-hardening.md)
