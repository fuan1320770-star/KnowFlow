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
- Stores raw uploads and connector files in a knowledge-base object store first (local directory by default, Aliyun OSS when configured), then parses them back from object storage; object keys are scoped by tenant / owner / document and carry ACL metadata.
- Knowledge-base console shows a catalog tree with category counts, per-document detail (AI overview, conclusion sources with similarity, preview / text / chunks / online edit / version history / download / move category / delete), and multi-tenant ACL filtering on every browse and detail endpoint.
- PDF parsing falls back to local `pypdf` text extraction when `MINERU_TOKEN` is not configured or MinerU fails; failed documents can be re-parsed from object storage via `POST /api/knowledge-base/documents/<id>/reparse`.
- The knowledge-base Q&A panel now lives on the evaluation page (`/knowledge-base/evaluations`) together with the evaluation report.

## Architecture

```text
Documents / Connectors
        ↓
KB object store (tenant/owner/document key + ACL metadata)
        ↓
Parsing and normalization (Docling / MinerU / local pypdf fallback)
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

### Key environment variables

| Variable | Description |
| --- | --- |
| `KB_STORAGE_BACKEND` | Knowledge-base object store backend: `auto` (default: OSS when configured, otherwise local directory) / `local` / `oss` |
| `KB_OBJECT_STORAGE_DIR` | Local object store directory (default `backend/data/kb_objects`) |
| `KB_OBJECT_STORAGE_PREFIX` / `KB_OSS_PREFIX` | Object key prefix, default `kb` (OSS backend only) |
| `KB_DEFAULT_VISIBILITY` | Default visibility for logged-in uploads: `private` (default) / `tenant` / `restricted` |
| `MINERU_TOKEN` / `MINERU_API_BASE` / `PDF_MAX_PAGES` | Optional MinerU PDF parsing; without a token PDFs use local `pypdf` text extraction (scanned PDFs need the token for OCR) |
| `ENTERPRISE_WORKFLOW_ENGINE` | Enterprise workflow engine: `python` (default) / `temporal` (TS Temporal workflow) |

See [backend/.env.example](backend/.env.example) for the full list.

### Docker Compose

```powershell
docker-compose -f docker/docker-compose.yml up -d --build
```

The Compose stack includes the backend, frontend, Chroma, PostgreSQL, Redis, and Nginx services.

## Five-minute demo

```powershell
.\.venv\Scripts\python.exe backend/demo_data/generate_demo_assets.py
```

1. Upload a Markdown, TXT, PDF, Word, or PowerPoint document in the knowledge-base console. The raw file is first stored in the object store (`GET /api/knowledge-base/storage/status` shows the backend), then parsed back from it and moves from `pending` to `ready`.
2. Open the document in the catalog tree to see its AI overview, conclusion sources, preview, text/chunks, online editing (new version + re-index), version history, download, move category, and delete.
3. Run a local-directory connector sync and modify a source file to demonstrate checksum-based refresh (connector files also land in the object store).
4. Query with different tenant/user/role/group headers to verify permission filtering; the Q&A panel is on the evaluation page (`/knowledge-base/evaluations`).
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

- [Knowledge-base object storage, browsing and PDF parsing (zh)](docs/knowledge-base-object-storage.md)
- [Answerability gate, requery and faithfulness evaluation (zh)](docs/knowledge-base-answerability-gate.md)
- [Workflow workbench (zh)](docs/workflow-workbench.md)
- [V2 demo playbook](docs/v2-demo-playbook.md)
- [Evaluation workflow](backend/eval/README.md)
- [Testing guide](TESTING.md)
