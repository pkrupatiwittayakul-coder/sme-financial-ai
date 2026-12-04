# ADR-001 — Architecture hardening

Tin K. accepted this decision on 11 May 2026 when the prototype was being prepared to produce traceable SME statements.

| Concern | Original decision |
|---|---|
| Company ownership | Check that the authenticated user owns the company behind each period and file. |
| Statement evidence | Link each reported amount to a journal, a business record and an imported row. |
| Ledger integrity | Verify that debits and credits balance before issuing statements. |
| Business relationships | Store relationships with supporting records so validation can inspect the transactions behind them. |
| Accounting coverage | Extend account mappings and exception checks as support for tax and other business processes is developed. |

On 13 May 2026, the ontology design moved upstream. The owner reviews the meaning of unfamiliar fields and their relationships before extraction and posting. The original report explains that change. The project guide describes the current workflow and posting coverage.

[Original design report](MVP_v2_Report.pdf) · [Current project guide](../README.md) · [Full historical decision](https://github.com/pkrupatiwittayakul-coder/sme-financial-ai/blob/cdbd016c0e2783fd83506c74893ae5e0d96eebca/docs/ADR-001-architecture-hardening.md)
