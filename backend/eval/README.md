# RAG Offline Evaluation

This directory contains a repeatable local workflow for evaluating the document
retrieval stack against the 15-document corpus.

## Workflow

1. Generate the real bitmap assets:

   ```powershell
   .\backend\.venv\Scripts\python.exe backend/eval/generate_eval_images.py
   ```

2. Import the corpus with stable `doc_id` values:

   ```powershell
   .\backend\.venv\Scripts\python.exe backend/eval/import_eval_corpus.py d:\Chrome\rag_blog_eval_corpus_15_docs.zip --reset-chroma
   ```

3. Export the actual chunk layout produced by the parser:

   ```powershell
   .\backend\.venv\Scripts\python.exe backend/eval/export_chunk_manifest.py
   ```

4. Build the formal 120-item gold set from the current manifest:

   ```powershell
   .\backend\.venv\Scripts\python.exe backend/eval/build_gold_queries.py
   .\backend\.venv\Scripts\python.exe backend/eval/align_gold_queries.py backend/eval/gold_queries_raw.jsonl --output backend/eval/gold_queries_aligned.jsonl
   ```

5. Run the smoke retrieval benchmark:

   ```powershell
   .\backend\.venv\Scripts\python.exe backend/eval/run_retrieval_eval.py
   ```

6. Run the formal 120-item retrieval benchmark:

   ```powershell
   .\backend\.venv\Scripts\python.exe backend/eval/run_gold_retrieval_eval.py
   .\backend\.venv\Scripts\python.exe backend/eval/run_gold_retrieval_eval.py --use-cross-encoder --candidate-k 24 --output backend/eval/gold_retrieval_eval_rerank_results.json
   ```

7. Run multimodal smoke evaluation:

   ```powershell
   .\backend\.venv\Scripts\python.exe backend/eval/run_multimodal_eval.py
   ```

8. Run the no-answer refusal evaluation (drives `RetrievalPipelineService.retrieve()`
   with the 5 `negative_case` gold queries plus the 115 positive control queries):

   ```powershell
   .\backend\.venv\Scripts\python.exe backend/eval/run_refusal_eval.py
   ```

   - The original 15-document corpus zip is not in the repository, so by default the
     script rebuilds a temp SQLite fixture from `chunk_manifest.csv` (layout) plus the
     full chunk texts saved in `ragas_eval*.json` (`retrieved_contexts` /
     `reference_contexts`); chunks missing there fall back to the manifest preview
     (see `fixture` in the output JSON). Pass `--db-path <sqlite>` to use a DB where
     the corpus was imported with `import_eval_corpus.py` instead (the file is copied
     first, never written).
   - It forces the offline stack (`local_hash` embeddings, SQLite vector scan, no
     Elasticsearch / rerank / LLM generation, query cache off), records
     `no_answer` / `NOT_FOUND` per query at `RAG_NO_ANSWER_THRESHOLD` (`--threshold`
     overrides), and emits a threshold sweep recomputed from the recorded max RRF
     scores. Output: `backend/eval/refusal_eval_results.json`.
   - `no_answer_label_accuracy` from `run_gold_retrieval_eval.py` only checks that
     negative rows have empty labels; this script is the actual refusal-path check.
   - `--mode threshold_only` (or `--no-answerability`) disables the pre-output
     answerability gate to reproduce the pre-gate baseline (0/5 refused at
     `RAG_NO_ANSWER_THRESHOLD=0.008`); the default `full` mode runs the pipeline
     with the gate on (`RAG_ANSWERABILITY_DEFAULT_ENABLED=true`). The output JSON
     records per-query `answerability.reasons` (missing entities / qualifiers /
     term coverage), `requery_attempts` and latency stats.

9. Run the faithfulness / citation-accuracy evaluation:

   ```powershell
   .\backend\.venv\Scripts\python.exe backend/eval/run_faithfulness_eval.py
   ```

   - Default `--generation extractive` evaluates the pipeline's default answer
     (top-3 cited chunk text): every claim line is checked by normalized
     substring match against its cited chunk, plus citation-id legality and
     cited-content alignment. Output: `backend/eval/faithfulness_eval_results.json`.
   - `--generation llm` enables `generate_answer` (needs a configured LLM) and
     `--no-answerability` disables the gate to also answer the negative queries.
   - An LLM/NLI entailment judge (RAGAS `Faithfulness` semantics) is reported as
     `nli_judge.status = SKIP` with reasons when `ragas` / `transformers` / an
     LLM key is unavailable — SKIP is not a pass.

## Notes

- The original bundle contains image metadata placeholders. `generate_eval_images.py`
  creates deterministic PNG assets with the same names, so importing the corpus
  exercises both text metadata and true image-vector retrieval.
- The smoke benchmark is intentionally small and deterministic. It validates the
  end-to-end offline pipeline before a larger gold dataset is aligned to the
  generated chunk ids.
- `align_gold_queries.py` converts a raw JSONL gold set that references stable
  document ids into a concrete JSONL with actual imported `chunk_id` values:

  ```powershell
  .\backend\.venv\Scripts\python.exe backend/eval/align_gold_queries.py path\to\gold_queries_raw.jsonl
  ```
- By default the scripts use the repository services exactly as configured by the
  environment. For a fully offline deterministic run, set:

  ```powershell
  $env:DOCUMENT_EMBEDDING_PROVIDER = "local_hash"
  $env:DOCUMENT_VECTOR_STORE = "sqlite"
  ```
- When changing embedding models or dimensions, re-import with `--reset-chroma`
  so old collections do not retain an incompatible vector dimension.
