# Homework 5 — Stage 2 (no LLM)

This package implements deterministic inventory calculations and typed LangChain `StructuredTool`s over the Stage 1 `inventory_api` RPCs. It does not create an LLM, use arbitrary SQL in the application, or read inventory tables directly.

## Python and secrets

Use Python 3.12. The workspace's `.python-version` records the already available Python 3.12.0 interpreter. Install with `python -m pip install -e ".[test]"`. Set `SUPABASE_URL` and `SUPABASE_KEY` in the trusted runtime environment or Colab Secrets before calling `InventoryService.from_env()`. The key is never a method/tool argument and the package never prints it. The configured key must authorize the Stage 1 service-role RPCs; keep it in a trusted backend/notebook and never provide it to a model.

```python
from inventory_agent import InventoryService
from inventory_agent.tools import build_model_tools

service = InventoryService.from_env()
model_tools = build_model_tools(service)  # exactly 13 allowlisted tools
```

`reset_scenario` and `receive_due` are in `inventory_agent.notebook_utils` for operator use. They are excluded from `build_model_tools`. Since Stage 1 keeps `inventory_admin` outside the Data API, these two fixed function calls require a trusted `SUPABASE_DB_URI` in the notebook environment or Colab Secrets. Keep that database credential out of model context and source files; it is separate from `SUPABASE_KEY` and is never accepted by a model tool.

## Tests

Run unit tests with `python -m pytest`. PostgreSQL integration tests were skipped and were not executed; no isolated test database was configured (`TEST_DATABASE_URL` was unset). The temporary `homework5-tests` Supabase project was deleted without running them. Do not point integration tests at Homework 4 or `club-chatbot`.

The simplest isolated setup on a machine with Docker is a disposable PostgreSQL 17 container bound only to loopback. This creates no hosted or paid resource. In PowerShell:

```powershell
docker run --detach --rm --name hw5-stage2-test-db `
  --env POSTGRES_HOST_AUTH_METHOD=trust `
  --publish 127.0.0.1:55432:5432 postgres:17

# Wait until this reports accepting connections:
docker exec hw5-stage2-test-db pg_isready -U postgres -d postgres

docker exec hw5-stage2-test-db psql -U postgres -d postgres -c `
  "CREATE ROLE anon NOLOGIN; CREATE ROLE authenticated NOLOGIN; CREATE ROLE service_role NOLOGIN;"

$env:TEST_DATABASE_URL = 'postgresql://postgres@127.0.0.1:55432/postgres'
& '.venv/Scripts/python.exe' -m pytest tests/test_postgres_integration.py -q
Remove-Item Env:TEST_DATABASE_URL
docker stop hw5-stage2-test-db
```

If Docker is not installed, use an already available, disposable local PostgreSQL 13+ database instead and create the same three `NOLOGIN` API roles as its database administrator. The integration fixture applies the migration chain and performs test writes only inside that isolated target. The concurrency test commits one test draft to make the second transaction observe its reservation; it calls the Stage 1 reset RPC afterward to clean the isolated demo. Never use the selected Homework 5 database or a database containing Homework 4 data.

## Calculation conventions and boundaries

- Demand is the mean of the 90 calendar dates ending on the simulated date. Missing dates are zero. Annual demand is daily mean × 365.
- An exclusion is a sales date ID for this SKU and must identify an annotated row in the window. Excluding a daily aggregate removes ordinary sales on that date too; the denominator remains 90.
- EOQ uses Decimal arithmetic. Exercise assumptions where Stage 1 has no supplier cost input: 25% annual holding rate and S=$10 when supplier fees/shipping are both zero. Candidate costs include unit-price breaks, MOQs/packs, minimums, and free-shipping thresholds.
- Planning is a transparent urgency-first heuristic and not a global optimum. SQL RPCs remain authoritative for supplier prices, budget, MOQ/pack, idempotency, and cumulative SKU caps.
- `predict_stockout` obtains per-SKU sent-order quantities and due dates through the narrow `inventory_api.read_scheduled_receipts(p_sku)` RPC, applied in migration `20261130002429_stage2_scheduled_receipts`. This internal service call does not add a model-facing Python tool; the model tool list remains 13. Similarly, Stage 1 does not expose cumulative prior line quantities to Python; database draft creation still enforces the trusted cross-order cap.
- `inventory_api` must be exposed in Supabase's Data API settings for RPC calls to work, while `inventory` and `inventory_checkpoints` remain unexposed. This project setting cannot be configured by this Python package.
