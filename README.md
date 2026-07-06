# maf-reconcile-agent

Reconcile a CSV of **capital-market security trades** against an in-memory
securities master, with an LLM fix-suggestion agent and a human-in-the-loop
approval gate. Built on the Microsoft Agent Framework (`agent_framework`)
workflow engine.

## Flow (`orchestrator-agent/main.py`)

```
load CSV -> validate each trade against the in-memory data store
         -> switch:
              all match      -> finalize (emit confirmed CSV)
              any mismatch    -> fix-suggestion agent (proposes CSV corrections)
                              -> HUMAN approve / deny / modify
                              -> apply decision, re-validate, emit reconciled CSV
```

1. **Load & validate** – parse `samples/trades.csv` and check every row against
   the `SECURITY_MASTER` (CUSIP, currency, price tolerance, T+N settlement) plus
   the approved counterparty and side lists.
2. **Route** – a switch-case edge sends fully-matched batches straight to
   finalize; any mismatch goes to the suggestion agent.
3. **Fix-suggestion agent** – an Azure AI Foundry chat agent returns structured
   (`pydantic`) field-level corrections grounded in the reference data.
4. **Human in the loop** – the workflow suspends via `ctx.request_info()`; the
   caller approves, denies, or modifies the suggestions and resumes with
   `workflow.run(responses=...)`.
5. **Apply & finalize** – approved corrections are applied, trades re-validated,
   and the reconciled CSV is emitted.

## Run

```bash
cd orchestrator-agent
pip install -r requirements.txt
az login                     # AzureCliCredential
# .env provides FOUNDRY_PROJECT_ENDPOINT and FOUNDRY_MODEL
python main.py
```

When mismatches are found you'll be prompted at the console to
`approve` / `deny` / `modify` the proposed CSV changes.