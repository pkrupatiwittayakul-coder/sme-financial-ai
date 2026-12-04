# SME Financial Intelligence System

> Convert messy SME records (sales, purchases, inventory, bank) into
> validated, insight-rich financial statements through a **five-sequence AI pipeline**.

Live: <https://sme-financial-ai.onrender.com>
Repo: <https://github.com/pkrupatiwittayakul-coder/sme-financial-ai>

---

## The five-sequence pipeline

| # | Sequence | Status | Owner | What happens |
|---|---|---|---|---|
| 1 | **Interpret source data** | Implemented | Claude API + local rules | For each tabular export, propose what one row represents, what each source column means and which columns have an accounting role. The row entity and its attributes can use the company's own vocabulary. |
| 2 | **Approve and apply the ontology** | Implemented | Company owner + backend | Show source values beside each proposed field. Approved bindings drive record extraction and the graph's row counts. The owner can enable automatic reuse for the same company's matching export layout. |
| 3 | **Native Validation Agent** | ✅ Live | Claude API + Rules | Uses the **SQ2 ontology** (entity objectives, department owners, constraints, and relationships) as its domain model, then validates the period's actual data against **TFRS / IFRS for SMEs** (Thai Financial Reporting Standards for SMEs). Runs two layers: (1) deterministic rule checks anchored to TFRS sections (revenue recognition §23, inventory valuation §13, cut-off, completeness, classification) using the ontology's entity metadata as assumptions about what each data entity *means*; (2) an LLM reasoning layer that feeds the full ontology graph + deterministic findings to Claude, which reasons about structural and standard-level compliance issues the rule layer cannot catch. Each finding carries a severity, TFRS section reference, affected entity keys from the ontology, evidence rows, confidence score, and a recommended fix. Findings persist in `agent_validations` and can be acknowledged, dismissed, or marked fixed. |
| 4 | **Predictive Report** | Implemented | Posted journal data | The in-app report shows inventory and working-capital movements, daily reversals, source evidence and data-quality flags. A seven-day scenario is available when the recent posting history meets the coverage and validation checks. |
| 5 | **Deep LLM Interaction** | 🔶 Foundation built | Claude API | Evidence-backed Q&A chat over the company's own books. The agent loads the income statement, trial balance, SQ3 validation findings, and importance-scored records as grounded context before every query — so answers are anchored to real numbers, not hallucinated. Persists `ChatSession` + `ChatMessage` history per period. Full deep-agent capabilities (multi-turn reasoning, cross-period comparison, drill-down) are planned for the next build cycle. |

## How a file becomes a financial record

1. The engine saves the source rows. It checks for a trusted company template or proposes an interpretation from headers and sample values. With no model key, precise local rules handle familiar layouts and unfamiliar inputs remain available for review.
2. Each binding identifies an original column, its business meaning and an optional accounting role. A field can have meaning without affecting the ledger. For example, a cold-chain inspection score stays on an operational record.
3. An unfamiliar proposal waits for approval. A reviewer can change the row entity, assign or remove accounting roles and inspect the source values. A pending upload preserves the previously issued statement.
4. Approved bindings produce source-linked, versioned records. The deterministic posting rules handle supported sales, purchase and inventory events. Chart-of-accounts rows supply master data. A custom business concept is recorded without a journal.
5. The pipeline validates and scores the records, generates journals and statements, and runs the existing SQ3 checks. Correcting an accepted binding rebuilds the period from its original rows. Moving a field from an operational attribute to a sales role can change reported revenue.

A binding is specific to the file by default. An owner can opt into automatic reuse for the same company, source filename family, file format and ordered headers. Conflicting reviewed interpretations suspend automatic reuse for that layout.

For a worked example, upload [the synthetic till export](sample_data/till_export_2026-01.csv) to a fresh test company. Its five headers are internal codes. In this fixture, `FD0` is the transaction date, `M17` is the ticket's catalogue value, `M42` is the amount realized after discounts, `C88` is cost, and `Z09` is the shift code. Choose sales and assign `M42` to `sales_amount` and `C88` to `cost_amount`. The resulting revenue, cost and gross profit are 840, 500 and 340 in the company currency. The integration test also exercises a wrong initial binding and its correction.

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

```bash
pip install -r requirements.txt
export ANTHROPIC_API_KEY=sk-ant-...        # SQ1, SQ3, SQ5 use Claude API
export DATABASE_URL=sqlite:////tmp/sme.db
uvicorn backend.main:app --reload
# Open http://localhost:8000
```

`.env.example` has all supported variables. The app runs without an API key — SQ1/SQ3/SQ5 degrade gracefully (SQ3 still returns full deterministic rule results).

---

## Try the flow

1. Sign in and create a company + period.
2. Drop the Excel files from `sample_data/` onto the dashboard.
3. Open the ontology review and select a file under **File meanings**. Compare the proposed business fields with the source samples.
4. Choose the accounting treatment, edit the bindings and approve the file. Choose **Operational record only** for a custom concept that should have no effect on the books.
5. Inspect the resulting entity and its instance count. Use the authenticated records endpoint to inspect its original file, row reference and interpreted attributes.
6. Open the **Validation** tab and trigger **Sequence 3** — the TFRS agent runs deterministic checks + LLM reasoning and surfaces findings grouped by severity (critical / warning / info). Acknowledge, dismiss, or mark each finding as fixed.
7. Open **Financial Reports → Predictive Report**. Check the dates covered, inspect the journal evidence, and read the reason if the seven-day scenario is unavailable. This view uses the company currency and works without an AI key.
8. Open the **Chat** tab to ask the AI questions about your books — every answer is grounded in your actual P&L, trial balance, and SQ3 findings.

---

## Key API endpoints

### SQ1 + SQ2 — Entity Design & Graph

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/design/{period_id}/run` | Run the LLM entity designer (SQ1) |
| `GET` | `/api/design/{period_id}` | Get the assembled graph + memory stats |
| `PATCH` | `/api/design/entity/{design_id}` | Edit any field on an entity |
| `POST` | `/api/design/{period_id}/relation` | Add a user-drawn relationship (SQ2) |
| `POST` | `/api/design/{period_id}/approve` | Approve the descriptive diagram |
| `GET` | `/api/interpretations/{period_id}` | Read per-file proposals, revisions, available roles and source examples |
| `PUT` | `/api/interpretations/files/{file_id}` | Approve a versioned file meaning, optionally enable template reuse and rebuild the period |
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
| `POST` | `/api/pipeline/{period_id}` | Run the full extract → journal → statements pipeline |
| `GET` | `/api/statements/{period_id}` | Retrieve generated financial statements |

---

## Roadmap

- **SQ5 deep mode**: multi-turn agent reasoning, cross-period comparison, and drill-down into individual journal entries and SQ3 findings.

Full implementation report: [SME_Financial_AI_MVP_v2_Report.pdf](SME_Financial_AI_MVP_v2_Report.pdf)
Architecture decision record: [ADR-001-architecture-hardening.md](ADR-001-architecture-hardening.md)
