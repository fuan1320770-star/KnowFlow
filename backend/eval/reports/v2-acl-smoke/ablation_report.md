# Hybrid RAG Ablation Report

Queries: D:\PythonProject\vibe-blog-main\backend\eval\gold_queries_aligned.jsonl

| Variant | Recall@10 | MRR | nDCG@10 | Context Precision | Context Recall | No-answer Accuracy |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| vector_only | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.0000 | None |
| bm25_only | 0.4000 | 0.4000 | 0.1877 | 0.0400 | 0.1333 | None |
| bm25_vector_rrf | 0.4000 | 0.4000 | 0.1877 | 0.0400 | 0.1333 | None |
| rrf_cross_encoder | 0.4000 | 0.4000 | 0.1877 | 0.0400 | 0.1333 | None |
| rrf_cross_encoder_parent_child | 0.4000 | 0.4000 | 0.1877 | 0.0400 | 0.1333 | None |
| multimodal_enabled | 0.4000 | 0.4000 | 0.1877 | 0.0400 | 0.1333 | None |

## Failure Cases

### vector_only
- eval_001: text
- eval_002: text
- eval_003: text
- eval_004: text
- eval_005: text

### bm25_only
- eval_003: text
- eval_004: text
- eval_005: text

### bm25_vector_rrf
- eval_003: text
- eval_004: text
- eval_005: text

### rrf_cross_encoder
- eval_003: text
- eval_004: text
- eval_005: text

### rrf_cross_encoder_parent_child
- eval_003: text
- eval_004: text
- eval_005: text

### multimodal_enabled
- eval_003: text
- eval_004: text
- eval_005: text
