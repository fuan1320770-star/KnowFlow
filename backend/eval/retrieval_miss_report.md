# RAG 检索未命中分析报告

## 评测摘要

- Queries：120
- Positive queries：115
- Documents：15
- Chunks：197
- Document Hit@5：0.6174
- Chunk Hit@5：0.5913
- MRR：0.523

## 未命中样本

### 1. eval_003 / text

Query：请根据文档回答这一段主要说明什么：概述

Expected：## 概述 Chroma 可用于保存 chunk embedding，并通过 collection 管理不同语料或不同内容类型。metadata 可用于保存 document_id、chunk_id、content_type、source_path 等字段。

Document hit：`False`

Gold chunks：

- `chunk_doc_chroma_vector_store_5` | doc=`doc_chroma_vector_store` | type=`section` | title=概述
  - 内容预览：## 概述 Chroma 可用于保存 chunk embedding，并通过 collection 管理不同语料或不同内容类型。metadata 可用于保存 document_id、chunk_id、content_type、source_path 等字段。
- `chunk_doc_chroma_vector_store_7` | doc=`doc_chroma_vector_store` | type=`section` | title=metadata filter
  - 内容预览：## metadata filter 查询时可以根据 document_id、content_type 或 tags 过滤候选。数组 metadata 可使用 contains 类操作符进行过滤。
- `chunk_doc_chroma_vector_store_19` | doc=`doc_chroma_vector_store` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。

Returned top chunks：

- `chunk_doc_table_chunking_qa_5` | doc=`doc_table_chunking_qa` | type=`section` | title=概述
  - 内容预览：## 概述 表格问答的核心是行列语义绑定。若切分时丢失表头，模型可能把 Latency_ms 误读成 MRR@10，或把字段名误读为字段含义。
- `chunk_doc_rag_retrieval_pipeline_7` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=为什么需要混合检索
  - 内容预览：## 为什么需要混合检索 BM25 适合精确匹配技术术语、函数名、错误码和配置项；向量检索适合语义相似召回。技术博客平台同时包含自然语言、代码、表格和图片说明，因此单一路径通常不够稳定。
- `chunk_doc_pdf_markdown_parser_5` | doc=`doc_pdf_markdown_parser` | type=`section` | title=概述
  - 内容预览：## 概述 PDF 解析的目标是把非结构化页面转换为可检索的 Markdown 和资产清单。解析结果应包含正文、标题、代码块、表格、图片路径、caption、alt_text 和 OCR 文本。
- `chunk_doc_bm25_sparse_retrieval_5` | doc=`doc_bm25_sparse_retrieval` | type=`section` | title=概述
  - 内容预览：## 概述 BM25 是经典稀疏检索方法，适合根据词项匹配进行排序。它在技术文档中尤其适合召回函数名、参数名、错误码、类名、配置项和数据库字段。
- `chunk_doc_markdown_chunking_strategy_5` | doc=`doc_markdown_chunking_strategy` | type=`section` | title=概述
  - 内容预览：## 概述 Markdown 文档天然包含标题层级、列表、代码块、表格和图片引用，适合构建 parent-child chunk 关系。

### 2. eval_006 / text

Query：请根据文档回答这一段主要说明什么：表格资产

Expected：## 表格资产

Document hit：`False`

Gold chunks：

- `chunk_doc_chroma_vector_store_11` | doc=`doc_chroma_vector_store` | type=`section` | title=表格资产
  - 内容预览：## 表格资产
- `chunk_doc_chroma_vector_store_19` | doc=`doc_chroma_vector_store` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。
- `chunk_doc_chroma_vector_store_7` | doc=`doc_chroma_vector_store` | type=`section` | title=metadata filter
  - 内容预览：## metadata filter 查询时可以根据 document_id、content_type 或 tags 过滤候选。数组 metadata 可使用 contains 类操作符进行过滤。

Returned top chunks：

- `chunk_doc_rag_retrieval_pipeline_13` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=表格资产
  - 内容预览：## 表格资产
- `chunk_doc_rag_retrieval_pipeline_7` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=为什么需要混合检索
  - 内容预览：## 为什么需要混合检索 BM25 适合精确匹配技术术语、函数名、错误码和配置项；向量检索适合语义相似召回。技术博客平台同时包含自然语言、代码、表格和图片说明，因此单一路径通常不够稳定。
- `chunk_doc_multimodal_retrieval_11` | doc=`doc_multimodal_retrieval` | type=`section` | title=表格资产
  - 内容预览：## 表格资产
- `chunk_doc_cross_encoder_rerank_7` | doc=`doc_cross_encoder_rerank` | type=`section` | title=为什么不做全库召回
  - 内容预览：## 为什么不做全库召回 Cross-Encoder 每次都要处理 query-candidate pair，计算成本高，因此适合对少量召回候选做精排，而不是对全库逐条打分。
- `chunk_doc_table_chunking_qa_11` | doc=`doc_table_chunking_qa` | type=`section` | title=表格资产
  - 内容预览：## 表格资产

### 3. eval_007 / text

Query：请根据文档回答这一段主要说明什么：代码资产

Expected：## 代码资产

Document hit：`False`

Gold chunks：

- `chunk_doc_chroma_vector_store_14` | doc=`doc_chroma_vector_store` | type=`section` | title=代码资产
  - 内容预览：## 代码资产
- `chunk_doc_chroma_vector_store_19` | doc=`doc_chroma_vector_store` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。
- `chunk_doc_chroma_vector_store_7` | doc=`doc_chroma_vector_store` | type=`section` | title=metadata filter
  - 内容预览：## metadata filter 查询时可以根据 document_id、content_type 或 tags 过滤候选。数组 metadata 可使用 contains 类操作符进行过滤。

Returned top chunks：

- `chunk_doc_rag_retrieval_pipeline_16` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=代码资产
  - 内容预览：## 代码资产
- `chunk_doc_rag_retrieval_pipeline_7` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=为什么需要混合检索
  - 内容预览：## 为什么需要混合检索 BM25 适合精确匹配技术术语、函数名、错误码和配置项；向量检索适合语义相似召回。技术博客平台同时包含自然语言、代码、表格和图片说明，因此单一路径通常不够稳定。
- `chunk_doc_markdown_chunking_strategy_14` | doc=`doc_markdown_chunking_strategy` | type=`section` | title=代码资产
  - 内容预览：## 代码资产
- `chunk_doc_cross_encoder_rerank_7` | doc=`doc_cross_encoder_rerank` | type=`section` | title=为什么不做全库召回
  - 内容预览：## 为什么不做全库召回 Cross-Encoder 每次都要处理 query-candidate pair，计算成本高，因此适合对少量召回候选做精排，而不是对全库逐条打分。
- `chunk_doc_embedding_retrieval_14` | doc=`doc_embedding_retrieval` | type=`section` | title=代码资产
  - 内容预览：## 代码资产

### 4. eval_008 / text

Query：请根据文档回答这一段主要说明什么：图片资产

Expected：## 图片资产 ![Chroma error screenshot](images/chroma_collection_error.png) **caption:** 截图显示 Invalid collection name: rag/blog:demo，并列出 tech_blog_code_chunks。 **ocr_text:** Invalid

Document hit：`False`

Gold chunks：

- `chunk_doc_chroma_vector_store_17` | doc=`doc_chroma_vector_store` | type=`section` | title=图片资产
  - 内容预览：## 图片资产 ![Chroma error screenshot](images/chroma_collection_error.png) **caption:** 截图显示 Invalid collection name: rag/blog:demo，并列出 tech_blog_code_chunks。 **ocr_text:** Invalid collection name rag/blog:demo tech_blog_code_chunks
- `chunk_doc_chroma_vector_store_20` | doc=`doc_chroma_vector_store` | type=`image` | title=图片资产 - Image 1
  - 内容预览：Alt text: Chroma error screenshot Caption: 截图显示 Invalid collection name: rag/blog:demo，并列出 tech_blog_code_chunks。 OCR: Invalid collection name rag/blog:demo tech_blog_code_chunks
- `chunk_doc_chroma_vector_store_19` | doc=`doc_chroma_vector_store` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。

Returned top chunks：

- `chunk_doc_pdf_markdown_parser_9` | doc=`doc_pdf_markdown_parser` | type=`section` | title=图片资产
  - 内容预览：## 图片资产 图片 chunk 应至少包含 image_id、image_path、caption、alt_text、ocr_text 和 nearby_text。
- `chunk_doc_rag_retrieval_pipeline_7` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=为什么需要混合检索
  - 内容预览：## 为什么需要混合检索 BM25 适合精确匹配技术术语、函数名、错误码和配置项；向量检索适合语义相似召回。技术博客平台同时包含自然语言、代码、表格和图片说明，因此单一路径通常不够稳定。
- `chunk_doc_multimodal_retrieval_11` | doc=`doc_multimodal_retrieval` | type=`section` | title=表格资产
  - 内容预览：## 表格资产
- `chunk_doc_cross_encoder_rerank_7` | doc=`doc_cross_encoder_rerank` | type=`section` | title=为什么不做全库召回
  - 内容预览：## 为什么不做全库召回 Cross-Encoder 每次都要处理 query-candidate pair，计算成本高，因此适合对少量召回候选做精排，而不是对全库逐条打分。
- `chunk_doc_rag_retrieval_pipeline_20` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=图片资产
  - 内容预览：## 图片资产 ![RAG pipeline diagram](images/rag_pipeline.png) **caption:** 流程图展示 Document Recall → BM25 / Vector Recall → RRF → Rerank → Parent-child Expansion → Answer with Citations。 **ocr_text:** Document Recall BM25 Vector RRF Rerank Parent-child Citations

### 5. eval_009 / text

Query：请根据文档回答这一段主要说明什么：建议标注

Expected：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。

Document hit：`False`

Gold chunks：

- `chunk_doc_chroma_vector_store_19` | doc=`doc_chroma_vector_store` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。
- `chunk_doc_chroma_vector_store_5` | doc=`doc_chroma_vector_store` | type=`section` | title=概述
  - 内容预览：## 概述 Chroma 可用于保存 chunk embedding，并通过 collection 管理不同语料或不同内容类型。metadata 可用于保存 document_id、chunk_id、content_type、source_path 等字段。
- `chunk_doc_chroma_vector_store_7` | doc=`doc_chroma_vector_store` | type=`section` | title=metadata filter
  - 内容预览：## metadata filter 查询时可以根据 document_id、content_type 或 tags 过滤候选。数组 metadata 可使用 contains 类操作符进行过滤。

Returned top chunks：

- `chunk_doc_rag_retrieval_pipeline_22` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。
- `chunk_doc_rag_retrieval_pipeline_7` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=为什么需要混合检索
  - 内容预览：## 为什么需要混合检索 BM25 适合精确匹配技术术语、函数名、错误码和配置项；向量检索适合语义相似召回。技术博客平台同时包含自然语言、代码、表格和图片说明，因此单一路径通常不够稳定。
- `chunk_doc_cross_encoder_rerank_20` | doc=`doc_cross_encoder_rerank` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。
- `chunk_doc_markdown_chunking_strategy_19` | doc=`doc_markdown_chunking_strategy` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。
- `chunk_doc_table_chunking_qa_20` | doc=`doc_table_chunking_qa` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。

### 6. eval_012 / text

Query：请根据文档回答这一段主要说明什么：概述

Expected：## 概述 离线评测集应同时标注文档级相关性、chunk 级相关性、答案、内容类型、是否需要 parent context、是否多模态和是否负样本。

Document hit：`False`

Gold chunks：

- `chunk_doc_rag_evaluation_metrics_5` | doc=`doc_rag_evaluation_metrics` | type=`section` | title=概述
  - 内容预览：## 概述 离线评测集应同时标注文档级相关性、chunk 级相关性、答案、内容类型、是否需要 parent context、是否多模态和是否负样本。
- `chunk_doc_rag_evaluation_metrics_7` | doc=`doc_rag_evaluation_metrics` | type=`section` | title=检索指标
  - 内容预览：## 检索指标 Hit@K 判断 Top-K 是否命中相关项；MRR 衡量第一个相关结果的排名；nDCG 支持多级相关性，适合 parent-child 场景。
- `chunk_doc_rag_evaluation_metrics_9` | doc=`doc_rag_evaluation_metrics` | type=`section` | title=no-answer
  - 内容预览：## no-answer 当文档中不存在可验证答案时，expected_answer 应标为 NOT_FOUND，用于评估拒答准确率而不是鼓励幻觉生成。

Returned top chunks：

- `chunk_doc_table_chunking_qa_5` | doc=`doc_table_chunking_qa` | type=`section` | title=概述
  - 内容预览：## 概述 表格问答的核心是行列语义绑定。若切分时丢失表头，模型可能把 Latency_ms 误读成 MRR@10，或把字段名误读为字段含义。
- `chunk_doc_rag_retrieval_pipeline_7` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=为什么需要混合检索
  - 内容预览：## 为什么需要混合检索 BM25 适合精确匹配技术术语、函数名、错误码和配置项；向量检索适合语义相似召回。技术博客平台同时包含自然语言、代码、表格和图片说明，因此单一路径通常不够稳定。
- `chunk_doc_pdf_markdown_parser_5` | doc=`doc_pdf_markdown_parser` | type=`section` | title=概述
  - 内容预览：## 概述 PDF 解析的目标是把非结构化页面转换为可检索的 Markdown 和资产清单。解析结果应包含正文、标题、代码块、表格、图片路径、caption、alt_text 和 OCR 文本。
- `chunk_doc_bm25_sparse_retrieval_5` | doc=`doc_bm25_sparse_retrieval` | type=`section` | title=概述
  - 内容预览：## 概述 BM25 是经典稀疏检索方法，适合根据词项匹配进行排序。它在技术文档中尤其适合召回函数名、参数名、错误码、类名、配置项和数据库字段。
- `chunk_doc_markdown_chunking_strategy_5` | doc=`doc_markdown_chunking_strategy` | type=`section` | title=概述
  - 内容预览：## 概述 Markdown 文档天然包含标题层级、列表、代码块、表格和图片引用，适合构建 parent-child chunk 关系。

### 7. eval_016 / text

Query：请根据文档回答这一段主要说明什么：表格资产

Expected：## 表格资产

Document hit：`True`

Gold chunks：

- `chunk_doc_rag_evaluation_metrics_5` | doc=`doc_rag_evaluation_metrics` | type=`section` | title=概述
  - 内容预览：## 概述 离线评测集应同时标注文档级相关性、chunk 级相关性、答案、内容类型、是否需要 parent context、是否多模态和是否负样本。
- `chunk_doc_rag_evaluation_metrics_13` | doc=`doc_rag_evaluation_metrics` | type=`section` | title=表格资产
  - 内容预览：## 表格资产
- `chunk_doc_rag_evaluation_metrics_9` | doc=`doc_rag_evaluation_metrics` | type=`section` | title=no-answer
  - 内容预览：## no-answer 当文档中不存在可验证答案时，expected_answer 应标为 NOT_FOUND，用于评估拒答准确率而不是鼓励幻觉生成。

Returned top chunks：

- `chunk_doc_rag_retrieval_pipeline_13` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=表格资产
  - 内容预览：## 表格资产
- `chunk_doc_rag_retrieval_pipeline_7` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=为什么需要混合检索
  - 内容预览：## 为什么需要混合检索 BM25 适合精确匹配技术术语、函数名、错误码和配置项；向量检索适合语义相似召回。技术博客平台同时包含自然语言、代码、表格和图片说明，因此单一路径通常不够稳定。
- `chunk_doc_multimodal_retrieval_11` | doc=`doc_multimodal_retrieval` | type=`section` | title=表格资产
  - 内容预览：## 表格资产
- `chunk_doc_cross_encoder_rerank_7` | doc=`doc_cross_encoder_rerank` | type=`section` | title=为什么不做全库召回
  - 内容预览：## 为什么不做全库召回 Cross-Encoder 每次都要处理 query-candidate pair，计算成本高，因此适合对少量召回候选做精排，而不是对全库逐条打分。
- `chunk_doc_table_chunking_qa_11` | doc=`doc_table_chunking_qa` | type=`section` | title=表格资产
  - 内容预览：## 表格资产

### 8. eval_017 / text

Query：请根据文档回答这一段主要说明什么：代码资产

Expected：## 代码资产

Document hit：`False`

Gold chunks：

- `chunk_doc_rag_evaluation_metrics_5` | doc=`doc_rag_evaluation_metrics` | type=`section` | title=概述
  - 内容预览：## 概述 离线评测集应同时标注文档级相关性、chunk 级相关性、答案、内容类型、是否需要 parent context、是否多模态和是否负样本。
- `chunk_doc_rag_evaluation_metrics_16` | doc=`doc_rag_evaluation_metrics` | type=`section` | title=代码资产
  - 内容预览：## 代码资产
- `chunk_doc_rag_evaluation_metrics_9` | doc=`doc_rag_evaluation_metrics` | type=`section` | title=no-answer
  - 内容预览：## no-answer 当文档中不存在可验证答案时，expected_answer 应标为 NOT_FOUND，用于评估拒答准确率而不是鼓励幻觉生成。

Returned top chunks：

- `chunk_doc_rag_retrieval_pipeline_16` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=代码资产
  - 内容预览：## 代码资产
- `chunk_doc_rag_retrieval_pipeline_7` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=为什么需要混合检索
  - 内容预览：## 为什么需要混合检索 BM25 适合精确匹配技术术语、函数名、错误码和配置项；向量检索适合语义相似召回。技术博客平台同时包含自然语言、代码、表格和图片说明，因此单一路径通常不够稳定。
- `chunk_doc_markdown_chunking_strategy_14` | doc=`doc_markdown_chunking_strategy` | type=`section` | title=代码资产
  - 内容预览：## 代码资产
- `chunk_doc_cross_encoder_rerank_7` | doc=`doc_cross_encoder_rerank` | type=`section` | title=为什么不做全库召回
  - 内容预览：## 为什么不做全库召回 Cross-Encoder 每次都要处理 query-candidate pair，计算成本高，因此适合对少量召回候选做精排，而不是对全库逐条打分。
- `chunk_doc_embedding_retrieval_14` | doc=`doc_embedding_retrieval` | type=`section` | title=代码资产
  - 内容预览：## 代码资产

### 9. eval_018 / text

Query：请根据文档回答这一段主要说明什么：图片资产

Expected：## 图片资产 ![RAG evaluation dashboard](images/eval_dashboard.png) **caption:** 仪表盘截图显示 Hit@10、MRR、nDCG@10、No-answer Accuracy 和 Citation Accuracy。 **ocr_text:** Hit@10 MRR nDCG@10 N

Document hit：`False`

Gold chunks：

- `chunk_doc_rag_evaluation_metrics_21` | doc=`doc_rag_evaluation_metrics` | type=`section` | title=图片资产
  - 内容预览：## 图片资产 ![RAG evaluation dashboard](images/eval_dashboard.png) **caption:** 仪表盘截图显示 Hit@10、MRR、nDCG@10、No-answer Accuracy 和 Citation Accuracy。 **ocr_text:** Hit@10 MRR nDCG@10 No-answer Citation Accuracy
- `chunk_doc_rag_evaluation_metrics_24` | doc=`doc_rag_evaluation_metrics` | type=`image` | title=图片资产 - Image 1
  - 内容预览：Alt text: RAG evaluation dashboard Caption: 仪表盘截图显示 Hit@10、MRR、nDCG@10、No-answer Accuracy 和 Citation Accuracy。 OCR: Hit@10 MRR nDCG@10 No-answer Citation Accuracy
- `chunk_doc_rag_evaluation_metrics_23` | doc=`doc_rag_evaluation_metrics` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。

Returned top chunks：

- `chunk_doc_pdf_markdown_parser_9` | doc=`doc_pdf_markdown_parser` | type=`section` | title=图片资产
  - 内容预览：## 图片资产 图片 chunk 应至少包含 image_id、image_path、caption、alt_text、ocr_text 和 nearby_text。
- `chunk_doc_rag_retrieval_pipeline_7` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=为什么需要混合检索
  - 内容预览：## 为什么需要混合检索 BM25 适合精确匹配技术术语、函数名、错误码和配置项；向量检索适合语义相似召回。技术博客平台同时包含自然语言、代码、表格和图片说明，因此单一路径通常不够稳定。
- `chunk_doc_multimodal_retrieval_11` | doc=`doc_multimodal_retrieval` | type=`section` | title=表格资产
  - 内容预览：## 表格资产
- `chunk_doc_cross_encoder_rerank_7` | doc=`doc_cross_encoder_rerank` | type=`section` | title=为什么不做全库召回
  - 内容预览：## 为什么不做全库召回 Cross-Encoder 每次都要处理 query-candidate pair，计算成本高，因此适合对少量召回候选做精排，而不是对全库逐条打分。
- `chunk_doc_rag_retrieval_pipeline_20` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=图片资产
  - 内容预览：## 图片资产 ![RAG pipeline diagram](images/rag_pipeline.png) **caption:** 流程图展示 Document Recall → BM25 / Vector Recall → RRF → Rerank → Parent-child Expansion → Answer with Citations。 **ocr_text:** Document Recall BM25 Vector RRF Rerank Parent-child Citations

### 10. eval_019 / text

Query：请根据文档回答这一段主要说明什么：建议标注

Expected：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。

Document hit：`False`

Gold chunks：

- `chunk_doc_rag_evaluation_metrics_23` | doc=`doc_rag_evaluation_metrics` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。
- `chunk_doc_rag_evaluation_metrics_5` | doc=`doc_rag_evaluation_metrics` | type=`section` | title=概述
  - 内容预览：## 概述 离线评测集应同时标注文档级相关性、chunk 级相关性、答案、内容类型、是否需要 parent context、是否多模态和是否负样本。
- `chunk_doc_rag_evaluation_metrics_9` | doc=`doc_rag_evaluation_metrics` | type=`section` | title=no-answer
  - 内容预览：## no-answer 当文档中不存在可验证答案时，expected_answer 应标为 NOT_FOUND，用于评估拒答准确率而不是鼓励幻觉生成。

Returned top chunks：

- `chunk_doc_rag_retrieval_pipeline_22` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。
- `chunk_doc_rag_retrieval_pipeline_7` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=为什么需要混合检索
  - 内容预览：## 为什么需要混合检索 BM25 适合精确匹配技术术语、函数名、错误码和配置项；向量检索适合语义相似召回。技术博客平台同时包含自然语言、代码、表格和图片说明，因此单一路径通常不够稳定。
- `chunk_doc_cross_encoder_rerank_20` | doc=`doc_cross_encoder_rerank` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。
- `chunk_doc_markdown_chunking_strategy_19` | doc=`doc_markdown_chunking_strategy` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。
- `chunk_doc_table_chunking_qa_20` | doc=`doc_table_chunking_qa` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。

### 11. eval_022 / text

Query：请根据文档回答这一段主要说明什么：概述

Expected：## 概述 HNSW 使用分层图结构进行近似最近邻搜索。搜索通常从高层入口点开始，逐层向下逼近目标邻居。

Document hit：`False`

Gold chunks：

- `chunk_doc_hnsw_indexing_5` | doc=`doc_hnsw_indexing` | type=`section` | title=概述
  - 内容预览：## 概述 HNSW 使用分层图结构进行近似最近邻搜索。搜索通常从高层入口点开始，逐层向下逼近目标邻居。
- `chunk_doc_hnsw_indexing_18` | doc=`doc_hnsw_indexing` | type=`section` | title=图片资产
  - 内容预览：## 图片资产 ![HNSW layered graph](images/hnsw_layers.png) **caption:** 分层图展示搜索从高层入口点开始，并逐层下降到低层邻居。 **ocr_text:** entry point layer 2 layer 1 layer 0 nearest neighbor
- `chunk_doc_hnsw_indexing_21` | doc=`doc_hnsw_indexing` | type=`image` | title=图片资产 - Image 1
  - 内容预览：Alt text: HNSW layered graph Caption: 分层图展示搜索从高层入口点开始，并逐层下降到低层邻居。 OCR: entry point layer 2 layer 1 layer 0 nearest neighbor

Returned top chunks：

- `chunk_doc_table_chunking_qa_5` | doc=`doc_table_chunking_qa` | type=`section` | title=概述
  - 内容预览：## 概述 表格问答的核心是行列语义绑定。若切分时丢失表头，模型可能把 Latency_ms 误读成 MRR@10，或把字段名误读为字段含义。
- `chunk_doc_rag_retrieval_pipeline_7` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=为什么需要混合检索
  - 内容预览：## 为什么需要混合检索 BM25 适合精确匹配技术术语、函数名、错误码和配置项；向量检索适合语义相似召回。技术博客平台同时包含自然语言、代码、表格和图片说明，因此单一路径通常不够稳定。
- `chunk_doc_pdf_markdown_parser_5` | doc=`doc_pdf_markdown_parser` | type=`section` | title=概述
  - 内容预览：## 概述 PDF 解析的目标是把非结构化页面转换为可检索的 Markdown 和资产清单。解析结果应包含正文、标题、代码块、表格、图片路径、caption、alt_text 和 OCR 文本。
- `chunk_doc_bm25_sparse_retrieval_5` | doc=`doc_bm25_sparse_retrieval` | type=`section` | title=概述
  - 内容预览：## 概述 BM25 是经典稀疏检索方法，适合根据词项匹配进行排序。它在技术文档中尤其适合召回函数名、参数名、错误码、类名、配置项和数据库字段。
- `chunk_doc_markdown_chunking_strategy_5` | doc=`doc_markdown_chunking_strategy` | type=`section` | title=概述
  - 内容预览：## 概述 Markdown 文档天然包含标题层级、列表、代码块、表格和图片引用，适合构建 parent-child chunk 关系。

### 12. eval_025 / text

Query：请根据文档回答这一段主要说明什么：表格资产

Expected：## 表格资产

Document hit：`False`

Gold chunks：

- `chunk_doc_hnsw_indexing_11` | doc=`doc_hnsw_indexing` | type=`section` | title=表格资产
  - 内容预览：## 表格资产
- `chunk_doc_hnsw_indexing_20` | doc=`doc_hnsw_indexing` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。
- `chunk_doc_hnsw_indexing_9` | doc=`doc_hnsw_indexing` | type=`section` | title=查询参数
  - 内容预览：## 查询参数 ef_search 控制查询阶段探索候选的范围。提高 ef_search 通常能提升召回率，但会增加查询延迟。

Returned top chunks：

- `chunk_doc_rag_retrieval_pipeline_13` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=表格资产
  - 内容预览：## 表格资产
- `chunk_doc_rag_retrieval_pipeline_7` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=为什么需要混合检索
  - 内容预览：## 为什么需要混合检索 BM25 适合精确匹配技术术语、函数名、错误码和配置项；向量检索适合语义相似召回。技术博客平台同时包含自然语言、代码、表格和图片说明，因此单一路径通常不够稳定。
- `chunk_doc_multimodal_retrieval_11` | doc=`doc_multimodal_retrieval` | type=`section` | title=表格资产
  - 内容预览：## 表格资产
- `chunk_doc_cross_encoder_rerank_7` | doc=`doc_cross_encoder_rerank` | type=`section` | title=为什么不做全库召回
  - 内容预览：## 为什么不做全库召回 Cross-Encoder 每次都要处理 query-candidate pair，计算成本高，因此适合对少量召回候选做精排，而不是对全库逐条打分。
- `chunk_doc_table_chunking_qa_11` | doc=`doc_table_chunking_qa` | type=`section` | title=表格资产
  - 内容预览：## 表格资产

### 13. eval_026 / text

Query：请根据文档回答这一段主要说明什么：代码资产

Expected：## 代码资产

Document hit：`False`

Gold chunks：

- `chunk_doc_hnsw_indexing_14` | doc=`doc_hnsw_indexing` | type=`section` | title=代码资产
  - 内容预览：## 代码资产
- `chunk_doc_hnsw_indexing_20` | doc=`doc_hnsw_indexing` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。
- `chunk_doc_hnsw_indexing_9` | doc=`doc_hnsw_indexing` | type=`section` | title=查询参数
  - 内容预览：## 查询参数 ef_search 控制查询阶段探索候选的范围。提高 ef_search 通常能提升召回率，但会增加查询延迟。

Returned top chunks：

- `chunk_doc_rag_retrieval_pipeline_16` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=代码资产
  - 内容预览：## 代码资产
- `chunk_doc_rag_retrieval_pipeline_7` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=为什么需要混合检索
  - 内容预览：## 为什么需要混合检索 BM25 适合精确匹配技术术语、函数名、错误码和配置项；向量检索适合语义相似召回。技术博客平台同时包含自然语言、代码、表格和图片说明，因此单一路径通常不够稳定。
- `chunk_doc_markdown_chunking_strategy_14` | doc=`doc_markdown_chunking_strategy` | type=`section` | title=代码资产
  - 内容预览：## 代码资产
- `chunk_doc_cross_encoder_rerank_7` | doc=`doc_cross_encoder_rerank` | type=`section` | title=为什么不做全库召回
  - 内容预览：## 为什么不做全库召回 Cross-Encoder 每次都要处理 query-candidate pair，计算成本高，因此适合对少量召回候选做精排，而不是对全库逐条打分。
- `chunk_doc_embedding_retrieval_14` | doc=`doc_embedding_retrieval` | type=`section` | title=代码资产
  - 内容预览：## 代码资产

### 14. eval_027 / text

Query：请根据文档回答这一段主要说明什么：图片资产

Expected：## 图片资产 ![HNSW layered graph](images/hnsw_layers.png) **caption:** 分层图展示搜索从高层入口点开始，并逐层下降到低层邻居。 **ocr_text:** entry point layer 2 layer 1 layer 0 nearest neighbor

Document hit：`False`

Gold chunks：

- `chunk_doc_hnsw_indexing_18` | doc=`doc_hnsw_indexing` | type=`section` | title=图片资产
  - 内容预览：## 图片资产 ![HNSW layered graph](images/hnsw_layers.png) **caption:** 分层图展示搜索从高层入口点开始，并逐层下降到低层邻居。 **ocr_text:** entry point layer 2 layer 1 layer 0 nearest neighbor
- `chunk_doc_hnsw_indexing_21` | doc=`doc_hnsw_indexing` | type=`image` | title=图片资产 - Image 1
  - 内容预览：Alt text: HNSW layered graph Caption: 分层图展示搜索从高层入口点开始，并逐层下降到低层邻居。 OCR: entry point layer 2 layer 1 layer 0 nearest neighbor
- `chunk_doc_hnsw_indexing_5` | doc=`doc_hnsw_indexing` | type=`section` | title=概述
  - 内容预览：## 概述 HNSW 使用分层图结构进行近似最近邻搜索。搜索通常从高层入口点开始，逐层向下逼近目标邻居。

Returned top chunks：

- `chunk_doc_pdf_markdown_parser_9` | doc=`doc_pdf_markdown_parser` | type=`section` | title=图片资产
  - 内容预览：## 图片资产 图片 chunk 应至少包含 image_id、image_path、caption、alt_text、ocr_text 和 nearby_text。
- `chunk_doc_rag_retrieval_pipeline_7` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=为什么需要混合检索
  - 内容预览：## 为什么需要混合检索 BM25 适合精确匹配技术术语、函数名、错误码和配置项；向量检索适合语义相似召回。技术博客平台同时包含自然语言、代码、表格和图片说明，因此单一路径通常不够稳定。
- `chunk_doc_multimodal_retrieval_11` | doc=`doc_multimodal_retrieval` | type=`section` | title=表格资产
  - 内容预览：## 表格资产
- `chunk_doc_cross_encoder_rerank_7` | doc=`doc_cross_encoder_rerank` | type=`section` | title=为什么不做全库召回
  - 内容预览：## 为什么不做全库召回 Cross-Encoder 每次都要处理 query-candidate pair，计算成本高，因此适合对少量召回候选做精排，而不是对全库逐条打分。
- `chunk_doc_rag_retrieval_pipeline_20` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=图片资产
  - 内容预览：## 图片资产 ![RAG pipeline diagram](images/rag_pipeline.png) **caption:** 流程图展示 Document Recall → BM25 / Vector Recall → RRF → Rerank → Parent-child Expansion → Answer with Citations。 **ocr_text:** Document Recall BM25 Vector RRF Rerank Parent-child Citations

### 15. eval_028 / text

Query：请根据文档回答这一段主要说明什么：建议标注

Expected：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。

Document hit：`False`

Gold chunks：

- `chunk_doc_hnsw_indexing_20` | doc=`doc_hnsw_indexing` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。
- `chunk_doc_hnsw_indexing_18` | doc=`doc_hnsw_indexing` | type=`section` | title=图片资产
  - 内容预览：## 图片资产 ![HNSW layered graph](images/hnsw_layers.png) **caption:** 分层图展示搜索从高层入口点开始，并逐层下降到低层邻居。 **ocr_text:** entry point layer 2 layer 1 layer 0 nearest neighbor
- `chunk_doc_hnsw_indexing_7` | doc=`doc_hnsw_indexing` | type=`section` | title=建库参数
  - 内容预览：## 建库参数 M 控制每个节点的连接数量，ef_construction 控制索引构建时探索候选的范围。更高值通常提升召回但增加内存和构建时间。

Returned top chunks：

- `chunk_doc_rag_retrieval_pipeline_22` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。
- `chunk_doc_rag_retrieval_pipeline_7` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=为什么需要混合检索
  - 内容预览：## 为什么需要混合检索 BM25 适合精确匹配技术术语、函数名、错误码和配置项；向量检索适合语义相似召回。技术博客平台同时包含自然语言、代码、表格和图片说明，因此单一路径通常不够稳定。
- `chunk_doc_cross_encoder_rerank_20` | doc=`doc_cross_encoder_rerank` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。
- `chunk_doc_markdown_chunking_strategy_19` | doc=`doc_markdown_chunking_strategy` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。
- `chunk_doc_table_chunking_qa_20` | doc=`doc_table_chunking_qa` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。

### 16. eval_031 / text

Query：请根据文档回答这一段主要说明什么：概述

Expected：## 概述 Cross-Encoder 将 query 和候选文本拼接后联合编码，直接输出相关性分数。它通常比 bi-encoder 向量相似度判断更精细。

Document hit：`True`

Gold chunks：

- `chunk_doc_cross_encoder_rerank_5` | doc=`doc_cross_encoder_rerank` | type=`section` | title=概述
  - 内容预览：## 概述 Cross-Encoder 将 query 和候选文本拼接后联合编码，直接输出相关性分数。它通常比 bi-encoder 向量相似度判断更精细。
- `chunk_doc_cross_encoder_rerank_7` | doc=`doc_cross_encoder_rerank` | type=`section` | title=为什么不做全库召回
  - 内容预览：## 为什么不做全库召回 Cross-Encoder 每次都要处理 query-candidate pair，计算成本高，因此适合对少量召回候选做精排，而不是对全库逐条打分。
- `chunk_doc_cross_encoder_rerank_9` | doc=`doc_cross_encoder_rerank` | type=`section` | title=输入候选控制
  - 内容预览：## 输入候选控制 实际系统常使用 rerank_top_k 限制进入 Cross-Encoder 的候选数量，例如 50 或 100。

Returned top chunks：

- `chunk_doc_table_chunking_qa_5` | doc=`doc_table_chunking_qa` | type=`section` | title=概述
  - 内容预览：## 概述 表格问答的核心是行列语义绑定。若切分时丢失表头，模型可能把 Latency_ms 误读成 MRR@10，或把字段名误读为字段含义。
- `chunk_doc_rag_retrieval_pipeline_7` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=为什么需要混合检索
  - 内容预览：## 为什么需要混合检索 BM25 适合精确匹配技术术语、函数名、错误码和配置项；向量检索适合语义相似召回。技术博客平台同时包含自然语言、代码、表格和图片说明，因此单一路径通常不够稳定。
- `chunk_doc_pdf_markdown_parser_5` | doc=`doc_pdf_markdown_parser` | type=`section` | title=概述
  - 内容预览：## 概述 PDF 解析的目标是把非结构化页面转换为可检索的 Markdown 和资产清单。解析结果应包含正文、标题、代码块、表格、图片路径、caption、alt_text 和 OCR 文本。
- `chunk_doc_bm25_sparse_retrieval_5` | doc=`doc_bm25_sparse_retrieval` | type=`section` | title=概述
  - 内容预览：## 概述 BM25 是经典稀疏检索方法，适合根据词项匹配进行排序。它在技术文档中尤其适合召回函数名、参数名、错误码、类名、配置项和数据库字段。
- `chunk_doc_markdown_chunking_strategy_5` | doc=`doc_markdown_chunking_strategy` | type=`section` | title=概述
  - 内容预览：## 概述 Markdown 文档天然包含标题层级、列表、代码块、表格和图片引用，适合构建 parent-child chunk 关系。

### 17. eval_056 / table

Query：请找到包含该表格信息的 chunk：表格资产 - Table 1

Expected：| metadata_key | example | purpose | | --- | --- | --- | | document_id | doc_rag_retrieval_pipeline | filter by document | | chunk_id | doc_x#text_001 | citation and dedup | | cont

Document hit：`False`

Gold chunks：

- `chunk_doc_chroma_vector_store_12` | doc=`doc_chroma_vector_store` | type=`table` | title=表格资产 - Table 1
  - 内容预览：| metadata_key | example | purpose | | --- | --- | --- | | document_id | doc_rag_retrieval_pipeline | filter by document | | chunk_id | doc_x#text_001 | citation and dedup | | content_type | code | filter text/code/table/image | | heading_path | Retrieval/RRF | parent context |
- `chunk_doc_chroma_vector_store_19` | doc=`doc_chroma_vector_store` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。
- `chunk_doc_chroma_vector_store_11` | doc=`doc_chroma_vector_store` | type=`section` | title=表格资产
  - 内容预览：## 表格资产

Returned top chunks：

- `chunk_doc_sqlite_chunk_storage_11` | doc=`doc_sqlite_chunk_storage` | type=`section` | title=表格资产
  - 内容预览：## 表格资产
- `chunk_doc_sqlite_chunk_storage_12` | doc=`doc_sqlite_chunk_storage` | type=`table` | title=表格资产 - Table 1
  - 内容预览：| table_name | primary_key | columns | purpose | | --- | --- | --- | --- | | documents | document_id | title, source_path, created_at | document metadata | | chunks | chunk_id | document_id, parent_id, content_type, text | chunk storage | | chunk_relations | relation_id | child_chunk_id, parent_chunk_id, relation_type | parent-child mapping | | citations | citation_id | answer_id, chunk_id, span | citation tracking |
- `chunk_doc_rag_retrieval_pipeline_13` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=表格资产
  - 内容预览：## 表格资产
- `chunk_doc_markdown_chunking_strategy_12` | doc=`doc_markdown_chunking_strategy` | type=`table` | title=表格资产 - Table 1
  - 内容预览：| content_type | split_rule | required_context | | --- | --- | --- | | text | heading + paragraph + chunk_size | parent_heading_path | | code | function/class boundary | language, symbol_name | | table | table block | header row | | image | image reference | caption, alt_text, ocr_text |
- `chunk_doc_table_chunking_qa_12` | doc=`doc_table_chunking_qa` | type=`table` | title=表格资产 - Table 1
  - 内容预览：| method | Recall@10 | MRR@10 | Latency_ms | | --- | --- | --- | --- | | vector_only | 0.72 | 0.44 | 38 | | bm25_only | 0.69 | 0.41 | 22 | | bm25_vector_rrf | 0.84 | 0.55 | 45 | | rrf_cross_encoder | 0.86 | 0.68 | 190 |

### 18. eval_057 / table

Query：请找到包含该表格信息的 chunk：表格资产 - Table 1

Expected：| metric | definition | best_for | | --- | --- | --- | | Hit@K | whether any relevant item appears in top K | basic recall | | MRR | reciprocal rank of first relevant item | first

Document hit：`False`

Gold chunks：

- `chunk_doc_rag_evaluation_metrics_14` | doc=`doc_rag_evaluation_metrics` | type=`table` | title=表格资产 - Table 1
  - 内容预览：| metric | definition | best_for | | --- | --- | --- | | Hit@K | whether any relevant item appears in top K | basic recall | | MRR | reciprocal rank of first relevant item | first hit ranking | | nDCG@K | discounted gain with graded relevance | rank quality | | no_answer_accuracy | correct abstention on NOT_FOUND | hallucination control | | citation_accuracy | answer claims linked to correct chunks | generation groun...
- `chunk_doc_rag_evaluation_metrics_17` | doc=`doc_rag_evaluation_metrics` | type=`code` | title=代码资产 - hit_at_k
  - 内容预览：```python def hit_at_k(ranked_ids, relevant_ids, k): return int(any(item in relevant_ids for item in ranked_ids[:k])) ```
- `chunk_doc_rag_evaluation_metrics_18` | doc=`doc_rag_evaluation_metrics` | type=`code` | title=代码资产 - reciprocal_rank
  - 内容预览：```python def reciprocal_rank(ranked_ids, relevant_ids): for i, item in enumerate(ranked_ids, start=1): if item in relevant_ids: return 1.0 / i return 0.0 ```

Returned top chunks：

- `chunk_doc_sqlite_chunk_storage_11` | doc=`doc_sqlite_chunk_storage` | type=`section` | title=表格资产
  - 内容预览：## 表格资产
- `chunk_doc_sqlite_chunk_storage_12` | doc=`doc_sqlite_chunk_storage` | type=`table` | title=表格资产 - Table 1
  - 内容预览：| table_name | primary_key | columns | purpose | | --- | --- | --- | --- | | documents | document_id | title, source_path, created_at | document metadata | | chunks | chunk_id | document_id, parent_id, content_type, text | chunk storage | | chunk_relations | relation_id | child_chunk_id, parent_chunk_id, relation_type | parent-child mapping | | citations | citation_id | answer_id, chunk_id, span | citation tracking |
- `chunk_doc_rag_retrieval_pipeline_13` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=表格资产
  - 内容预览：## 表格资产
- `chunk_doc_markdown_chunking_strategy_12` | doc=`doc_markdown_chunking_strategy` | type=`table` | title=表格资产 - Table 1
  - 内容预览：| content_type | split_rule | required_context | | --- | --- | --- | | text | heading + paragraph + chunk_size | parent_heading_path | | code | function/class boundary | language, symbol_name | | table | table block | header row | | image | image reference | caption, alt_text, ocr_text |
- `chunk_doc_table_chunking_qa_12` | doc=`doc_table_chunking_qa` | type=`table` | title=表格资产 - Table 1
  - 内容预览：| method | Recall@10 | MRR@10 | Latency_ms | | --- | --- | --- | --- | | vector_only | 0.72 | 0.44 | 38 | | bm25_only | 0.69 | 0.41 | 22 | | bm25_vector_rrf | 0.84 | 0.55 | 45 | | rrf_cross_encoder | 0.86 | 0.68 | 190 |

### 19. eval_058 / table

Query：请找到包含该表格信息的 chunk：表格资产 - Table 1

Expected：| parameter | stage | effect | tradeoff | | --- | --- | --- | --- | | M | construction | graph connectivity | higher memory | | ef_construction | construction | construction search

Document hit：`False`

Gold chunks：

- `chunk_doc_hnsw_indexing_12` | doc=`doc_hnsw_indexing` | type=`table` | title=表格资产 - Table 1
  - 内容预览：| parameter | stage | effect | tradeoff | | --- | --- | --- | --- | | M | construction | graph connectivity | higher memory | | ef_construction | construction | construction search width | slower indexing | | ef_search | query | query search width | higher latency |
- `chunk_doc_hnsw_indexing_21` | doc=`doc_hnsw_indexing` | type=`image` | title=图片资产 - Image 1
  - 内容预览：Alt text: HNSW layered graph Caption: 分层图展示搜索从高层入口点开始，并逐层下降到低层邻居。 OCR: entry point layer 2 layer 1 layer 0 nearest neighbor
- `chunk_doc_hnsw_indexing_18` | doc=`doc_hnsw_indexing` | type=`section` | title=图片资产
  - 内容预览：## 图片资产 ![HNSW layered graph](images/hnsw_layers.png) **caption:** 分层图展示搜索从高层入口点开始，并逐层下降到低层邻居。 **ocr_text:** entry point layer 2 layer 1 layer 0 nearest neighbor

Returned top chunks：

- `chunk_doc_sqlite_chunk_storage_11` | doc=`doc_sqlite_chunk_storage` | type=`section` | title=表格资产
  - 内容预览：## 表格资产
- `chunk_doc_sqlite_chunk_storage_12` | doc=`doc_sqlite_chunk_storage` | type=`table` | title=表格资产 - Table 1
  - 内容预览：| table_name | primary_key | columns | purpose | | --- | --- | --- | --- | | documents | document_id | title, source_path, created_at | document metadata | | chunks | chunk_id | document_id, parent_id, content_type, text | chunk storage | | chunk_relations | relation_id | child_chunk_id, parent_chunk_id, relation_type | parent-child mapping | | citations | citation_id | answer_id, chunk_id, span | citation tracking |
- `chunk_doc_rag_retrieval_pipeline_13` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=表格资产
  - 内容预览：## 表格资产
- `chunk_doc_markdown_chunking_strategy_12` | doc=`doc_markdown_chunking_strategy` | type=`table` | title=表格资产 - Table 1
  - 内容预览：| content_type | split_rule | required_context | | --- | --- | --- | | text | heading + paragraph + chunk_size | parent_heading_path | | code | function/class boundary | language, symbol_name | | table | table block | header row | | image | image reference | caption, alt_text, ocr_text |
- `chunk_doc_table_chunking_qa_12` | doc=`doc_table_chunking_qa` | type=`table` | title=表格资产 - Table 1
  - 内容预览：| method | Recall@10 | MRR@10 | Latency_ms | | --- | --- | --- | --- | | vector_only | 0.72 | 0.44 | 38 | | bm25_only | 0.69 | 0.41 | 22 | | bm25_vector_rrf | 0.84 | 0.55 | 45 | | rrf_cross_encoder | 0.86 | 0.68 | 190 |

### 20. eval_059 / table

Query：请找到包含该表格信息的 chunk：表格资产 - Table 1

Expected：| method | input | speed | best_stage | | --- | --- | --- | --- | | BM25 | query terms + inverted index | fast | first-stage recall | | Bi-encoder | query vector + chunk vector | f

Document hit：`False`

Gold chunks：

- `chunk_doc_cross_encoder_rerank_12` | doc=`doc_cross_encoder_rerank` | type=`table` | title=表格资产 - Table 1
  - 内容预览：| method | input | speed | best_stage | | --- | --- | --- | --- | | BM25 | query terms + inverted index | fast | first-stage recall | | Bi-encoder | query vector + chunk vector | fast | semantic recall | | Cross-Encoder | query + candidate text | slow | rerank |
- `chunk_doc_cross_encoder_rerank_20` | doc=`doc_cross_encoder_rerank` | type=`section` | title=建议标注
  - 内容预览：## 建议标注 - 至少标注 3 个 text chunk。 - 表格整体作为 table chunk，同时保留表头。 - 代码按函数或类边界切分。 - 图片作为 image chunk，保留 image_id、alt_text、caption、ocr_text。 - 记录 parent_heading_path，用于 parent-child 扩展评测。
- `chunk_doc_cross_encoder_rerank_21` | doc=`doc_cross_encoder_rerank` | type=`image` | title=图片资产 - Image 1
  - 内容预览：Alt text: Cross-Encoder rerank flow Caption: 图中展示 query 与每个 candidate 拼接后输入 Cross-Encoder，输出 relevance score。 OCR: query candidate Cross-Encoder relevance score

Returned top chunks：

- `chunk_doc_sqlite_chunk_storage_11` | doc=`doc_sqlite_chunk_storage` | type=`section` | title=表格资产
  - 内容预览：## 表格资产
- `chunk_doc_sqlite_chunk_storage_12` | doc=`doc_sqlite_chunk_storage` | type=`table` | title=表格资产 - Table 1
  - 内容预览：| table_name | primary_key | columns | purpose | | --- | --- | --- | --- | | documents | document_id | title, source_path, created_at | document metadata | | chunks | chunk_id | document_id, parent_id, content_type, text | chunk storage | | chunk_relations | relation_id | child_chunk_id, parent_chunk_id, relation_type | parent-child mapping | | citations | citation_id | answer_id, chunk_id, span | citation tracking |
- `chunk_doc_rag_retrieval_pipeline_13` | doc=`doc_rag_retrieval_pipeline` | type=`section` | title=表格资产
  - 内容预览：## 表格资产
- `chunk_doc_markdown_chunking_strategy_12` | doc=`doc_markdown_chunking_strategy` | type=`table` | title=表格资产 - Table 1
  - 内容预览：| content_type | split_rule | required_context | | --- | --- | --- | | text | heading + paragraph + chunk_size | parent_heading_path | | code | function/class boundary | language, symbol_name | | table | table block | header row | | image | image reference | caption, alt_text, ocr_text |
- `chunk_doc_table_chunking_qa_12` | doc=`doc_table_chunking_qa` | type=`table` | title=表格资产 - Table 1
  - 内容预览：| method | Recall@10 | MRR@10 | Latency_ms | | --- | --- | --- | --- | | vector_only | 0.72 | 0.44 | 38 | | bm25_only | 0.69 | 0.41 | 22 | | bm25_vector_rrf | 0.84 | 0.55 | 45 | | rrf_cross_encoder | 0.86 | 0.68 | 190 |
