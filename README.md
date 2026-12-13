# AI Profit Challenge

Platform that runs three isolated autonomous AI business agents competing to generate real, verified profit
(USD 100 budget each, 30 days, Saudi + global markets), supervised by a non-competing Competition Manager.

Project documentation for the owner is in Arabic under [`docs/`](docs/) — start with
[`docs/00-phase1-report.md`](docs/00-phase1-report.md). Code, identifiers and commits are in English.

## Status
| Phase | State |
|---|---|
| 1 Architecture & PRD | done |
| 2 Database (schema, RLS, RBAC/ABAC, finance & approval functions, tests) | done, tested locally on PostgreSQL 16 |
| 3 Agent runtime (router, tool gateway, runner, queue, sandbox spec) | done; tested with a scripted fake model, Docker isolation not yet run |
| 4–8 | not started |

## Layout
```
config/models.yaml      central model routing (only place model IDs appear)
src/apc/                runtime: config, db, llm (router/providers), tools (gateway/builtins), runtime (runner/queue), sandbox
deploy/                 agent sandbox image and egress proxy template
tests/                  runtime tests (template DB cloned per test, fake model provider)
db/migrations/          ordered SQL migrations (single public schema)
db/migrate.sh           idempotent migration runner (tracks schema_migrations)
db/tests/               pytest suite against a throw-away database
docs/                   PRD, architecture, decisions, risks, progress (Arabic)
```

## Run the tests
```bash
pip install -r requirements-dev.txt
APC_TEST_ADMIN_DSN=postgresql://postgres:postgres@127.0.0.1:5432/postgres pytest -q
```

## Apply migrations
```bash
DATABASE_URL=postgresql://... ./db/migrate.sh
```
Never apply to production before the suite passes against staging.
