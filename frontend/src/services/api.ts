// API 服务层 - 与后端 API 交互

const API_BASE = ''

// ========== 会话与当前空间（阶段 3：团队工作空间/SSO） ==========
// 令牌由 SSO 回调（/api/auth/feishu|oidc/callback）通过 URL ?token= 下发后写入 localStorage；
// 当前空间由空间切换器写入；新任务自动携带当前空间标识，后端按成员关系与权限校验。

const TOKEN_KEY = 'vibe-blog-token'
const WORKSPACE_KEY = 'vibe-blog-workspace'

export function getAuthToken(): string {
  try {
    return localStorage.getItem(TOKEN_KEY) || ''
  } catch {
    return ''
  }
}

export function setAuthToken(token: string): void {
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token)
    else localStorage.removeItem(TOKEN_KEY)
  } catch {
    // ignore storage errors
  }
}

export function getCurrentWorkspaceId(): string {
  try {
    return localStorage.getItem(WORKSPACE_KEY) || ''
  } catch {
    return ''
  }
}

export function setCurrentWorkspaceId(workspaceId: string): void {
  try {
    if (workspaceId) localStorage.setItem(WORKSPACE_KEY, workspaceId)
    else localStorage.removeItem(WORKSPACE_KEY)
  } catch {
    // ignore storage errors
  }
}

export function authHeaders(extra: Record<string, string> = {}): Record<string, string> {
  const headers: Record<string, string> = { ...extra }
  const token = getAuthToken()
  if (token) headers.Authorization = `Bearer ${token}`
  return headers
}

// ========== 博客相关 API ==========

export interface BlogGenerateParams {
  topic: string
  article_type?: string
  target_length?: string
  target_audience?: string
  audience_adaptation?: string
  document_ids?: string[]
  image_style?: string
  generate_cover_video?: boolean
  video_aspect_ratio?: string
  deep_thinking?: boolean
  background_investigation?: boolean
  interactive?: boolean
  workspace_id?: string
  custom_config?: {
    sections_count?: number
    images_count?: number
    code_blocks_count?: number
    target_word_count?: number
  }
}

export interface HistoryRecord {
  id: string
  topic: string
  content_type: string
  created_at: string
  cover_image?: string
  cover_video?: string
  sections_count?: number
  images_count?: number
  code_blocks_count?: number
  review_score?: number
  publish_platforms?: string | Record<string, any>
  published_articles?: Array<{
    id?: string
    platform: string
    platform_name?: string
    title?: string
    url?: string
    success?: boolean
    published_at?: string
  }>
  book_id?: string
  book_title?: string
  xhs_image_urls?: string
  xhs_hashtags?: string
  xhs_copy_text?: string
}

export interface HistoryResponse {
  success: boolean
  records: HistoryRecord[]
  total: number
  page: number
  page_size: number
  total_pages: number
}

// 创建博客生成任务（自动携带当前空间标识与认证令牌；显式 params.workspace_id 优先）
export async function createBlogTask(params: BlogGenerateParams): Promise<{ success: boolean; task_id?: string; error?: string }> {
  const body: BlogGenerateParams = { ...params }
  const workspaceId = body.workspace_id || getCurrentWorkspaceId()
  if (workspaceId) body.workspace_id = workspaceId
  const response = await fetch(`${API_BASE}/api/blog/generate`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(body)
  })
  return response.json()
}

// 优化主题（Prompt 增强）
export async function enhanceTopic(topic: string): Promise<{ success: boolean; enhanced_topic?: string; error?: string }> {
  const response = await fetch(`${API_BASE}/api/blog/enhance-topic`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ topic })
  })
  return response.json()
}

export async function polishSelectedText(
  selectedText: string,
  instruction: string,
  signal?: AbortSignal
): Promise<{ success: boolean; polished_text?: string; error?: string }> {
  const response = await fetch(`${API_BASE}/api/blog/polish-selection`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    signal,
    body: JSON.stringify({
      selected_text: selectedText,
      instruction,
    })
  })
  return response.json()
}

export async function updateBlogContent(
  blogId: string,
  markdown: string,
  savedPath?: string
): Promise<{ success: boolean; file_updated?: boolean; error?: string }> {
  const response = await fetch(`${API_BASE}/api/blog/${blogId}/content`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      markdown,
      saved_path: savedPath,
    })
  })
  return response.json()
}

// 恢复中断的任务（101.113 LangGraph interrupt 方案）
export async function resumeTask(taskId: string, action: 'accept' | 'edit' = 'accept', outline?: any): Promise<{ success: boolean; error?: string }> {
  const response = await fetch(`${API_BASE}/api/tasks/${taskId}/resume`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action, outline })
  })
  return response.json()
}

// 确认大纲（兼容旧接口，内部调用 resumeTask）
export async function confirmOutline(taskId: string, action: 'accept' | 'edit' = 'accept', outline?: any): Promise<{ success: boolean; error?: string }> {
  return resumeTask(taskId, action, outline)
}

// 评估文章质量
export async function evaluateArticle(blogId: string): Promise<{ success: boolean; evaluation?: any; error?: string }> {
  const response = await fetch(`${API_BASE}/api/blog/${blogId}/evaluate`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
  })
  return response.json()
}

// 创建 Mini 博客生成任务
export async function createMiniBlogTask(params: BlogGenerateParams): Promise<{ success: boolean; task_id?: string; error?: string }> {
  const body: BlogGenerateParams = { ...params }
  const workspaceId = body.workspace_id || getCurrentWorkspaceId()
  if (workspaceId) body.workspace_id = workspaceId
  const response = await fetch(`${API_BASE}/api/blog/generate/mini`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(body)
  })
  return response.json()
}

// 创建科普绘本生成任务
export async function createStorybookTask(params: {
  content: string
  page_count: number
  target_audience: string
  style: string
  generate_images: boolean
}): Promise<{ success: boolean; task_id?: string; error?: string }> {
  const response = await fetch(`${API_BASE}/api/generate`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(params)
  })
  return response.json()
}

// 取消任务
export async function cancelTask(taskId: string): Promise<{ success: boolean; error?: string }> {
  const response = await fetch(`${API_BASE}/api/tasks/${taskId}/cancel`, {
    method: 'POST',
    headers: authHeaders()
  })
  return response.json()
}

// 创建 SSE 连接（阶段 3：EventSource 无法自定义头 → 令牌走 ?token=；lastEventId 用于断线续传）
export function createTaskStream(taskId: string, lastEventId = ''): EventSource {
  const query = new URLSearchParams()
  const token = getAuthToken()
  if (token) query.set('token', token)
  if (lastEventId) query.set('last_id', lastEventId)
  const suffix = query.toString() ? `?${query.toString()}` : ''
  return new EventSource(`${API_BASE}/api/tasks/${taskId}/stream${suffix}`)
}

// 任务时间线（阶段 3 工作台刷新/重连恢复）：业务状态 + 事件序列 + 审批记录 + 大纲 + 权限
export interface TaskTimelineEvent {
  event_id: string
  type: string
  seq: number
  data: Record<string, any>
  ts?: string
  status?: string
}

export interface TaskTimeline {
  success: boolean
  task_id: string
  status: string
  engine?: string
  workspace_id?: string
  result_ref?: string
  progress?: number | null
  current_stage?: string | null
  error?: string
  pending_approval_round?: number
  approval_round?: number
  awaiting_approval?: boolean
  outline?: { title?: string; sections?: any[]; sections_titles?: string[] } | null
  events?: TaskTimelineEvent[]
  approvals?: Array<{ round: number; request_id: string; action: string; actor: string; delivered: number; created_at: string }>
  last_seq?: number
  permissions?: string[]
  error_message?: string
}

export async function getTaskTimeline(taskId: string): Promise<TaskTimeline> {
  const response = await fetch(`${API_BASE}/api/tasks/${taskId}/timeline`, { headers: authHeaders() })
  return response.json()
}

// 确认/修改大纲（阶段 3：携带当前待审批轮次，避免陈旧页面对已变更的轮次重复审批）
export async function resumeTaskWithRound(
  taskId: string,
  action: 'accept' | 'edit',
  outline?: any,
  round?: number
): Promise<{ success: boolean; error?: string; duplicate?: boolean; delivered?: boolean; message?: string }> {
  const body: Record<string, any> = { action, outline }
  if (round !== undefined && round !== null) body.round = round
  const response = await fetch(`${API_BASE}/api/tasks/${taskId}/resume`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(body)
  })
  return response.json()
}

// ========== 认证 / SSO（阶段 3，方案 §9.1） ==========

export interface CurrentUser {
  user_id: string
  display_name: string
  roles: string[]
  tenant_id?: string
  workspace_id?: string
  is_admin: boolean
  authenticated: boolean
  sso?: boolean
}

export async function getAuthMe(): Promise<{ success: boolean; user?: CurrentUser; error?: string }> {
  const response = await fetch(`${API_BASE}/api/auth/me`, { headers: authHeaders() })
  if (!response.ok) return { success: false, error: `HTTP ${response.status}` }
  return response.json()
}

// 飞书 / 通用 OIDC 登录入口地址（浏览器整页跳转）
export function ssoAuthorizeUrl(provider: 'feishu' | 'oidc', redirect?: string): string {
  const query = new URLSearchParams()
  if (redirect) query.set('redirect', redirect)
  const suffix = query.toString() ? `?${query.toString()}` : ''
  return `${API_BASE}/api/auth/${provider}/authorize${suffix}`
}

// ========== 工作空间（阶段 3，方案 §9.1/§9.2） ==========

export interface Workspace {
  id: string
  name: string
  description?: string
  kind?: string
  tenant_id?: string
  feishu_department_id?: string
  member_role?: string
  permissions?: string[]
}

export interface WorkspaceMember {
  workspace_id: string
  user_id: string
  role: string
  source?: string
  status?: string
  synced_at?: string
}

export async function listWorkspaces(): Promise<{ success: boolean; workspaces?: Workspace[]; current?: string; error?: string }> {
  const response = await fetch(`${API_BASE}/api/workspaces`, { headers: authHeaders() })
  return response.json()
}

export async function createWorkspace(data: { name: string; description?: string; kind?: string }): Promise<{ success: boolean; workspace?: Workspace; error?: string }> {
  const response = await fetch(`${API_BASE}/api/workspaces`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(data)
  })
  return response.json()
}

export async function ensurePersonalWorkspace(): Promise<{ success: boolean; workspace?: Workspace; error?: string }> {
  const response = await fetch(`${API_BASE}/api/workspaces/personal/ensure`, { method: 'POST', headers: authHeaders() })
  return response.json()
}

export async function getWorkspace(workspaceId: string): Promise<{ success: boolean; workspace?: Workspace; permissions?: string[]; error?: string }> {
  const response = await fetch(`${API_BASE}/api/workspaces/${encodeURIComponent(workspaceId)}`, { headers: authHeaders() })
  return response.json()
}

export async function listWorkspaceMembers(workspaceId: string): Promise<{ success: boolean; members?: WorkspaceMember[]; error?: string }> {
  const response = await fetch(`${API_BASE}/api/workspaces/${encodeURIComponent(workspaceId)}/members`, { headers: authHeaders() })
  return response.json()
}

export async function upsertWorkspaceMember(workspaceId: string, userId: string, role: string): Promise<{ success: boolean; error?: string }> {
  const response = await fetch(`${API_BASE}/api/workspaces/${encodeURIComponent(workspaceId)}/members`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ user_id: userId, role })
  })
  return response.json()
}

export async function removeWorkspaceMember(workspaceId: string, userId: string): Promise<{ success: boolean; error?: string }> {
  const response = await fetch(`${API_BASE}/api/workspaces/${encodeURIComponent(workspaceId)}/members/${encodeURIComponent(userId)}`, {
    method: 'DELETE',
    headers: authHeaders()
  })
  return response.json()
}

export interface WorkspaceTaskItem {
  task_id: string
  name?: string
  workflow_id?: string
  engine?: string
  owner_id?: string
  status?: string
  progress?: number
  current_stage?: string
  pending_approval_round?: number
  created_at?: string
  updated_at?: string
  settlement?: { status?: string; result_ref?: string; settled_at?: string } | null
}

export async function listWorkspaceTasks(workspaceId: string, params: { status?: string; engine?: string; keyword?: string; page?: number; page_size?: number } = {}): Promise<{ success: boolean; items?: WorkspaceTaskItem[]; total?: number; page?: number; pages?: number; error?: string }> {
  const query = new URLSearchParams()
  if (params.status) query.set('status', params.status)
  if (params.engine) query.set('engine', params.engine)
  if (params.keyword) query.set('keyword', params.keyword)
  if (params.page) query.set('page', String(params.page))
  if (params.page_size) query.set('page_size', String(params.page_size))
  const suffix = query.toString() ? `?${query.toString()}` : ''
  const response = await fetch(`${API_BASE}/api/workspaces/${encodeURIComponent(workspaceId)}/tasks${suffix}`, { headers: authHeaders() })
  return response.json()
}

export interface WorkspaceApprovalItem {
  task_id: string
  name?: string
  workflow_id?: string
  owner_id?: string
  pending_approval_round?: number
  status?: string
  progress?: number
  current_stage?: string
  created_at?: string
  updated_at?: string
}

export async function listWorkspaceApprovals(workspaceId: string): Promise<{ success: boolean; items?: WorkspaceApprovalItem[]; total?: number; can_approve?: boolean; error?: string }> {
  const response = await fetch(`${API_BASE}/api/workspaces/${encodeURIComponent(workspaceId)}/approvals`, { headers: authHeaders() })
  return response.json()
}

export interface WorkspaceUsageSummary {
  tasks: number
  terminal_by_status: Record<string, number>
  members: number
  llm_calls: number
  cost_usd: number
  degraded_llm_calls: number
  by_owner: Record<string, { calls: number; cost_usd: number; degraded: number }>
}

export async function getWorkspaceUsage(workspaceId: string): Promise<{ success: boolean; summary?: WorkspaceUsageSummary; error?: string }> {
  const response = await fetch(`${API_BASE}/api/workspaces/${encodeURIComponent(workspaceId)}/usage`, { headers: authHeaders() })
  return response.json()
}

export async function syncFeishuOrg(tenantKey = ''): Promise<{ success: boolean; stats?: Record<string, any>; error?: string }> {
  const response = await fetch(`${API_BASE}/api/workspaces/feishu/sync`, {
    method: 'POST',
    headers: authHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ tenant_key: tenantKey })
  })
  return response.json()
}

// 获取历史记录
export async function getHistory(params: {
  page?: number
  page_size?: number
  content_type?: string
}): Promise<HistoryResponse> {
  const query = new URLSearchParams()
  if (params.page) query.set('page', params.page.toString())
  if (params.page_size) query.set('page_size', params.page_size.toString())
  if (params.content_type && params.content_type !== 'all') query.set('content_type', params.content_type)
  
  const response = await fetch(`${API_BASE}/api/history?${query}`)
  return response.json()
}

// 获取单条历史记录
export async function getHistoryRecord(id: string): Promise<{ success: boolean; record?: HistoryRecord; error?: string }> {
  const response = await fetch(`${API_BASE}/api/history/${id}`)
  return response.json()
}

// 删除历史记录
export async function deleteHistory(id: string): Promise<{ success: boolean; error?: string }> {
  const response = await fetch(`${API_BASE}/api/history/${id}`, {
    method: 'DELETE'
  })
  return response.json()
}

// ========== 文档上传 API ==========

export interface UploadResponse {
  success: boolean
  document_id?: string
  filename?: string
  status?: string
  error?: string
}

export interface DocumentStatus {
  success: boolean
  status?: string
  markdown_length?: number
  error_message?: string
}

// 上传知识文档
export async function uploadDocument(file: File): Promise<UploadResponse> {
  const formData = new FormData()
  formData.append('file', file)
  
  const response = await fetch(`${API_BASE}/api/blog/upload`, {
    method: 'POST',
    body: formData
  })
  return response.json()
}

// 获取文档解析状态
export async function getDocumentStatus(docId: string): Promise<DocumentStatus> {
  const response = await fetch(`${API_BASE}/api/blog/upload/${docId}/status`)
  return response.json()
}

// ========== 配置 API ==========

export interface FrontendConfig {
  features: {
    reviewer?: boolean
    xhs_tab?: boolean
    cover_video?: boolean
  }
  image_styles?: Array<{ value: string; label: string }>
}

// 获取前端配置
export async function getFrontendConfig(): Promise<{ success: boolean; config?: FrontendConfig }> {
  const response = await fetch(`${API_BASE}/api/config`)
  return response.json()
}

// 获取配图风格列表
export async function getImageStyles(): Promise<{ success: boolean; styles?: Array<{ value: string; label: string }> }> {
  const response = await fetch(`${API_BASE}/api/image-styles`)
  return response.json()
}

// ========== 书籍 API ==========

export interface Book {
  id: string
  title: string
  description?: string
  cover_image?: string
  chapters_count?: number
  articles_count?: number
  theme?: string
}

// 获取书籍列表
export async function getBooks(): Promise<{ success: boolean; books?: Book[] }> {
  const response = await fetch(`${API_BASE}/api/books`)
  return response.json()
}

// 扫描聚合书籍
export async function regenerateBooks(): Promise<{ success: boolean; error?: string }> {
  const response = await fetch(`${API_BASE}/api/books/regenerate`, {
    method: 'POST'
  })
  return response.json()
}

// 获取书籍详情
export async function getBook(bookId: string): Promise<{ success: boolean; book?: Book; chapters?: any[] }> {
  const response = await fetch(`${API_BASE}/api/books/${bookId}`)
  return response.json()
}

// 获取章节内容
export async function getChapterContent(bookId: string, chapterPath: string): Promise<{ success: boolean; content?: string }> {
  const response = await fetch(`${API_BASE}/api/books/${bookId}/chapters/${encodeURIComponent(chapterPath)}`)
  return response.json()
}

// ========== 小红书 API ==========

export interface XhsGenerateParams {
  topic: string
  count: number
  style: string
  generate_video: boolean
}

// 创建小红书生成任务
export async function createXhsTask(params: XhsGenerateParams): Promise<{ success: boolean; task_id?: string; error?: string }> {
  const response = await fetch(`${API_BASE}/api/xhs/generate`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(params)
  })
  return response.json()
}

// 创建小红书 SSE 连接
export function createXhsStream(taskId: string): EventSource {
  return new EventSource(`${API_BASE}/api/xhs/stream/${taskId}`)
}

// 取消小红书任务
export async function cancelXhsTask(taskId: string): Promise<{ success: boolean }> {
  const response = await fetch(`${API_BASE}/api/xhs/tasks/${taskId}/cancel`, {
    method: 'POST'
  })
  return response.json()
}

// 发布到小红书
export async function publishToXhs(params: {
  cookies: any[]
  title: string
  content: string
  tags: string[]
  images: string[]
}): Promise<{ success: boolean; url?: string; message?: string; error?: string }> {
  const response = await fetch(`${API_BASE}/api/xhs/publish`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(params)
  })
  return response.json()
}

// 生成讲解视频
export async function generateExplanationVideo(params: {
  images: string[]
  scripts: string[]
  style: string
  target_duration: number
  video_model: string
}): Promise<{ success: boolean; video_url?: string; error?: string }> {
  const response = await fetch(`${API_BASE}/api/xhs/explanation-video`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(params)
  })
  return response.json()
}

// ========== 教程评估 API ==========

export interface ReviewerParams {
  git_url: string
  enable_search?: boolean
}

// 创建评估任务
export async function createReviewTask(params: ReviewerParams): Promise<{ success: boolean; task_id?: string; error?: string }> {
  const response = await fetch(`${API_BASE}/api/reviewer/evaluate`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(params)
  })
  return response.json()
}

// 创建评估 SSE 连接
export function createReviewStream(taskId: string): EventSource {
  return new EventSource(`${API_BASE}/api/reviewer/stream/${taskId}`)
}

// 获取评估列表
export async function getReviewList(): Promise<{ success: boolean; reviews?: any[] }> {
  const response = await fetch(`${API_BASE}/api/reviewer/list`)
  return response.json()
}

// 获取评估详情
export async function getReviewDetail(reviewId: string): Promise<{ success: boolean; review?: any }> {
  const response = await fetch(`${API_BASE}/api/reviewer/${reviewId}`)
  return response.json()
}

// ========== 企业工作流平台 API ==========

export interface WorkflowTemplate {
  id: string
  name: string
  display_name?: string
  description: string
  steps: string[]
  generation_step?: string
  review_required: boolean
}

export interface WorkflowQualityCheck {
  template_id?: string
  status: 'passed' | 'needs_revision' | 'skipped' | string
  skipped?: boolean
  checks?: Array<{ name: string; passed: boolean; detail: string }>
  issues?: string[]
  issue_count?: number
  checked_at?: string
}

export interface WorkflowRun {
  id: string
  template_id: string
  template_name: string
  name: string
  status: string
  current_step: string
  progress: number
  created_at: string
  updated_at: string
  steps: Array<{ name: string; status: string }>
  input: Record<string, unknown> & { draft?: string; quality_check?: WorkflowQualityCheck | null }
  approval?: { action: string; comment?: string; actor?: string; at?: string } | null
}

export async function getWorkflowTemplates(): Promise<{ success: boolean; templates: WorkflowTemplate[] }> {
  const response = await fetch(`${API_BASE}/api/workflows/templates`)
  return response.json()
}

export async function getWorkflowRuns(): Promise<{ success: boolean; runs: WorkflowRun[] }> {
  const response = await fetch(`${API_BASE}/api/workflows/runs`)
  return response.json()
}

export async function createWorkflowRun(params: {
  template_id: string
  name?: string
  input?: Record<string, unknown>
}): Promise<{ success: boolean; run?: WorkflowRun; error?: string }> {
  const response = await fetch(`${API_BASE}/api/workflows/runs`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(params)
  })
  return response.json()
}

export async function reviewWorkflowRun(
  runId: string,
  action: 'approve' | 'revise' | 'reject',
  comment = ''
): Promise<{ success: boolean; run?: WorkflowRun; error?: string }> {
  const response = await fetch(`${API_BASE}/api/workflows/runs/${runId}/approval`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action, comment })
  })
  return response.json()
}

export async function cancelWorkflowRun(runId: string): Promise<{ success: boolean; run?: WorkflowRun; error?: string }> {
  const response = await fetch(`${API_BASE}/api/workflows/runs/${runId}/cancel`, { method: 'POST' })
  return response.json()
}

export interface ConnectorDescriptor {
  id: string
  name: string
  kind: string
  status: string
  capabilities: string[]
  description: string
}

export interface ConnectorSyncJob {
  id: string
  connector_id: string
  status: 'queued' | 'running' | 'completed' | 'failed'
  progress: number
  attempt_count: number
  created_at: string
  updated_at: string
  error_message?: string
  result?: Record<string, unknown>
}

export async function getConnectors(): Promise<{ success: boolean; connectors: ConnectorDescriptor[] }> {
  const response = await fetch(`${API_BASE}/api/connectors`)
  return response.json()
}

export async function syncConnector(connectorId: string, payload: { directory?: string; document_id?: string; async?: boolean } = {}): Promise<{ success: boolean; result?: any; job?: ConnectorSyncJob; error?: string; status?: string }> {
  const response = await fetch(`${API_BASE}/api/connectors/${connectorId}/sync`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload)
  })
  return response.json()
}

export async function getConnectorSyncJobs(): Promise<{ success: boolean; jobs: ConnectorSyncJob[] }> {
  const response = await fetch(`${API_BASE}/api/connectors/jobs`)
  return response.json()
}

export async function retryConnectorSyncJob(jobId: string): Promise<{ success: boolean; job?: ConnectorSyncJob; error?: string }> {
  const response = await fetch(`${API_BASE}/api/connectors/jobs/${jobId}/retry`, { method: 'POST' })
  return response.json()
}
