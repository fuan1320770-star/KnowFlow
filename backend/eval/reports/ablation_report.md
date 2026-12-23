# Hybrid RAG Ablation Report

Queries: D:\PythonProject\vibe-blog-main\backend\eval\gold_queries_aligned.jsonl

| Variant | Recall@10 | MRR | nDCG@10 | Context Precision | Context Recall | No-answer Accuracy |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| vector_only | 0.1913 | 0.0544 | 0.0499 | 0.0243 | 0.0812 | 1.0 |
| bm25_only | 0.3565 | 0.1931 | 0.1298 | 0.0809 | 0.1536 | 1.0 |
| bm25_vector_rrf | 0.3739 | 0.1681 | 0.1282 | 0.0504 | 0.1768 | 1.0 |
| rrf_cross_encoder | 0.3739 | 0.1681 | 0.1282 | 0.0504 | 0.1768 | 1.0 |
| rrf_cross_encoder_parent_child | 0.3739 | 0.1681 | 0.1282 | 0.0504 | 0.1768 | 1.0 |
| multimodal_enabled | 0.3739 | 0.1681 | 0.1282 | 0.0504 | 0.1768 | 1.0 |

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
- eval_006: text
- eval_007: text

### bm25_vector_rrf
- eval_003: text
- eval_004: text
- eval_005: text
- eval_006: text
- eval_007: text

### rrf_cross_encoder
- eval_003: text
- eval_004: text
- eval_005: text
- eval_006: text
- eval_007: text

### rrf_cross_encoder_parent_child
- eval_003: text
- eval_004: text
- eval_005: text
- eval_006: text
- eval_007: text

### multimodal_enabled
- eval_003: text
- eval_004: text
- eval_005: text
- eval_006: text
- eval_007: text
