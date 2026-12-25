# 知识库问答：输出前可答性门禁、二次检索与忠实度评测

本文档同步以下已落地的改动（提交 `b7b6608`、`27cb9a9` 及本文档提交）：

- `RetrievalPipelineService.retrieve()` 在生成答案之前增加**可答性门禁**（命名实体 / 绝对限定词 / 内容词覆盖三项确定性检查），证据不足时不输出答案，返回 `NOT_FOUND`；
- 门禁判定不可答时追加缺失实体与缺失词做**一次二次检索**，重新判定后再决定回答或拒答；
- 修复 `_validate_answer` 把 LLM 返回的 `NOT_FOUND` 改写成带 `Sources` 答案的问题；
- 修复 `AgentDispatcher.retrieve_knowledge_base` 调用 `retrieve()` 时参数签名不匹配导致恒返回空结果的问题；
- 新增拒答评测脚本 `backend/eval/run_refusal_eval.py`（真正把 5 条负样本送入问答链路）与忠实度评测脚本 `backend/eval/run_faithfulness_eval.py`；
- 基准报告 `docs/benchmarks/resume-metrics-report.md` 新增 §9（改造前基线）与 §10（改造与忠实度结果）。

> 环境边界：全部数字来自离线确定性子集——SQLite 临时库、`DOCUMENT_EMBEDDING_PROVIDER=local_hash`、`DOCUMENT_VECTOR_STORE=sqlite`，无 Chroma / Elasticsearch / Cross-Encoder / LLM 生成 / 多模态 / HyDE，查询缓存关闭，`top_k=5`。不是生产容量口径。

---

## 1. 背景：为什么需要门禁

旧行为下 `retrieve()` 只要有召回结果就输出答案，拒答只靠 `RAG_NO_ANSWER_THRESHOLD`（默认 0.008）比较 RRF 分数。实测（`run_refusal_eval.py --mode threshold_only`，120 条 gold：115 正例 + 5 负例）：

| 项 | 实测 | 说明 |
| --- | --- | --- |
| 5 条负样本拒答率（`RAG_NO_ANSWER_THRESHOLD=0.008`） | **0/5** | 负样本均返回 5 条引用 + 拼接答案，`no_answer=false` |
| 负样本最高 RRF 分数 | 0.016393 – 0.038616 | eval_111 0.038206、eval_112 0.038351、eval_113 0.038616、eval_114 0.036244、eval_115 0.016393 |
| 正例最高 RRF 分数 | min 0.022951 / P5 0.03726 / median 0.038095 / max 0.039344 | 与负样本区间大面积重叠 |
| 阈值扫描（按记录的 `max_rrf_score` 解析重算） | 0.008–0.016：拒 0/5、误拒 0/115；0.02：拒 1/5、误拒 0/115；0.039：拒 5/5、误拒 97/115；0.04：拒 5/5、误拒 115/115 | 零误拒下最多拒 1/5（0.022951）；拒全 5 条需 0.038617，此时误拒 93/115 |

结论：RRF 分数是各路排名倒数之和，与绝对相关度无关，**单一全局阈值无法区分正负样本**——默认阈值 0.008 实际上不会拒答任何一条。问题不是「检索没找到相关片段」，而是「检索到相关片段 ≠ 证据能回答这个问题」；需要另一路「证据是否覆盖问题」的判据，并且放在所有输出路径的共同出口之前。

---

## 2. 改造后的流程

```text
用户提问
  ↓
混合召回（BM25 + 向量 + 可选重排）→ top_k 候选
  ↓
可答性判定 _assess_answerability(query, candidates)
  ├─ 可答 → 生成答案 / 抽取式拼接 → 校验引用 → 返回
  └─ 不可答 → 追加缺失实体/缺失词 → 二次检索（最多 RAG_ANSWERABILITY_REQUERY_ATTEMPTS 次）
                 ↓
              对原问题重新判定
                 ├─ 可答 → 采用二检结果 → 返回
                 └─ 仍不可答 → answer="NOT_FOUND"、no_answer=true、results=[]（不生成答案）
```

要点：

- 判定发生在 `_generate_answer` 之前，**抽取式（默认）与 LLM 生成两条输出路径共用同一个出口**；
- 拒答时 `results` 置空，避免不读 `no_answer` 的调用方（如 workflow research）拿到未作答证据；
- 门禁是纯规则，不调用 LLM，无额外 Token 成本；二次检索只对判定不可答的查询触发。

---

## 3. 可答性判定规则（`_assess_answerability`）

证据文本 = 每条候选的 `content` + `parent_content` + `document_name` + `document_id`，加上 `documents_by_id[document_id]` 的 `filename` + `summary`。三项检查任一不通过即 `answerable=false`：

| 检查 | 规则 | reason |
| --- | --- | --- |
| 命名实体缺失 | 从问题中抽取命名实体：以大写字母开头的词（`_ANSWERABILITY_ENTITY_SKIP` 跳过 What / How / Does / please 等疑问词与常见动词，`doc_*` 也跳过）、全大写缩写（≥ 2 字符）、含 `.` 或 `-` 且带数字的名称（如 `GPT-5.1`）。实体在证据文本中按词边界（`(?<![a-z0-9_])…(?![a-z0-9_])`）找不到即缺失 | `missing_entities` |
| 绝对/限定词缺失 | 问题中出现 `every / always / never / complete / official / exactly / universal / entire / guarantee / guaranteed` 等限定词，但该词不在证据 token 中 | `missing_qualifiers` |
| 内容词覆盖不足 | 问题内容词（`DocumentEmbeddingService._tokenize`：小写英文/数字词（≥ 2 字符，含 `_ + - . / #`）加 CJK 单字）过一遍后，去掉停用词（`_ANSWERABILITY_STOPWORDS`）、意图词（`_ANSWERABILITY_INTENT_TERMS`，如 find / explain / summary / main / topic）、限定词、CJK 停用单字、`doc_xxx` 及其拆词；剩余词在证据 token 中的覆盖率 `< RAG_ANSWERABILITY_MIN_COVERAGE`（默认 0.5） | `low_term_coverage` |
| 无结果 | 候选为空 | `no_results` |

判定结果字段：`answerable`、`reasons`、`term_coverage`、`min_term_coverage`、`terms`、`matched_terms`、`missing_terms`、`missing_entities`、`missing_qualifiers`。

**二次检索 `_build_requery(query, assessment)`**：把 `missing_entities + missing_terms` 去重后追加到原查询末尾（如 `How do I deploy Chroma to a Kubernetes cluster? Kubernetes deploy kubernetes cluster`），重跑 `_retrieve_candidates`，再用**原问题**对二检结果重新判定；仅当二检「可答」或覆盖率不低于首轮时才采用二检结果，否则保留首轮并拒答。每次尝试记入 `requery_log`。

**`_validate_answer` 修正**：答案本身为 `NOT_FOUND`（大小写不敏感、去空白后）时直接返回 `NOT_FOUND`；原逻辑会因答案不含 `[id]` 而追加 `Sources: [...]`，使外层 `answer.upper() == 'NOT_FOUND'` 判定失效，LLM 拒答被改写成带引用的答案。真实答案追加引用的原行为不变。

---

## 4. 配置与返回契约

### 4.1 环境变量（`backend/.env.example` 已补）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `RAG_ANSWERABILITY_DEFAULT_ENABLED` | `true` | 门禁总开关；设 `false` 回到改造前行为（用于 A/B 对照） |
| `RAG_ANSWERABILITY_MIN_COVERAGE` | `0.5` | 内容词覆盖率下限 |
| `RAG_ANSWERABILITY_REQUERY_ATTEMPTS` | `1` | 不可答时二次检索最大次数，`0` 关闭二次检索 |
| `RAG_NO_ANSWER_THRESHOLD` | `0.008` | 保留原 RRF 阈值判定（与门禁取并：任一说不可答即拒答） |

### 4.2 `retrieve()` options（`/api/knowledge-base/query` 的 `options` 字段透传）

| option | 说明 |
| --- | --- |
| `answerability` | `bool`，覆盖 `RAG_ANSWERABILITY_DEFAULT_ENABLED` |
| `answerability_requery_attempts` | `int`，覆盖 `RAG_ANSWERABILITY_REQUERY_ATTEMPTS` |
| `generate_answer` / `rerank` / `rewrite` / `hyde` / `multimodal` / `bm25_weight` / `vector_weight` / `image_weight` | 原有选项不变 |

### 4.3 返回体变化（`RetrievalPipelineService.retrieve`）

原有字段 `query / rewrites / documents_considered / results / answer / no_answer / trace` 不变，新增：

- 顶层 `answerability`（门禁开启时）：判定结果 + `requery_attempts` + `requery_log`；
- `trace.answerability`：判定结果 + `enabled / refused / requery_attempts / requery_log / candidate_count / max_rrf_score / top_candidates`（门禁关闭时为 `{"enabled": false, "refused": false}`）；
- 拒答时：`answer="NOT_FOUND"`、`no_answer=true`、`results=[]`、`trace.final_count=0`，但 `trace.stage_candidates` / `trace.answerability.top_candidates` 仍保留候选与分数供调试；
- 审计表 `retrieval_audit_logs` 的 `no_answer` 与 `trace_json` 同步记录门禁结果（`/api/knowledge-base/debug/retrievals` 可直接查看）。

`RAG_NO_ANSWER_THRESHOLD` 命中拒答（非门禁）或 `_validate_answer` 返回 `NOT_FOUND`（无引用）时行为与旧版一致：`answer="NOT_FOUND"`、`no_answer=true`，`results` 保留。

---

## 5. 改动清单

| 文件 | 改动 |
| --- | --- |
| `backend/services/retrieval_pipeline_service.py` | 新增 `_assess_answerability` / `_build_requery` / `_content_terms` / `_named_entities` / `_qualifier_terms` 与词表常量；`retrieve()` 拆出 `_retrieve_candidates()` 并接入门禁、二次检索、拒答置空、trace 记录；`_validate_answer` 增加 `NOT_FOUND` 透传；stage 计时改为累加（`requery_ms`） |
| `backend/services/chat/agent_dispatcher.py` | `retrieve_knowledge_base` 改为 `retrieve(query, principal, top_k, options={"generate_answer": False})`；按 `document_ids` 过滤 `document_id`；结果字段改用 `citation_chunk_id` / `document_name` / `rrf_score`；`citations` 回退为 `citation_chunk_id` 列表 |
| `backend/.env.example` | 新增 3 个 `RAG_ANSWERABILITY_*` 变量及注释 |
| `backend/eval/run_refusal_eval.py` | 新增 `--mode full|threshold_only`、`--no-answerability`、`--requery-attempts`；记录每条查询的 `answerability`（reasons / term_coverage / missing_entities / missing_qualifiers / requery_log）、`refused_by_answerability`、`candidate_count`、延迟 P50/P95；`threshold_sweep` 改为基于记录的候选 `max_rrf_score` 解析重算（与门禁解耦） |
| `backend/eval/refusal_eval_results.json` | 重新生成（full 模式） |
| `backend/eval/run_faithfulness_eval.py` | 新增忠实度 / 引用准确率评测脚本 |
| `backend/eval/faithfulness_eval_results.json` | 首次生成 |
| `backend/tests/test_answerability_gate.py` | 新增 9 条单测 |
| `backend/tests/test_refusal_eval.py` | 拒答评测脚本的 5 条单测 |
| `backend/eval/README.md` | 第 8 步补门禁模式说明，新增第 9 步忠实度评测 |
| `docs/benchmarks/resume-metrics-report.md` | §7 注记、§8 第 3 段重写、§9 改为改造前基线、新增 §10 |
| `docs/knowledge-base-answerability-gate.md` | 本文档（改动说明与实测结果） |
| `README.md` / `README_EN.md` / `CHANGELOG.md` | 文档索引与更新日志条目 |

`agent_dispatcher.py` 原问题：`retrieve()` 的签名是 `(query, principal, top_k=6, options=None)`，调用方却传了 `document_ids=` 与 `generate_answer=`，运行期抛 `TypeError` 被 `except Exception` 吞掉、恒返回 `{"results": [], "citations": []}`；单测 `test_agent_dispatcher_uses_pipeline_options_contract` 固定新契约。

---

## 6. 评测脚本用法

在 `backend/` 目录下执行（Windows）：

```powershell
# 拒答评测：默认 full 模式（门禁开启），输出 refusal_eval_results.json
.venv/Scripts/python.exe eval/run_refusal_eval.py

# 改造前基线：关闭门禁（等价提交 b7b6608 的语义）
.venv/Scripts/python.exe eval/run_refusal_eval.py --mode threshold_only --output eval/refusal_eval_threshold_only.json

# 忠实度评测：默认抽取式答案
.venv/Scripts/python.exe eval/run_faithfulness_eval.py

# 忠实度评测：LLM 生成分支（需要已配置的 LLM key；无 key 时回退抽取式并在结果中标注）
.venv/Scripts/python.exe eval/run_faithfulness_eval.py --generation llm --skip-negatives
```

- 语料口径：原始 15 文档 zip 不在仓库，脚本默认用 `chunk_manifest.csv`（334 块布局与 id）+ `ragas_eval*.json` 保存的 chunk 全文（184/334 块，冲突 0）重建临时 SQLite fixture（13 块退回 180 字符预览，table/image 30 块的 `search_text` 用 parser 构造器重建）；`--db-path` 可指向已用 `import_eval_corpus.py` 导入的库（只读复制）。
- 该 fixture 上正例 Chunk Hit@5 为 25.2%（非线上口径 97.4%），只用于检验拒答/忠实度判定，不与 `gold_eval_qwen37_chroma.json` 的绝对分数对比。

---

## 7. 评测结果

### 7.1 拒答（`backend/eval/refusal_eval_results.json`，full 模式）

| 项 | 实测 | 说明 |
| --- | --- | --- |
| 负样本拒答率 | **5/5 = 100%** | 5 条全部由 `answerability` 拒答（`negative_refused_by_answerability=5`），`results=[]`、`answer="NOT_FOUND"` |
| 正例误拒率 | **0/115 = 0%** | 115 条正例全部 `answerable=true`；覆盖 min 0.5（仅 `document_recall` 类）、中位 1.0 |
| 负样本拒答原因 | eval_111：`missing_entities`(Kubernetes)+`low_term_coverage`(0.25)；eval_112：`missing_entities`(Redis, Streams)+`missing_qualifiers`(complete)+低覆盖(0.1667)；eval_113：`missing_qualifiers`(every)；eval_114：`missing_entities`(GPT-5.1)+`missing_qualifiers`(official)；eval_115：`missing_entities`(Vue)+`missing_qualifiers`(complete)+低覆盖(0.0) | eval_113 靠限定词「every」拦截：语料有 OCR / image embedding 对比表，但没有「全面优于」的证据 |
| 二次检索救回率 | **0/5**（`requery_attempts.total=5`、`mean=0.042`、`max=1`） | 语料里没有 Kubernetes / Redis Streams / Vue / GPT-5.1 的证据，扩大召回找不到就是找不到；二次检索恢复逻辑由单测 `test_requery_recovers_when_second_retrieval_covers_missing_entity` 覆盖 |
| 平均检索次数 / 延迟 | 正例 115 条仅首轮检索（平均 1.0 次），延迟 P50 **114 ms** / P95 **166 ms** / max 388 ms；负样本含 1 次 requery，P50 **202 ms** / P95 **263 ms** | 同机本地 SQLite + local_hash（离线 fixture，非生产容量口径）。延迟逐次波动：同代码另一次复跑 `full` 正例 P50 100 / P95 119 ms、负样本 P50 226 / P95 245 ms；`threshold_only`（关闭门禁）复跑正例 P50 101 / P95 113 ms、负样本 P50 99 / P95 442 ms（首条含预热）。正例两模式无显著差异，负样本多 1 次 requery（约 +100 ms） |

### 7.2 忠实度（`backend/eval/faithfulness_eval_results.json`，`generation=extractive`）

默认 `RAG_GENERATION_DEFAULT_ENABLED=false`，答案为 top-3 被引用 chunk 原文拼接。

| 项 | 实测 | 说明 |
| --- | --- | --- |
| 评测对象 | 120 条 gold：115 正例给出答案，5 负例被门禁拒答 | — |
| claim 支持率（子串） | **2461 / 2461 = 1.0** | 按行拆句，规范化空白后检查该句是否逐字出现在被引用 chunk 的 `content` 中 |
| 交叉验证 | `faithfulness_substring_any_result=1.0`；token 重叠 ≥ 0.8 代理 2461/2461 = 1.0 | 三个口径一致 |
| 引用 ID 合法性 | **345 / 345 = 1.0**（`citation_ids_illegal=0`） | 答案末尾 `Sources: [id] ...` 中的 id 全部属于本次 `results` |
| 引用内容对齐 | **345 / 345 = 1.0** | 每个引用 id 的 content 都出现在答案正文中 |
| 含 `Sources:` 后缀的答案 | 115 / 115 | — |
| LLM / NLI 蕴含判定（RAGAS `Faithfulness` 口径） | **SKIP** | `nli_judge.status=SKIP`：无 LLM key（`OPENAI_API_KEY` / `GOOGLE_API_KEY` 未配置）、`ragas` 未安装、`transformers` / `torch` 未安装（无本地 NLI 模型）。SKIP 不算通过，**LLM 生成答案的忠实度仍无实测数字** |

说明：抽取式路径 1.0 是构造性结论——答案就是被引用 chunk 原文的拼接，子串检查只能证明「没有被改写 / 没有编造」，不能替代对生成式答案的 NLI 蕴含判定。配置 LLM key 后用 `--generation llm` 重跑同一脚本即可得到生成式答案的忠实度与引用准确率。

---

## 8. 测试

| 测试 | 内容 | 结果 |
| --- | --- | --- |
| `backend/tests/test_answerability_gate.py`（9 条） | `_validate_answer` 透传 `NOT_FOUND`；缺失实体 + 低覆盖；限定词拦截；可答正例；`retrieve()` 拒答且 `results=[]`；`answerability=false` 开关；requery 恢复（二检命中后放行）；`answerability_requery_attempts=0`；`agent_dispatcher` 调用契约 | 9 passed |
| `backend/tests/test_refusal_eval.py`（5 条） | 拒答评测脚本本身（桩管线、阈值覆盖、fixture 重建、小 fixture 端到端） | 5 passed |
| 相关回归（`test_hybrid_rag_integration`、`test_knowledge_base_v1`、`test_knowledge_base_api_e2e`、`test_workflow_engine`、`test_workflow_phase2`、`test_acl_eval`、`test_knowledge_base_storage_browse`、`test_evaluation_reports`、`test_agent_dispatcher`） | 与上两行合计 11 个测试文件一起跑：检索 / 知识库 / 工作流回归 | 144 passed |
| `tests/unit` | 后端单元测试 | 201 passed, 5 skipped |

---

## 9. 局限与后续

1. **规则是启发式的**：`RAG_ANSWERABILITY_MIN_COVERAGE=0.5` 与限定词表是针对本 15 文档 gold 集调定的超参，换语料需重新校准；命名实体识别面向英文（句中大写词、缩写、版本号），中文自由问法只做了 12 条正例 + 3 条负样本（Kubernetes / Redis / Vue）的手工抽样（全部正确），尚未在真实用户问句分布上系统评测。
2. **正例 115 条是模板化问法**（`What does the main section in doc_X explain?` 等），门禁零误拒是在该分布上的结论。
3. **二次检索在本语料上救回 0/5** 属预期（缺失实体在语料中不存在）；其价值场景是「缺失词其实存在于语料另一处」，目前只有单测覆盖，没有真实正例触发过 requery。
4. **生成式分支未实跑**：LLM 生成（`generate_answer=true`）下的拒答与忠实度均因本机无 LLM key / NLI 环境而记 SKIP；`_validate_answer` 的 `NOT_FOUND` 修复只有单测覆盖。
5. **`RAG_NO_ANSWER_THRESHOLD` 仍保留**：对拒答实际不起作用（见 §1），保留仅为兼容既有配置；新语料上若要用它，应换成绝对相关度（向量余弦 / 重排分数）阈值。
6. **缓存键包含 `options`**：门禁开 / 关、requery 次数不同的调用不会互相命中缓存（`KB_QUERY_CACHE_TTL_SECONDS` 默认 0 关闭）。
