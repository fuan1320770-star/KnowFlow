# Enterprise Knowledge Base V2 Demo

## Startup

1. Create `backend/.env` from `backend/.env.example`; its default local-hash embedding provider is suitable for an offline demo.
2. Build the frontend once with `npm.cmd run build` from `frontend`.
3. Start the stack with `docker-compose -f docker/docker-compose.yml up --build`.
4. Confirm `GET /health`, `GET /ready`, and `GET /api/knowledge-base/indices/status` return healthy responses.

## Five-minute walkthrough

1. Generate the synthetic assets with `python backend/demo_data/generate_demo_assets.py`. Open the knowledge-base console and upload a Markdown, TXT, PDF, Word, or PowerPoint document. The document moves from `pending` to `ready` after parsing and indexing.
2. Open **Data source connectors**, submit a local-directory synchronization, and show the queued job becoming completed. Modify a source file and run it again to show checksum-driven refresh.
3. Query the same question with `X-Tenant-Id`, `X-User-Id`, `X-Role-Ids`, and `X-Group-Ids` values for two different demo identities. The restricted source only appears for the authorized identity.
4. Ask a question in the knowledge-base console. Show the generated answer, text/image citations, source metadata, and the `NOT_FOUND` response for an unsupported question.
5. Open **RAG Debug** to inspect query rewrites, recall-stage counts, scores, filter scope, citations, latency, and refusal status.
6. Open **RAG Eval** to compare the reproducible ablation report and inspect the failed cases before claiming any target metric.

## Suggested demo identities

| Identity | Headers | Expected access |
| --- | --- | --- |
| Product viewer | `X-Tenant-Id: demo`, `X-User-Id: product-01`, `X-Group-Ids: product` | Tenant and product-group documents |
| Engineering lead | `X-Tenant-Id: demo`, `X-User-Id: eng-01`, `X-Role-Ids: engineering-lead` | Tenant documents plus inherited engineering-role documents |

Set `RAG_ROLE_INHERITANCE_JSON={"engineering-lead":["engineering"]}` to demonstrate role inheritance.

## Reproducible evaluation

```powershell
.\.venv\Scripts\python.exe backend\eval\run_ablation_report.py --top-k 10 --output-dir backend\eval\reports
```

The command writes `ablation_report.json` and `ablation_report.md`. It always uses the local-hash/SQLite evaluator setup, and the report marks whether a Cross-Encoder was actually enabled.

## Captured UI checks

The local browser verification captures the knowledge-base console, retrieval-debug console, evaluation dashboard, and Connector manager under `.tmp/v2-screenshots/`. These are generated validation artifacts and are intentionally not committed as product assets.
