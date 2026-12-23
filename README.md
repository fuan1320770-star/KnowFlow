# Enterprise Knowledge Base & Hybrid RAG Platform

An enterprise-oriented knowledge-base platform for multi-format document ingestion, permission-aware retrieval, cited answers, connector synchronization, retrieval observability, and reproducible evaluation.

## Highlights

- Ingests PDF, Word, PowerPoint, Markdown, and TXT documents.
- Parses documents into structured content, parent-child chunks, summaries, and image evidence.
- Combines BM25, vector, and image retrieval with Reciprocal Rank Fusion (RRF).
- Supports optional Cross-Encoder reranking and parent-child context expansion.
- Applies tenant, user, role, group, and role-inheritance permissions before retrieval.
- Supports local-directory and Feishu connectors with checksum/revision-based incremental sync, retries, asynchronous jobs, and webhook-triggered refresh.
- Returns citations, source metadata, retrieval traces, latency, permission-filtering information, and `NOT_FOUND` for unsupported questions.
- Provides RAG Debug, index status, health/readiness checks, audit logs, and JSON/Markdown evaluation reports.

## Architecture

```text
Documents / Connectors
        ↓
Parsing and normalization
        ↓
Structured chunks + document/image embeddings
        ↓
Permission filtering
        ↓
BM25 + vector + image recall
        ↓
RRF fusion → optional Cross-Encoder reranking
        ↓
Parent-child context expansion
        ↓
Cited answer or NOT_FOUND
        ↓
Audit logs and evaluation reports
```

The backend supports OpenAI-compatible embeddings, local sentence-transformer models, and a deterministic local-hash provider for offline evaluation. The default offline evaluator uses SQLite and local-hash embeddings.

## Repository structure

```text
backend/
├─ api/             Flask application and service initialization
├─ routes/          Knowledge-base, connector, queue, and evaluation APIs
├─ services/        Parsing, ingestion, embeddings, retrieval, ACL, and connectors
├─ eval/            Gold queries, retrieval evaluation, ablation, and failure analysis
├─ demo_data/       Synthetic documents for local demonstrations
└─ tests/            Backend unit, API, ACL, retrieval, and evaluation tests
frontend/           Knowledge-base console, RAG Debug, evaluation dashboard
docker/             Docker Compose, backend/frontend images, and Nginx config
docs/               Demo playbooks and implementation plans
```

## Quick start

### Local development

```powershell
Copy-Item backend/.env.example backend/.env

cd frontend
npm.cmd install
npm.cmd run build

cd ..
.\.venv\Scripts\python.exe backend/app.py
```

The backend is available at `http://127.0.0.1:5001`. To run the frontend development server:

```powershell
cd frontend
npm.cmd run dev
```

The frontend is available at `http://127.0.0.1:5173`.

### Docker Compose

```powershell
docker-compose -f docker/docker-compose.yml up -d --build
```

The Compose stack includes the backend, frontend, Chroma, PostgreSQL, Redis, and Nginx services.

## Five-minute demo

```powershell
.\.venv\Scripts\python.exe backend/demo_data/generate_demo_assets.py
```

1. Upload a Markdown, TXT, PDF, Word, or PowerPoint document in the knowledge-base console.
2. Wait for parsing and indexing to move the document from `pending` to `ready`.
3. Run a local-directory connector sync and modify a source file to demonstrate checksum-based refresh.
4. Query with different tenant/user/role/group headers to verify permission filtering.
5. Inspect citations, source metadata, retrieval traces, and `NOT_FOUND` behavior.
6. Open RAG Debug and RAG Eval to inspect retrieval stages and failed cases.

## Reproducible evaluation

The repository contains a deterministic Gold Query evaluation workflow:

- 15 evaluation documents;
- 197 generated chunks;
- 120 Gold Queries: 115 positive cases and 5 no-answer cases;
- text, code, table, image, parent-child, document-recall, generation-topic, and no-answer categories.

Run the evaluation with:

```powershell
.\.venv\Scripts\python.exe backend/eval/run_gold_retrieval_eval.py
```

The current checked-in result reports:

| Metric | Result |
| --- | ---: |
| Document Hit@5 | 0.6174 |
| Chunk Hit@5 | 0.5913 |
| MRR | 0.5230 |
| No-answer accuracy | 1.0000 |

An additional ablation workflow compares vector-only, BM25-only, RRF, Cross-Encoder reranking, parent-child context, and multimodal retrieval:

```powershell
.\.venv\Scripts\python.exe backend/eval/run_ablation_report.py --top-k 10 --output-dir backend/eval/reports
```

These numbers describe the checked-in reproducible evaluation corpus. They are not claims about the size or accuracy of a production enterprise corpus. Use the latest generated report when presenting results.

## API health checks

```text
GET /health
GET /ready
GET /api/knowledge-base/indices/status
```

## Related documentation

- [V2 demo playbook](docs/v2-demo-playbook.md)
- [Evaluation workflow](backend/eval/README.md)
- [Testing guide](TESTING.md)
