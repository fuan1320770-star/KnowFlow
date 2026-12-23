# Hybrid RAG Ablation Report

Queries: D:\PythonProject\vibe-blog-main\backend\eval\gold_queries_aligned.jsonl

| Variant | Document Hit@10 | Chunk Hit@10 | MRR | No-answer Accuracy |
| --- | ---: | ---: | ---: | ---: |
| vector_only | 0.4348 | 0.0261 | 0.0063 | 1.0 |
| bm25_only | 0.4348 | 0.6522 | 0.3970 | 1.0 |
| bm25_vector_rrf | 0.4348 | 0.6435 | 0.2383 | 1.0 |
| rrf_cross_encoder | 0.4348 | 0.6435 | 0.2383 | 1.0 |

## Failure Cases

### vector_only
- eval_001: text
- eval_002: text
- eval_003: text
- eval_004: text
- eval_005: text

### bm25_only
- eval_003: text
- eval_006: text
- eval_007: text
- eval_008: text
- eval_009: text

### bm25_vector_rrf
- eval_003: text
- eval_006: text
- eval_007: text
- eval_008: text
- eval_009: text

### rrf_cross_encoder
- eval_003: text
- eval_006: text
- eval_007: text
- eval_008: text
- eval_009: text
