# 知识库：对象存储优先入库、文档浏览、AI 概览与 PDF 本地解析

本文档同步以下已落地的改动（提交 `c806315`、`45e5300`）：

- 上传 / 连接器文件先写入知识库对象存储，再由解析线程从对象存储读回解析；
- 知识库改为「左侧目录树 + 右侧文档详情」两栏界面，支持预览 / 文本 / 在线编辑 / 版本历史 / 下载 / 移动分类 / 删除；
- 文档详情提供 AI 概览与「结论出处（相似度）」；
- 按租户、用户、角色、用户组做 ACL 过滤，覆盖目录、详情、正文、下载与管理操作；
- 「向知识库提问」从知识库页面移到「检索评测」页面；
- PDF 在未配置 `MINERU_TOKEN` 或 MinerU 失败时回退本地 `pypdf` 文本提取，并新增「重新解析」。

## 1. 入库流程（对象存储优先）

入口统一为 `backend/services/document_ingest_service.py`：

| 函数 | 说明 |
| --- | --- |
| `create_document_from_bytes(data, filename, app, parse_async, metadata, doc_id=None)` | 上传接口调用：校验扩展名（`pdf/docx/pptx/md/txt/markdown`）、生成 `doc_<12hex>` 与 sha256、写入对象存储、写 `documents` 记录，然后启动解析线程 |
| `create_document_from_path(file_path, filename, ...)` | 连接器调用：读取源文件字节后走 `create_document_from_bytes`，同样先落对象存储 |
| `_parse_document(doc_id, filename)` | 从对象存储读回字节 → 暂存到 `uploads/.kb_staging/<doc_id>/<filename>` → `FileParserService.parse_file` → 保存解析结果、统一文档与 ACL、图片说明 → 结构感知分块（`KNOWLEDGE_CHUNK_TOKEN_SIZE=450`、重叠 50）→ 摘要 / 嵌入 / 图片 → AI 概览，最后删除暂存文件 |
| `read_document_raw_bytes(document)` | 下载 / 重解析读取原始文件（支持 `file://`、`oss://` 与旧本地路径） |
| `rebuild_document_content(doc_id, markdown, filename, created_by)` | 在线编辑：保存旧版本快照、写入新原始对象版本、更新正文与版本号、重建分块/索引/嵌入、重生成摘要与概览 |
| `retry_document_parse(doc_id, app, parse_async)` | 重新解析：状态置回 `pending`、清理 `error_message`、从对象存储重新跑解析管线 |
| `purge_document(doc_id)` | 删除：移除向量/BM25 索引、删除对象存储原始文件（兼容删除旧本地文件）、软删除记录 |

解析状态：`pending → parsing → ready`，失败为 `error`（带 `error_message`）。

## 2. 对象存储后端

实现位于 `backend/services/kb_object_storage.py`：

- 抽象接口 `KBObjectStore`：`put / get / delete / exists / get_metadata`。
- **本地目录后端** `LocalKBObjectStore`（默认）：目录 `backend/data/kb_objects`（`KB_OBJECT_STORAGE_DIR` 覆盖），URI 形如 `file:///abs/path`；写入时在文件旁写 `<file>.meta.json`，记录 `content_type` 与 ACL 元数据。
- **阿里云 OSS 后端** `OSSKBObjectStore`（复用 `services/oss_service.OSSService`）：URI 形如 `oss://kb/...`，ACL 元数据通过 `x-oss-meta-acl` 请求头写入对象。
- 后端选择顺序（`build_kb_object_store`）：`KB_STORAGE_BACKEND=auto`（默认）或 `oss` 时，若 `OSS_ACCESS_KEY_ID / OSS_ACCESS_KEY_SECRET / OSS_BUCKET_NAME` 配置齐全且 OSS 可用则使用 OSS；否则回退本地目录。显式 `local` 始终本地。
- 对象 key 规则 `build_kb_object_key(tenant_id, owner_id, doc_id, filename, prefix)`：

  ```text
  {prefix}/{tenant}/{owner}/{doc_id}/{filename}     # OSS 默认 prefix=kb（KB_OBJECT_STORAGE_PREFIX / KB_OSS_PREFIX）
  {tenant}/{owner}/{doc_id}/{filename}              # 本地目录默认不加前缀
  ```

  各段由 `_safe_segment` 清洗（保留 Unicode 字符、去除首尾 `._-`、最长 120）；`_safe_key_parts` 拒绝 `..` 与 NUL；本地后端还校验解析后的绝对路径必须位于 `base_dir` 之下。
- 在线编辑产生的新版本对象放在 `{doc_id}/v{version}/` 下（`store_document_version_object`）。
- 单例由 `get_kb_object_store()` 提供，测试可用 `reset_kb_object_store()` 重置；删除采用 `delete_object_best_effort(uri)`。

## 3. 数据模型变化（`services/database_service.py`）

- `documents` 表新增列（SQLite 旧库通过 `document_new_columns` 自动迁移补列）：
  `storage_uri`、`storage_backend`（默认 `local`，OSS 为 `oss`）、`category`（默认空）、`version`（默认 1）、`ai_overview`（JSON 文本）、`overview_generated_at`。
- 新表 `document_versions`：`id`、`document_id`、`version`、`filename`、`markdown_content`、`summary`、`storage_uri`、`file_size`、`created_by`、`created_at`；`document_id` 外键级联删除。
- 新增能力：`list_documents_for_listing()`、`list_accessible_documents_for_browse(**principal)`（与检索同口径的 ACL，覆盖所有状态，不返回正文/嵌入字段）、`is_document_accessible(...)`、`update_document_metadata(...)`、`update_document_storage(...)`、`update_document_content(...)`（版本号 +1）、`save_document_version / list_document_versions / get_document_version`。

## 4. 接口一览（`backend/routes/knowledge_base_routes.py`，前缀 `/api/knowledge-base`）

身份通过请求头传入并参与 ACL：`X-Tenant-Id`、`X-User-Id`、`X-Role-Ids`、`X-Group-Ids`（登录态上下文存在时优先取其用户/角色/租户）。

| 方法与路径 | 说明 |
| --- | --- |
| `POST /documents` | 上传（multipart：`file`、`category`、`visibility`、`allowed_user_ids`、`allowed_role_ids`、`allowed_group_ids`）。原始字节直接读入内存并落对象存储，**不再**使用 `secure_filename` 清空中文文件名（`_sanitize_filename` 保留 Unicode）。返回 202 `{document_id, status:'pending', visibility, storage_uri, storage_backend}` |
| `GET /storage/status` | `{backend: 'local' \| 'oss', isolated: true}` |
| `GET /catalog` | 目录树数据：当前身份可浏览的全部文档（含 `pending/parsing/error`，每条带 `chunks_count`、`category`、`visibility`、`status`、`storage_backend`） |
| `GET /documents` | 同上（列表口径） |
| `GET /documents/<id>` | 文档详情：`document`（隐藏正文/嵌入字段）、`markdown`、`chunks_count`（不含 parent 块）、`overview`、`citations`、`versions`、`images_count` |
| `GET /documents/<id>/text` | 正文 `markdown` 与分块列表 `chunks`（`id/index/title/chunk_type/content`） |
| `GET /documents/<id>/download` | 从对象存储读原始文件下载（旧本地路径兼容） |
| `PATCH /documents/<id>` | 修改 `category / visibility / allowed_user_ids / allowed_role_ids / allowed_group_ids`；`visibility` 取值 `tenant/public/private/restricted`。需所有者或管理员 |
| `DELETE /documents/<id>` | 清理索引与对象存储文件并软删除；需所有者或管理员 |
| `PUT /documents/<id>/content` | 在线编辑正文（`{markdown, filename}`）：保存旧版本快照、写新版本对象、重建分块与索引、重生成概览；返回最新详情 |
| `POST /documents/<id>/overview` | 重新生成 AI 概览；无正文时 409 |
| `POST /documents/<id>/reparse` | 重新解析失败文档，返回 202 `{status:'pending'}`；要求文档有 `storage_uri` 或 `file_path`；需所有者或管理员 |
| `GET /documents/<id>/versions` | 版本列表（不含正文，含 `markdown_length`） |
| `GET /documents/<id>/versions/<n>` | 指定版本内容 |
| `POST /query` | 检索问答（首页提问面板即调用它） |
| `GET /debug/retrievals`、`/observability/summary`、`/evaluations/latest`、`/evaluations/history`、`/indices/status`、`/dashboard`、`/quota` | 原有调试、评估与配额接口保持不变 |

ACL 口径：`_visible_document_record` 先取记录再按 `is_document_accessible` 判断，无权返回 403、不存在返回 404；管理操作再由 `_can_manage_document` 校验所有者或 `admin` 角色。上传接口先过 `auth/quotas` 的用户配额检查（超限 429，带 `Retry-After`）。

## 5. AI 概览与结论出处（`backend/services/kb_overview_service.py`）

- `build_overview(markdown, filename, title, llm_service)`：LLM 可用时调用 `llm_service.chat(..., caller="kb_overview")` 生成 JSON `{"headline", "sections":[{title, points}]}`；不可用或调用失败时走确定性的 `_structured_from_markdown`（按 Markdown 标题抽取章节，最多 8 节、每节 3 条要点）。
- 针对按「`## 第 N 页`」页码拼接的本地 PDF 文本：`extract_sections_from_markdown` 跳过页码标题行；若抽取出的章节不超过 1 个，`_page_bucket_sections` 把页码分桶为约 5 个「第 a–b 页」小节，并通过各页句子的交集去除每页重复出现的页眉/页脚样句子，每节取最长且不少于 20 字的 3 句（每句 ≤200 字）。
- `generate_document_overview(document_id, ...)`：写入 `documents.ai_overview` 与 `overview_generated_at`，概览标题同时作为摘要兜底。
- `compute_conclusion_citations(document, chunks, limit=12)`：对非 parent 分块用 `DocumentEmbeddingService.rank_chunks(filename + summary, top_k)` 计算相关性，返回 `{index, chunk_id, chunk_index, paragraph(从 1 编号), title, heading_path, chunk_type, excerpt(240 字), similarity(3 位小数)}`；嵌入不可用时按块序号兜底。前端在详情右侧展示「结论出处（共 N 条）」，每条标注「本文档 · 第 N 段 · 标题」与相似度。

## 6. PDF 本地解析回退与重新解析

`backend/services/file_parser_service.py`：

- 解析分支顺序：文本类（`txt/md/markdown`）直接读取；Docling 支持的扩展名优先 Docling；`docx` / `pptx` 本地解析；其余文件走 MinerU。
- **PDF 兜底**：未配置 `MINERU_TOKEN` 时直接调用 `_parse_pdf_local`；配置了 MinerU 但调用失败时也尝试 `_parse_pdf_local`，本地成功就用本地结果，本地也失败则保留 MinerU 原始错误（便于排查服务端/权限问题）。
- `_parse_pdf_local` 使用 `pypdf.PdfReader` 逐页 `extract_text()`，生成 `## 第 {n} 页` 加每页文本的 Markdown（无文字页写「（本页无可提取文本）」，单页上限 60000 字）；总字数不足 20 时返回「PDF 未能提取到可用文本（可能是扫描件，需要配置 MINERU_TOKEN 启用 OCR 解析）」。返回值带 `parser_metadata: {parser: 'pypdf', pages}`。
- 页数上限仍由 `PDF_MAX_PAGES`（默认 15）控制。
- `backend/api/__init__.py` 现在**总是**初始化文件解析服务（以前未配置 MinerU/Docling 时不初始化），启动日志会写明「MINERU_TOKEN 未配置，PDF 使用本地 pypdf 提取，扫描件需配置 MINERU_TOKEN 启用 OCR」。
- `backend/requirements.txt` 新增 `pypdf>=4.0.0`。
- 失败的文档可在详情页红色报错条点击「重新解析」（`reparsing` 期间按钮禁用并显示旋转图标），或调用 `POST /api/knowledge-base/documents/<id>/reparse`；文档重新进入 `pending`，前端轮询至 `ready`/`error`。

## 7. 前端

- **知识库** `frontend/src/views/KnowledgeBase.vue`：左侧目录栏（「知识库目录」、刷新、上传文档入口、身份 2×2 输入、全部文档 + 知识分类树、文件夹计数展开/收起、文档条目含类型图标/标题/`id · 日期` 与解析中/失败状态点）；右侧为上传面板（拖拽区、知识分类 datalist、可见范围与受限时的授权角色/用户组、「上传并写入对象存储」、存储后端提示）或文档详情（标题行与元信息、操作按钮：预览/文本/下载/在线编辑/版本历史/移动到分类/删除；报错条与重新解析；正文预览 `v-html` 渲染 Markdown、分块文本、编辑区、版本列表与版本查看；右侧 AI 概览卡片与结论出处卡片）。轮询在文档处于 `pending/parsing` 时每 3 秒刷新一次。
- **检索评测** `frontend/src/views/EvaluationDashboard.vue`：接收原知识库的「向知识库提问」面板——租户/用户/角色/用户组输入（作为 `X-*` 请求头）、问题输入框（Ctrl+Enter 发送）、检索选项（查询改写、HyDE、图片检索、交叉编码器重排、LLM 生成回答 → `generate_answer`）、「检索并回答」按钮、回答区与引用列表（`#n 文档名`、chunk id、正文、BM25/Vector/RRF/Rerank 三位小数分数），下方仍是评测报告、历史与失败用例。
- 页面左右布局沿用 DSH 设计：`body.has-dsh-sidebar` 下知识库页面左侧为 280px 侧边栏留位；全部颜色走 `--color-*` CSS 变量。

## 8. 配置项（`backend/.env.example`）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `KB_STORAGE_BACKEND` | `auto` | `auto`（有 OSS 配置用 OSS，否则本地）/ `local` / `oss` |
| `KB_OBJECT_STORAGE_DIR` | `backend/data/kb_objects` | 本地对象存储根目录 |
| `KB_OBJECT_STORAGE_PREFIX` / `KB_OSS_PREFIX` | `kb` | OSS 对象 key 前缀 |
| `KB_DEFAULT_VISIBILITY` | `private` | 已登录用户上传默认可见性；匿名上传默认 `tenant` |
| `KB_ADMIN_BYPASS_ACL` / `KB_USER_MAX_*` / `KB_USER_DAILY_UPLOAD_LIMIT` / `KB_QUERY_RATE_LIMIT_ENABLED` / `KB_QUERY_CACHE_TTL_SECONDS` | 见 `.env.example` | 既有配额、限流与缓存配置 |
| `MINERU_TOKEN` / `MINERU_API_BASE` / `PDF_MAX_PAGES` | 空 / `https://mineru.net` / `15` | MinerU 解析；未配置时 PDF 走本地 `pypdf` |
| `DOCLING_ENABLED` / `DOCLING_MAX_PAGES` | `true` / `100` | Docling 统一解析开关与页数上限 |

> 注意：`backend/.env.example` 中 `MINERU_TOKEN` 默认是占位串 `your-mineru-token-here`，直接复制为 `.env` 会被视为「已配置」，从而继续请求 MinerU 并在 401 后回退本地；若要严格走本地提取，请把该行留空。对象存储相关的 `KB_STORAGE_BACKEND`、`KB_OBJECT_STORAGE_DIR`、`KB_OBJECT_STORAGE_PREFIX`、`KB_OSS_PREFIX` 已加入 `backend/.env.example`。

## 9. 测试与已知限制

- 后端：`backend/tests/test_knowledge_base_storage_browse.py`（6 个：对象存储入库并解析、Unicode 文件名与 key 分层、跨租户/角色 ACL、目录含 pending/error、编辑生成版本与重新生成概览及删除清理对象、连接器路径同样落对象存储、key 构建与非法 scheme 拒绝）；
  `backend/tests/test_pdf_local_fallback.py`（5 个：未配置 Token 走本地 pypdf、MinerU 失败回退本地、双失败保留 MinerU 错误、reparse 恢复且越权 403、页码分桶概览）；`test_knowledge_base_v1.py`、`test_knowledge_base_api_e2e.py` 回归通过。
- 前端：`frontend/__tests__/integration/components/KnowledgeBase.test.ts`（4 个：目录树、打开详情含概览与引用及按钮、文本/版本视图、上传 FormData）、`frontend/__tests__/unit/EvaluationDashboard.ask.test.ts`（2 个：提问携带身份头与选项、渲染回答与引用）。
- 验证过：10 页英文锂电论文 PDF 在无 `MINERU_TOKEN` 环境上传后解析失败（MinerU 401），点击「重新解析」后恢复为 `ready`（10 个分块、约 4.9 万字正文、5 个按页范围划分的概览小节、10 条结论出处），`/download` 返回完整原始文件（约 3.6MB）。
- 未验证：真实阿里云 OSS 读写（仅本地目录后端有端到端测试，OSS 后端没有自动化测试覆盖）；扫描版 PDF 的 OCR（需要真实 `MINERU_TOKEN`）。
