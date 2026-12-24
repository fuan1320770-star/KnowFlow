<template>
  <div class="knowledge-page">
    <AppNavbar :app-config="{ title: '知识库' }" />
    <div class="kb-shell">
      <!-- 左侧：知识库目录 -->
      <aside class="kb-catalog" aria-label="知识库目录">
        <div class="catalog-head">
          <div class="catalog-title">
            <span>知识库目录</span>
            <button class="icon-btn" title="刷新目录" aria-label="刷新目录" @click="refreshAll"><RefreshCw :size="15" :class="{ spin: loading }" /></button>
          </div>
          <button class="link-btn" @click="openUpload"><Upload :size="13" /> 上传文档</button>
        </div>

        <div class="identity">
          <div class="identity-row">
            <label>租户<input v-model="identity.tenantId" aria-label="租户" /></label>
            <label>用户<input v-model="identity.userId" aria-label="用户" /></label>
          </div>
          <div class="identity-row">
            <label>角色<input v-model="identity.roleIds" placeholder="hr, engineering" aria-label="角色" /></label>
            <label>用户组<input v-model="identity.groupIds" placeholder="platform-team" aria-label="用户组" /></label>
          </div>
        </div>

        <button class="catalog-all" :class="{ active: selected === '' && !activeCategory }" @click="selectAll">
          <Files :size="15" /><span>全部文档</span><em>{{ documents.length }}</em>
        </button>

        <div class="catalog-section-head">
          <span>知识分类</span>
          <small>{{ categoryTree.length }}</small>
        </div>
        <ul class="catalog-tree">
          <li v-for="group in categoryTree" :key="group.name">
            <div class="tree-folder" :class="{ active: activeCategory === group.name && !openDocId }" @click="selectCategory(group.name)">
              <button class="tree-caret" :aria-label="expanded[group.name] ? '收起' : '展开'" @click.stop="toggleFolder(group.name)">
                <ChevronDown v-if="expanded[group.name]" :size="14" /><ChevronRight v-else :size="14" />
              </button>
              <FolderOpen v-if="expanded[group.name]" :size="15" class="folder-icon" /><Folder v-else :size="15" class="folder-icon" />
              <span class="tree-name">{{ group.name }}</span>
              <em>{{ group.docs.length }}</em>
            </div>
            <ul v-if="expanded[group.name]" class="tree-docs">
              <li v-for="doc in group.docs" :key="doc.id">
                <button class="tree-doc" :class="{ active: openDocId === doc.id }" @click="openDocument(doc.id)">
                  <span class="doc-icon" :class="docKind(doc)">{{ docKindLabel(doc) }}</span>
                  <span class="doc-text">
                    <span class="doc-title" :title="doc.filename">{{ doc.filename }}</span>
                    <span class="doc-meta">{{ doc.id }} · {{ shortDate(doc.created_at) }}</span>
                  </span>
                  <span v-if="doc.status !== 'ready'" class="status-dot" :class="doc.status" :title="statusLabel(doc.status)" />
                </button>
              </li>
            </ul>
          </li>
          <li v-if="!documents.length && !loading" class="tree-empty">
            <p>{{ hasFilters ? '当前身份没有可访问的文档' : '还没有文档，点击上方「上传文档」开始' }}</p>
            <button class="btn primary sm" @click="openUpload"><Upload :size="13" /> 上传文档</button>
          </li>
        </ul>
      </aside>

      <!-- 右侧：文档详情 / 上传 -->
      <main class="kb-main">
        <div v-if="uploadOpen" class="upload-panel">
          <header class="panel-head">
            <h2>上传文档</h2>
            <button class="icon-btn" aria-label="关闭上传" @click="uploadOpen = false"><X :size="16" /></button>
          </header>
          <p class="panel-sub">文件会先写入对象存储（按租户 / 归属人 / 文档 ID 隔离，附带权限元数据），知识库再从对象存储读取并解析、分块、索引与生成概览。</p>
          <div
            class="dropzone"
            :class="{ dragging }"
            @dragover.prevent="dragging = true"
            @dragleave.prevent="dragging = false"
            @drop.prevent="onDrop"
            @click="fileInput?.click()"
          >
            <UploadCloud :size="28" />
            <p v-if="!file"><b>点击选择或拖拽文件到这里</b><span>支持 PDF、DOCX、PPTX、MD、TXT</span></p>
            <p v-else><b>{{ file.name }}</b><span>{{ formatFileSize(file.size) }}</span></p>
            <input ref="fileInput" type="file" accept=".pdf,.docx,.pptx,.md,.markdown,.txt" hidden @change="selectFile" />
          </div>
          <div class="form-grid">
            <label>知识分类<input v-model="form.category" list="kb-categories" placeholder="例如：安全资料" /></label>
            <datalist id="kb-categories"><option v-for="c in existingCategories" :key="c" :value="c" /></datalist>
            <label>可见范围
              <select v-model="form.visibility">
                <option value="tenant">租户可见</option>
                <option value="restricted">受限（按用户/角色/用户组）</option>
                <option value="private">仅自己可见</option>
              </select>
            </label>
            <label>授权角色<input v-model="form.allowed_role_ids" placeholder="restricted 时生效，逗号分隔" :disabled="form.visibility !== 'restricted'" /></label>
            <label>授权用户组<input v-model="form.allowed_group_ids" placeholder="restricted 时生效，逗号分隔" :disabled="form.visibility !== 'restricted'" /></label>
          </div>
          <p v-if="message" class="message" :class="{ error: messageIsError }">{{ message }}</p>
          <div class="panel-actions">
            <button class="btn primary" :disabled="!file || uploading" @click="upload">{{ uploading ? '上传中...' : '上传并写入对象存储' }}</button>
            <button class="btn" @click="uploadOpen = false">取消</button>
            <span class="storage-hint"><HardDrive :size="13" /> 对象存储：{{ storageBackend }}</span>
          </div>
        </div>

        <div v-else-if="detail" class="doc-detail">
          <header class="detail-head">
            <div class="detail-title-row">
              <span class="detail-doc-icon" :class="docKind(detail.document)">{{ docKindLabel(detail.document) }}</span>
              <div class="detail-title-text">
                <h1 :title="detail.document.filename">{{ detail.document.filename }}</h1>
                <p class="detail-meta">
                  <span>{{ formatFileSize(detail.document.file_size || 0) }}</span>
                  <span>{{ relativeTime(detail.document.created_at || detail.document.updated_at) }}</span>
                  <span>{{ detail.chunks_count }} 个切片</span>
                  <span>v{{ detail.document.version || 1 }}</span>
                  <span class="meta-tag">{{ docKindLabel(detail.document) }}</span>
                  <span class="meta-tag">{{ visibilityLabel(detail.document.visibility) }}</span>
                  <span v-if="detail.document.category" class="meta-tag category">{{ detail.document.category }}</span>
                </p>
              </div>
              <div class="detail-actions">
                <button class="btn sm" :class="{ active: mode === 'preview' }" @click="setMode('preview')"><FileText :size="14" /> 预览</button>
                <button class="btn sm" :class="{ active: mode === 'text' }" @click="showChunks"><AlignLeft :size="14" /> 文本</button>
                <button class="btn sm" @click="downloadDoc"><Download :size="14" /> 下载</button>
                <button class="btn sm" :class="{ active: mode === 'edit' }" :disabled="detail.document.status !== 'ready'" @click="startEdit"><Pencil :size="14" /> 在线编辑</button>
                <button class="btn sm" @click="showVersionsList"><History :size="14" /> 版本历史</button>
                <button class="btn sm" @click="moveCategory"><FolderInput :size="14" /> 移动到分类</button>
                <button class="btn sm danger" @click="removeDoc"><Trash2 :size="14" /> 删除</button>
              </div>
            </div>
            <p v-if="detail.document.status === 'error'" class="error-banner">
              <AlertTriangle :size="15" /> 解析失败：{{ detail.document.error_message || '未知错误' }}
              <button class="btn sm" :disabled="reparsing" @click="reparseDoc"><RefreshCw :size="13" :class="{ spin: reparsing }" /> {{ reparsing ? '重新解析中...' : '重新解析' }}</button>
            </p>
            <p v-else-if="detail.document.status !== 'ready'" class="progress-banner">
              <Loader :size="15" class="spin" /> {{ statusLabel(detail.document.status) }}，解析完成后会自动刷新。
            </p>
          </header>

          <div v-if="errorMsg" class="notice error">{{ errorMsg }}</div>

          <!-- 预览 / 编辑 -->
          <div v-if="mode === 'preview' || mode === 'edit'" class="detail-body two-col">
            <div class="detail-main">
              <template v-if="mode === 'preview'">
                <div v-if="detail.document.status !== 'ready'" class="placeholder">
                  <FileText :size="28" />
                  <p>{{ detail.document.status === 'error' ? '文档解析失败，暂无正文' : '文档正在解析，稍后即可预览' }}</p>
                </div>
                <div v-else class="markdown-body" v-html="renderedMarkdown" />
              </template>
              <template v-else>
                <div class="edit-bar">
                  <input v-model="editFilename" class="edit-filename" aria-label="文件名" />
                  <span class="edit-hint">保存后会生成新版本并重建分块与索引</span>
                  <button class="btn primary sm" :disabled="saving || !editMarkdown.trim()" @click="saveEdit">{{ saving ? '保存中...' : '保存新版本' }}</button>
                  <button class="btn sm" :disabled="saving" @click="cancelEdit">取消</button>
                </div>
                <textarea v-model="editMarkdown" class="edit-textarea" spellcheck="false" aria-label="Markdown 正文" />
              </template>
            </div>

            <aside class="detail-side">
              <div class="ai-card">
                <div class="ai-head">
                  <span class="ai-title"><Sparkles :size="15" /> AI 概览</span>
                  <span class="ai-badge">{{ detail.overview?.generated_by === 'llm' ? '模型生成' : '自动生成' }}</span>
                  <button class="link-btn" :disabled="regenerating" @click="regenerateOverview">
                    <RefreshCw :size="12" :class="{ spin: regenerating }" /> {{ regenerating ? '生成中...' : '重新生成概览' }}
                  </button>
                </div>
                <p v-if="detail.overview?.headline" class="ai-headline">{{ detail.overview.headline }}</p>
                <div v-if="detail.overview?.sections?.length" class="ai-sections">
                  <section v-for="(sec, idx) in detail.overview.sections" :key="idx">
                    <h4>{{ sec.title }}</h4>
                    <ul>
                      <li v-for="(point, pIdx) in sec.points" :key="pIdx">{{ point }}</li>
                    </ul>
                  </section>
                </div>
                <p v-else class="ai-empty">{{ detail.document.status === 'ready' ? '暂无概览，点击「重新生成概览」' : '解析完成后自动生成概览' }}</p>
              </div>

              <div class="sources-card">
                <h3>结论出处 <small>（共 {{ detail.citations.length }} 条）</small></h3>
                <ol class="sources-list">
                  <li v-for="cite in detail.citations" :key="cite.chunk_id || cite.index">
                    <span class="source-idx">#{{ cite.index }}</span>
                    <div class="source-body">
                      <p class="source-excerpt">{{ cite.excerpt }}</p>
                      <p class="source-meta">
                        <span>本文档 · 第 {{ cite.paragraph }} 段</span>
                        <span v-if="cite.title"> · {{ cite.title }}</span>
                        <span class="source-sim">相似度 {{ cite.similarity.toFixed(2) }}</span>
                      </p>
                    </div>
                  </li>
                  <li v-if="!detail.citations.length" class="source-empty">暂无出处（文档尚未解析完成）</li>
                </ol>
              </div>
            </aside>
          </div>

          <!-- 文本视图：分块 -->
          <div v-else-if="mode === 'text'" class="detail-body">
            <div v-if="chunksLoading" class="placeholder"><Loader :size="22" class="spin" /><p>加载分块...</p></div>
            <div v-else-if="!chunks.length" class="placeholder"><AlignLeft :size="28" /><p>暂无分块（文档尚未解析完成）</p></div>
            <article v-for="chunk in chunks" :key="chunk.id" class="chunk-card">
              <header>
                <span class="chunk-idx">#{{ chunk.index + 1 }}</span>
                <b>{{ chunk.title || '未命名分块' }}</b>
                <small>{{ chunk.chunk_type }}</small>
              </header>
              <p>{{ chunk.content }}</p>
            </article>
          </div>

          <!-- 版本历史 -->
          <div v-else-if="mode === 'versions'" class="detail-body">
            <div v-if="!detail.versions.length" class="placeholder"><History :size="28" /><p>暂无历史版本（在线编辑保存后会生成版本快照）</p></div>
            <table v-else class="versions-table">
              <thead><tr><th>版本</th><th>文件名</th><th>字数</th><th>修改人</th><th>时间</th><th /></tr></thead>
              <tbody>
                <tr v-for="ver in detail.versions" :key="ver.id">
                  <td>v{{ ver.version }}</td>
                  <td>{{ ver.filename }}</td>
                  <td>{{ ver.markdown_length ?? '-' }}</td>
                  <td>{{ ver.created_by || '-' }}</td>
                  <td>{{ shortDate(ver.created_at) }}</td>
                  <td><button class="link-btn" @click="viewVersion(ver.version)">查看</button></td>
                </tr>
              </tbody>
            </table>
          </div>

          <!-- 版本对比视图 -->
          <div v-else-if="mode === 'version'" class="detail-body">
            <div class="edit-bar">
              <span class="edit-hint">历史版本 v{{ viewingVersion?.version }} · {{ viewingVersion?.filename }}</span>
              <button class="btn sm" @click="mode = 'preview'">返回当前版本</button>
            </div>
            <div class="version-view markdown-body" v-html="renderedVersion" />
          </div>
        </div>

        <div v-else class="empty-state">
          <div class="empty-card">
            <div class="empty-icon"><Database :size="26" /></div>
            <h2>{{ loading ? '正在加载知识库...' : '知识库是空的' }}</h2>
            <p>上传文档或同步数据源后，原始文件会先落入对象存储，再由知识库解析、分块并生成 AI 概览。</p>
            <div class="empty-actions">
              <button class="btn primary" @click="openUpload"><Upload :size="15" /> 上传文档</button>
              <router-link to="/connectors" class="btn"><Cable :size="15" /> 配置数据源</router-link>
            </div>
          </div>
        </div>
      </main>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { marked } from 'marked'
import {
  AlertTriangle, AlignLeft, Cable, ChevronDown, ChevronRight, Database, Download, FileText,
  Files, Folder, FolderInput, FolderOpen, HardDrive, History, Loader, Pencil, RefreshCw,
  Sparkles, Trash2, Upload, UploadCloud, X,
} from 'lucide-vue-next'
import AppNavbar from '../components/home/AppNavbar.vue'
import { formatFileSize } from '../utils/helpers'

interface KbDocument {
  id: string
  filename: string
  file_size?: number
  file_type?: string
  status: string
  category?: string
  version?: number
  visibility?: string
  created_at?: string
  updated_at?: string
  error_message?: string
  source?: string
  chunks_count?: number
}
interface Overview { headline?: string; sections?: { title: string; points: string[] }[]; generated_by?: string }
interface Citation { index: number; chunk_id?: string; chunk_index?: number; paragraph: number; title?: string; excerpt: string; similarity: number; chunk_type?: string }
interface DetailResponse {
  document: KbDocument
  markdown?: string
  chunks_count: number
  overview: Overview | null
  citations: Citation[]
  versions: { id: string; version: number; filename: string; created_by?: string; created_at?: string; markdown_length?: number }[]
}

const identity = reactive({ tenantId: 'default', userId: 'anonymous', roleIds: '', groupIds: '' })
const documents = ref<KbDocument[]>([])
const loading = ref(false)
const expanded = reactive<Record<string, boolean>>({})
const activeCategory = ref('')
const openDocId = ref('')

const uploadOpen = ref(false)
const file = ref<File | null>(null)
const fileInput = ref<HTMLInputElement | null>(null)
const dragging = ref(false)
const uploading = ref(false)
const storageBackend = ref('local')
const form = reactive({ category: '', visibility: 'tenant', allowed_role_ids: '', allowed_group_ids: '' })
const message = ref('')
const messageIsError = ref(false)

const detail = ref<DetailResponse | null>(null)
const mode = ref<'preview' | 'text' | 'edit' | 'versions' | 'version'>('preview')
const chunks = ref<{ id: string; index: number; title: string; chunk_type: string; content: string }[]>([])
const chunksLoading = ref(false)
const editMarkdown = ref('')
const editFilename = ref('')
const saving = ref(false)
const regenerating = ref(false)
const reparsing = ref(false)
const errorMsg = ref('')
const viewingVersion = ref<{ version: number; filename: string; markdown_content: string } | null>(null)
let pollTimer: ReturnType<typeof setInterval> | null = null

const headers = () => ({
  'X-Tenant-Id': identity.tenantId,
  'X-User-Id': identity.userId,
  'X-Role-Ids': identity.roleIds,
  'X-Group-Ids': identity.groupIds,
})

const hasFilters = computed(() => Boolean(identity.tenantId || identity.userId || identity.roleIds || identity.groupIds))
const existingCategories = computed(() => [...new Set(documents.value.map(d => d.category).filter((c): c is string => Boolean(c)))])
const categoryTree = computed(() => {
  const map = new Map<string, KbDocument[]>()
  for (const doc of documents.value) {
    const key = doc.category || '未分类'
    if (!map.has(key)) map.set(key, [])
    map.get(key)!.push(doc)
  }
  return [...map.entries()]
    .sort((a, b) => (a[0] === '未分类' ? 1 : 0) - (b[0] === '未分类' ? 1 : 0) || a[0].localeCompare(b[0], 'zh-CN'))
    .map(([name, docs]) => ({ name, docs: [...docs].sort((a, b) => String(b.created_at || '').localeCompare(String(a.created_at || ''))) }))
})

const docKind = (doc?: KbDocument | null) => {
  const ext = (doc?.file_type || doc?.filename?.split('.').pop() || '').toLowerCase()
  if (ext === 'pdf') return 'pdf'
  if (ext === 'docx' || ext === 'doc') return 'word'
  if (ext === 'pptx' || ext === 'ppt') return 'ppt'
  if (ext === 'md' || ext === 'markdown') return 'md'
  return 'txt'
}
const docKindLabel = (doc?: KbDocument | null) => ({ pdf: 'PDF', word: 'W', ppt: 'P', md: 'MD', txt: 'TXT' })[docKind(doc)] || 'TXT'
const statusLabel = (status?: string) => ({ pending: '等待解析', parsing: '解析中', ready: '已就绪', error: '解析失败', deleted: '已删除' })[status || ''] || status || ''
const visibilityLabel = (v?: string) => ({ tenant: '租户可见', public: '公开', private: '仅自己', restricted: '受限' })[v || 'tenant'] || v || ''

function shortDate(value?: string) {
  if (!value) return '-'
  const normalized = value.includes('T') ? value : value.replace(' ', 'T')
  const date = new Date(normalized)
  if (Number.isNaN(date.getTime())) return value.slice(0, 10)
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`
}
function relativeTime(value?: string) {
  if (!value) return '-'
  const normalized = value.includes('T') ? value : value.replace(' ', 'T')
  const date = new Date(normalized)
  if (Number.isNaN(date.getTime())) return value
  const diff = Date.now() - date.getTime()
  if (diff < 60_000) return '刚刚'
  if (diff < 3_600_000) return `${Math.floor(diff / 60_000)} 分钟前`
  if (diff < 86_400_000) return `${Math.floor(diff / 3_600_000)} 小时前`
  if (diff < 30 * 86_400_000) return `${Math.floor(diff / 86_400_000)} 天前`
  return shortDate(value)
}

const renderedMarkdown = computed(() => (detail.value?.document.status === 'ready' ? marked.parse(detail.value.markdown || '') : ''))
const renderedVersion = computed(() => (viewingVersion.value ? marked.parse(viewingVersion.value.markdown_content || '') : ''))

async function refreshAll(keepSelection = true) {
  loading.value = true
  try {
    const [dashboardRes, docsRes, storageRes] = await Promise.all([
      fetch('/api/knowledge-base/dashboard', { headers: headers() }).then(r => r.json()).catch(() => ({})),
      fetch('/api/knowledge-base/documents', { headers: headers() }).then(r => r.json()).catch(() => ({})),
      fetch('/api/knowledge-base/storage/status').then(r => r.json()).catch(() => ({})),
    ])
    void dashboardRes
    documents.value = docsRes.documents || []
    if (storageRes.backend) storageBackend.value = storageRes.backend
    // 默认展开前几个分类
    if (!Object.keys(expanded).length) categoryTree.value.slice(0, 3).forEach(g => { expanded[g.name] = true })
    if (!keepSelection) { openDocId.value = ''; detail.value = null }
    if (openDocId.value) await loadDetail(openDocId.value, false)
    ensurePolling()
  } finally {
    loading.value = false
  }
}

function ensurePolling() {
  const pending = documents.value.some(d => d.status === 'pending' || d.status === 'parsing')
  if (pending && !pollTimer) pollTimer = setInterval(() => refreshAll(true), 3000)
  if (!pending && pollTimer) { clearInterval(pollTimer); pollTimer = null }
}

function toggleFolder(name: string) { expanded[name] = !expanded[name] }
function selectAll() { activeCategory.value = ''; openDocId.value = ''; detail.value = null; mode.value = 'preview' }
function selectCategory(name: string) {
  activeCategory.value = name
  const first = categoryTree.value.find(g => g.name === name)?.docs[0]
  if (first) openDocument(first.id)
}
function openUpload() { uploadOpen.value = true; message.value = '' }
function selectFile(event: Event) { file.value = (event.target as HTMLInputElement).files?.[0] || null }
function onDrop(event: DragEvent) { dragging.value = false; file.value = event.dataTransfer?.files?.[0] || null }

async function upload() {
  if (!file.value) return
  uploading.value = true
  message.value = ''
  messageIsError.value = false
  const data = new FormData()
  data.append('file', file.value)
  data.append('visibility', form.visibility)
  if (form.category.trim()) data.append('category', form.category.trim())
  if (form.visibility === 'restricted') {
    data.append('allowed_role_ids', form.allowed_role_ids)
    data.append('allowed_group_ids', form.allowed_group_ids)
  }
  try {
    const res = await fetch('/api/knowledge-base/documents', { method: 'POST', headers: headers(), body: data })
    const result = await res.json()
    if (!res.ok || !result.success) {
      message.value = result.error || '上传失败'
      messageIsError.value = true
      return
    }
    message.value = `已写入对象存储（${result.storage_backend}），开始解析：${result.document_id}`
    uploadOpen.value = false
    file.value = null
    form.category = ''
    activeCategory.value = ''
    await refreshAll(true)
    openDocument(result.document_id)
  } catch (error) {
    message.value = error instanceof Error ? error.message : '上传失败'
    messageIsError.value = true
  } finally {
    uploading.value = false
  }
}

async function openDocument(docId: string, resetMode = true) {
  openDocId.value = docId
  errorMsg.value = ''
  if (resetMode) { mode.value = 'preview'; editMarkdown.value = ''; chunks.value = []; viewingVersion.value = null }
  await loadDetail(docId, true)
}

async function loadDetail(docId: string, showErrors: boolean) {
  try {
    const res = await fetch(`/api/knowledge-base/documents/${docId}`, { headers: headers() })
    if (!res.ok) {
      if (showErrors) { detail.value = null; errorMsg.value = res.status === 403 ? '没有权限查看该文档' : '文档不存在或已删除' }
      return
    }
    const payload = await res.json() as DetailResponse
    detail.value = { ...payload, markdown: payload.markdown ?? (payload.document as any).markdown_content ?? '' }
  } catch (error) {
    if (showErrors) errorMsg.value = error instanceof Error ? error.message : '加载文档详情失败'
    return
  }
  if (mode.value === 'text') await loadChunks()
}

async function loadChunks() {
  if (!openDocId.value) return
  chunksLoading.value = true
  try {
    const res = await fetch(`/api/knowledge-base/documents/${openDocId.value}/text`, { headers: headers() })
    const result = await res.json()
    chunks.value = result.chunks || []
  } catch { chunks.value = [] } finally { chunksLoading.value = false }
}

function setMode(next: 'preview' | 'edit') { mode.value = next }
async function showChunks() { mode.value = 'text'; await loadChunks() }
function showVersionsList() { mode.value = 'versions' }

function startEdit() {
  if (!detail.value) return
  editMarkdown.value = detail.value.markdown || ''
  editFilename.value = detail.value.document.filename
  mode.value = 'edit'
}
function cancelEdit() { mode.value = 'preview' }

async function saveEdit() {
  if (!openDocId.value || !detail.value) return
  saving.value = true
  errorMsg.value = ''
  try {
    const res = await fetch(`/api/knowledge-base/documents/${openDocId.value}/content`, {
      method: 'PUT',
      headers: { ...headers(), 'Content-Type': 'application/json' },
      body: JSON.stringify({ markdown: editMarkdown.value, filename: editFilename.value }),
    })
    const result = await res.json()
    if (!res.ok || !result.success) { errorMsg.value = result.error || '保存失败'; return }
    detail.value = {
      document: result.document,
      markdown: result.markdown || editMarkdown.value,
      chunks_count: result.chunks_count,
      overview: result.overview,
      citations: result.citations || [],
      versions: result.versions || [],
    }
    mode.value = 'preview'
    await refreshAll(true)
  } catch (error) {
    errorMsg.value = error instanceof Error ? error.message : '保存失败'
  } finally {
    saving.value = false
  }
}

async function reparseDoc() {
  if (!openDocId.value) return
  reparsing.value = true
  errorMsg.value = ''
  try {
    const res = await fetch(`/api/knowledge-base/documents/${openDocId.value}/reparse`, { method: 'POST', headers: headers() })
    const result = await res.json()
    if (!res.ok || !result.success) { errorMsg.value = result.error || '重新解析失败'; return }
    await refreshAll(true)
    ensurePolling()
  } catch (error) {
    errorMsg.value = error instanceof Error ? error.message : '重新解析失败'
  } finally {
    reparsing.value = false
  }
}

async function regenerateOverview() {
  if (!openDocId.value) return
  regenerating.value = true
  try {
    const res = await fetch(`/api/knowledge-base/documents/${openDocId.value}/overview`, { method: 'POST', headers: headers() })
    const result = await res.json()
    if (result.success && detail.value) detail.value.overview = result.overview
    else errorMsg.value = result.error || '概览生成失败'
  } catch (error) {
    errorMsg.value = error instanceof Error ? error.message : '概览生成失败'
  } finally {
    regenerating.value = false
  }
}

async function viewVersion(version: number) {
  const res = await fetch(`/api/knowledge-base/documents/${openDocId.value}/versions/${version}`, { headers: headers() })
  const result = await res.json()
  if (result.success) { viewingVersion.value = result.version; mode.value = 'version' }
}

function downloadDoc() {
  if (!detail.value) return
  const link = document.createElement('a')
  link.href = `/api/knowledge-base/documents/${detail.value.document.id}/download`
  link.download = detail.value.document.filename
  link.click()
}

async function moveCategory() {
  if (!detail.value) return
  const next = window.prompt('移动到分类（留空表示未分类）', detail.value.document.category || '')
  if (next === null) return
  const res = await fetch(`/api/knowledge-base/documents/${detail.value.document.id}`, {
    method: 'PATCH',
    headers: { ...headers(), 'Content-Type': 'application/json' },
    body: JSON.stringify({ category: next.trim() }),
  })
  const result = await res.json()
  if (!res.ok || !result.success) { errorMsg.value = result.error || '移动失败'; return }
  detail.value.document.category = result.document.category
  await refreshAll(true)
}

async function removeDoc() {
  if (!detail.value) return
  if (!window.confirm(`删除「${detail.value.document.filename}」？对象存储中的原始文件与索引会一并清理。`)) return
  const id = detail.value.document.id
  const res = await fetch(`/api/knowledge-base/documents/${id}`, { method: 'DELETE', headers: headers() })
  const result = await res.json()
  if (!res.ok || !result.success) { errorMsg.value = result.error || '删除失败'; return }
  detail.value = null
  openDocId.value = ''
  await refreshAll(true)
}

watch(identity, () => { openDocId.value = ''; detail.value = null; activeCategory.value = ''; refreshAll(false) }, { deep: true })
onMounted(() => refreshAll(false))
onBeforeUnmount(() => { if (pollTimer) clearInterval(pollTimer) })
</script>

<style scoped>
.knowledge-page { min-height: 100vh; background: var(--color-bg-base); }

.kb-shell { display: grid; grid-template-columns: 288px minmax(0, 1fr); height: 100vh; }
.kb-catalog { border-right: 1px solid var(--color-border); background: var(--color-bg-card); overflow-y: auto; padding: 18px 12px 40px; display: flex; flex-direction: column; gap: 8px; }
.kb-main { overflow-y: auto; padding: 28px 40px 60px; min-width: 0; }

.catalog-head { display: flex; align-items: center; justify-content: space-between; padding: 0 4px 4px; }
.catalog-title { display: flex; align-items: center; gap: 4px; font-size: 15px; font-weight: 600; color: var(--color-text-primary); }
.icon-btn { display: inline-flex; align-items: center; justify-content: center; width: 26px; height: 26px; border: 0; border-radius: 6px; background: transparent; color: var(--color-text-tertiary); cursor: pointer; }
.icon-btn:hover { background: var(--color-bg-hover); color: var(--color-text-primary); }
.link-btn { display: inline-flex; align-items: center; gap: 4px; border: 0; background: transparent; color: var(--color-primary); font-family: inherit; font-size: 12.5px; font-weight: 500; cursor: pointer; padding: 2px 4px; border-radius: 5px; }
.link-btn:hover { background: var(--color-primary-light); }
.link-btn:disabled { opacity: .55; cursor: default; }

.identity { padding: 8px 8px 10px; border: 1px solid var(--color-border); border-radius: 8px; background: var(--color-muted); }
.identity-row { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; margin-top: 6px; }
.identity-row:first-child { margin-top: 0; }
.identity label { font-size: 11px; color: var(--color-text-tertiary); font-weight: 500; }
.identity input { display: block; width: 100%; box-sizing: border-box; margin-top: 3px; padding: 5px 7px; border: 1px solid var(--color-border); border-radius: 6px; background: var(--color-bg-card); font-family: inherit; font-size: 12px; color: var(--color-text-primary); outline: none; }
.identity input:focus { border-color: var(--color-border-focus); }

.catalog-all { display: flex; align-items: center; gap: 8px; padding: 8px 10px; border: 0; border-radius: 8px; background: transparent; font-family: inherit; font-size: 13.5px; color: var(--color-text-primary); cursor: pointer; text-align: left; }
.catalog-all:hover { background: var(--color-bg-hover); }
.catalog-all.active { background: var(--color-primary-light); color: var(--color-primary); font-weight: 500; }
.catalog-all em { margin-left: auto; font-style: normal; font-size: 12px; color: var(--color-text-tertiary); }
.catalog-section-head { display: flex; justify-content: space-between; align-items: center; padding: 10px 10px 4px; font-size: 12px; color: var(--color-text-tertiary); font-weight: 500; }

.catalog-tree, .tree-docs { list-style: none; margin: 0; padding: 0; }
.tree-folder { display: flex; align-items: center; gap: 5px; padding: 7px 8px; border-radius: 8px; cursor: pointer; font-size: 13.5px; color: var(--color-text-primary); }
.tree-folder:hover { background: var(--color-bg-hover); }
.tree-folder.active { background: var(--color-primary-light); color: var(--color-primary); font-weight: 500; }
.tree-caret { border: 0; background: transparent; padding: 0; display: inline-flex; color: var(--color-text-tertiary); cursor: pointer; }
.folder-icon { color: var(--color-warning); flex-shrink: 0; }
.tree-name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tree-folder em { font-style: normal; font-size: 12px; color: var(--color-text-tertiary); }
.tree-docs { margin: 2px 0 6px 14px; padding-left: 8px; border-left: 1px solid var(--color-border-light); }
.tree-doc { display: flex; align-items: flex-start; gap: 8px; width: 100%; padding: 7px 8px; border: 0; border-radius: 8px; background: transparent; text-align: left; font-family: inherit; cursor: pointer; color: var(--color-text-primary); }
.tree-doc:hover { background: var(--color-bg-hover); }
.tree-doc.active { background: var(--color-primary-light); }
.doc-icon, .detail-doc-icon { flex-shrink: 0; display: inline-flex; align-items: center; justify-content: center; width: 26px; height: 30px; border-radius: 5px; font-size: 9.5px; font-weight: 700; letter-spacing: 0.02em; color: var(--color-text-inverse); background: var(--color-text-tertiary); }
.doc-icon.md, .detail-doc-icon.md { background: var(--color-primary); }
.doc-icon.pdf, .detail-doc-icon.pdf { background: var(--color-error); }
.doc-icon.word, .detail-doc-icon.word { background: var(--color-syntax-keyword); }
.doc-icon.ppt, .detail-doc-icon.ppt { background: var(--color-warning); }
.doc-icon.txt, .detail-doc-icon.txt { background: var(--color-text-tertiary); }
.doc-text { display: flex; flex-direction: column; min-width: 0; gap: 2px; }
.doc-title { font-size: 13px; line-height: 1.35; overflow: hidden; text-overflow: ellipsis; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; }
.doc-meta { font-size: 11px; color: var(--color-text-tertiary); font-family: var(--font-mono); }
.status-dot { margin-left: auto; margin-top: 5px; width: 7px; height: 7px; border-radius: 50%; flex-shrink: 0; background: var(--color-text-muted); }
.status-dot.parsing { background: var(--color-primary); animation: pulse 1.2s ease-in-out infinite; }
.status-dot.error { background: var(--color-error); }
@keyframes pulse { 50% { opacity: .35; } }
.tree-empty { padding: 16px 10px; font-size: 13px; color: var(--color-text-tertiary); text-align: center; }
.tree-empty p { margin: 0 0 10px; line-height: 1.5; }

.btn { display: inline-flex; align-items: center; justify-content: center; gap: 6px; border: 1px solid var(--color-border); background: var(--color-bg-card); color: var(--color-text-primary); border-radius: 8px; padding: 8px 14px; font-family: inherit; font-size: 13px; font-weight: 500; cursor: pointer; text-decoration: none; transition: background-color 150ms ease, border-color 150ms ease; white-space: nowrap; }
.btn:hover:not(:disabled) { background: var(--color-bg-hover); }
.btn.primary { background: var(--color-primary); border-color: transparent; color: var(--color-primary-foreground); }
.btn.primary:hover:not(:disabled) { background: var(--color-primary-hover); }
.btn.sm { padding: 6px 10px; font-size: 12.5px; border-radius: 7px; }
.btn.sm.active { background: var(--color-primary-light); border-color: var(--color-primary); color: var(--color-primary); }
.btn.danger { color: var(--color-error); }
.btn.danger:hover:not(:disabled) { background: var(--color-error-light); border-color: var(--color-error); }
.btn:disabled { opacity: .5; cursor: not-allowed; }
.spin { animation: spin 1s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }

.upload-panel { max-width: 760px; border: 1px solid var(--color-border); border-radius: 12px; background: var(--color-bg-card); padding: 22px 24px; }
.panel-head { display: flex; justify-content: space-between; align-items: center; }
.panel-head h2 { margin: 0; font-size: 17px; font-weight: 600; }
.panel-sub { margin: 6px 0 16px; font-size: 13px; color: var(--color-text-secondary); line-height: 1.6; }
.dropzone { border: 1.5px dashed var(--color-border-strong); border-radius: 10px; padding: 28px 16px; text-align: center; cursor: pointer; color: var(--color-text-secondary); transition: border-color 150ms ease, background-color 150ms ease; }
.dropzone:hover, .dropzone.dragging { border-color: var(--color-primary); background: var(--color-primary-light); }
.dropzone p { margin: 8px 0 0; display: flex; flex-direction: column; gap: 3px; font-size: 13px; }
.dropzone b { font-weight: 600; color: var(--color-text-primary); font-size: 14px; }
.form-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 12px 14px; margin-top: 16px; }
.form-grid label { font-size: 12px; font-weight: 500; color: var(--color-text-secondary); }
.form-grid input, .form-grid select { display: block; width: 100%; box-sizing: border-box; margin-top: 4px; padding: 8px 10px; border: 1px solid var(--color-border); border-radius: 7px; background: var(--color-bg-input); font-family: inherit; font-size: 13px; color: var(--color-text-primary); outline: none; }
.form-grid input:focus, .form-grid select:focus { border-color: var(--color-border-focus); background: var(--color-bg-card); }
.form-grid input:disabled { opacity: .5; }
.panel-actions { display: flex; align-items: center; gap: 10px; margin-top: 18px; flex-wrap: wrap; }
.storage-hint { margin-left: auto; display: inline-flex; align-items: center; gap: 5px; font-size: 12px; color: var(--color-text-tertiary); }
.message { margin: 12px 0 0; font-size: 13px; color: var(--color-success); }
.message.error { color: var(--color-error); }

.empty-state { height: 100%; display: flex; align-items: center; justify-content: center; }
.empty-card { max-width: 440px; text-align: center; padding: 30px; }
.empty-icon { width: 56px; height: 56px; margin: 0 auto 14px; border-radius: 14px; background: var(--color-primary-light); color: var(--color-primary); display: flex; align-items: center; justify-content: center; }
.empty-card h2 { margin: 0 0 8px; font-size: 20px; font-weight: 600; color: var(--color-text-primary); }
.empty-card p { margin: 0 0 18px; font-size: 13.5px; color: var(--color-text-secondary); line-height: 1.65; }
.empty-actions { display: flex; justify-content: center; gap: 10px; }

.doc-detail { max-width: 1280px; }
.detail-head { padding-bottom: 16px; border-bottom: 1px solid var(--color-border); }
.detail-title-row { display: flex; gap: 14px; align-items: flex-start; flex-wrap: wrap; }
.detail-doc-icon { width: 34px; height: 40px; font-size: 11.5px; }
.detail-title-text { flex: 1; min-width: 240px; }
.detail-title-text h1 { margin: 0; font-size: 20px; font-weight: 600; color: var(--color-text-primary); line-height: 1.35; word-break: break-word; }
.detail-meta { margin: 6px 0 0; display: flex; flex-wrap: wrap; gap: 4px 10px; font-size: 12.5px; color: var(--color-text-tertiary); align-items: center; }
.meta-tag { padding: 1px 7px; border-radius: 4px; background: var(--color-secondary); color: var(--color-text-secondary); font-size: 11.5px; }
.meta-tag.category { background: var(--color-primary-light); color: var(--color-primary); }
.detail-actions { display: flex; flex-wrap: wrap; gap: 6px; }
.error-banner, .progress-banner, .notice { display: flex; align-items: center; gap: 8px; margin: 12px 0 0; padding: 10px 12px; border-radius: 8px; font-size: 13px; }
.error-banner, .notice.error { background: var(--color-error-light); color: var(--color-error); }
.error-banner .btn { margin-left: auto; flex-shrink: 0; background: var(--color-bg-card); }
.progress-banner { background: var(--color-primary-light); color: var(--color-primary); }

.detail-body { margin-top: 18px; }
.detail-body.two-col { display: grid; grid-template-columns: minmax(0, 1.45fr) minmax(280px, 0.9fr); gap: 22px; align-items: start; }
.detail-main { min-width: 0; }
.placeholder { padding: 44px 20px; text-align: center; color: var(--color-text-tertiary); border: 1px dashed var(--color-border); border-radius: 10px; font-size: 13.5px; }
.placeholder p { margin: 8px 0 0; }

.markdown-body { font-size: 14.5px; line-height: 1.75; color: var(--color-text-primary); }
.markdown-body :deep(h1) { font-size: 22px; margin: 4px 0 14px; font-weight: 600; }
.markdown-body :deep(h2) { font-size: 17px; margin: 22px 0 10px; font-weight: 600; }
.markdown-body :deep(h3) { font-size: 15px; margin: 18px 0 8px; font-weight: 600; }
.markdown-body :deep(p) { margin: 0 0 12px; }
.markdown-body :deep(ul), .markdown-body :deep(ol) { padding-left: 22px; margin: 0 0 12px; }
.markdown-body :deep(li) { margin: 4px 0; }
.markdown-body :deep(code) { background: var(--color-secondary); padding: 1px 5px; border-radius: 4px; font-family: var(--font-mono); font-size: 0.9em; }
.markdown-body :deep(pre) { background: var(--color-muted); border: 1px solid var(--color-border); padding: 12px 14px; border-radius: 8px; overflow-x: auto; }
.markdown-body :deep(pre code) { background: transparent; padding: 0; }
.markdown-body :deep(blockquote) { border-left: 3px solid var(--color-border-strong); margin: 0 0 12px; padding: 2px 12px; color: var(--color-text-secondary); }
.markdown-body :deep(table) { border-collapse: collapse; margin: 0 0 14px; width: 100%; }
.markdown-body :deep(th), .markdown-body :deep(td) { border: 1px solid var(--color-border); padding: 6px 10px; font-size: 13.5px; text-align: left; }
.markdown-body :deep(th) { background: var(--color-muted); }

.edit-bar { display: flex; align-items: center; gap: 10px; margin-bottom: 10px; flex-wrap: wrap; }
.edit-filename { width: 240px; padding: 6px 9px; border: 1px solid var(--color-border); border-radius: 7px; background: var(--color-bg-input); font-family: inherit; font-size: 13px; color: var(--color-text-primary); }
.edit-hint { font-size: 12.5px; color: var(--color-text-tertiary); flex: 1; }
.edit-textarea { width: 100%; box-sizing: border-box; min-height: 62vh; padding: 14px; border: 1px solid var(--color-border); border-radius: 10px; background: var(--color-bg-input); font-family: var(--font-mono); font-size: 13px; line-height: 1.65; color: var(--color-text-primary); resize: vertical; outline: none; }
.edit-textarea:focus { border-color: var(--color-border-focus); background: var(--color-bg-card); }
.version-view { border: 1px solid var(--color-border); border-radius: 10px; padding: 16px 20px; background: var(--color-bg-card); }

.detail-side { display: flex; flex-direction: column; gap: 16px; position: sticky; top: 0; }
.ai-card { border: 1px solid var(--color-primary-light); border-radius: 12px; background: var(--color-bg-card); box-shadow: inset 0 0 0 999px color-mix(in srgb, var(--color-primary-light) 38%, transparent); padding: 16px 18px; }
.ai-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.ai-title { display: inline-flex; align-items: center; gap: 5px; font-size: 14px; font-weight: 600; color: var(--color-text-primary); }
.ai-title svg { color: var(--color-primary); }
.ai-badge { font-size: 11px; padding: 1px 7px; border-radius: 4px; background: var(--color-primary-light); color: var(--color-primary); font-weight: 500; }
.ai-head .link-btn { margin-left: auto; }
.ai-headline { margin: 10px 0 0; font-size: 13.5px; line-height: 1.65; color: var(--color-text-primary); }
.ai-sections { margin-top: 10px; display: flex; flex-direction: column; gap: 12px; }
.ai-sections h4 { margin: 0 0 4px; font-size: 13px; font-weight: 600; color: var(--color-text-primary); }
.ai-sections ul { margin: 0; padding-left: 16px; }
.ai-sections li { font-size: 13px; line-height: 1.65; color: var(--color-text-secondary); margin: 3px 0; }
.ai-empty { margin: 12px 0 0; font-size: 13px; color: var(--color-text-tertiary); }

.sources-card { border: 1px solid var(--color-border); border-radius: 12px; background: var(--color-bg-card); padding: 16px 18px; }
.sources-card h3 { margin: 0 0 10px; font-size: 14px; font-weight: 600; color: var(--color-text-primary); }
.sources-card h3 small { font-weight: 400; color: var(--color-text-tertiary); }
.sources-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 10px; max-height: 60vh; overflow-y: auto; }
.sources-list li { display: flex; gap: 10px; padding: 10px 12px; border: 1px solid var(--color-border-light); border-radius: 9px; background: var(--color-muted); }
.source-idx { flex-shrink: 0; font-family: var(--font-mono); font-size: 12px; font-weight: 600; color: var(--color-primary); }
.source-body { min-width: 0; }
.source-excerpt { margin: 0; font-size: 13px; line-height: 1.6; color: var(--color-text-primary); display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; }
.source-meta { margin: 6px 0 0; font-size: 11.5px; color: var(--color-text-tertiary); display: flex; flex-wrap: wrap; gap: 2px 4px; }
.source-sim { margin-left: 6px; padding: 0 6px; border-radius: 4px; background: var(--color-primary-light); color: var(--color-primary); font-weight: 500; }
.source-empty { justify-content: center; color: var(--color-text-tertiary); font-size: 13px; }

.chunk-card { border: 1px solid var(--color-border); border-radius: 10px; padding: 12px 14px; margin-bottom: 10px; background: var(--color-bg-card); }
.chunk-card header { display: flex; align-items: center; gap: 8px; margin-bottom: 6px; }
.chunk-idx { font-family: var(--font-mono); font-size: 12px; color: var(--color-primary); font-weight: 600; }
.chunk-card b { font-size: 13.5px; font-weight: 600; }
.chunk-card header small { margin-left: auto; font-size: 11.5px; color: var(--color-text-tertiary); padding: 1px 7px; border-radius: 4px; background: var(--color-secondary); }
.chunk-card p { margin: 0; font-size: 13.5px; line-height: 1.65; color: var(--color-text-secondary); white-space: pre-wrap; }
.versions-table { width: 100%; border-collapse: collapse; border: 1px solid var(--color-border); border-radius: 10px; overflow: hidden; background: var(--color-bg-card); }
.versions-table th, .versions-table td { padding: 10px 12px; text-align: left; font-size: 13px; border-bottom: 1px solid var(--color-border-light); }
.versions-table th { background: var(--color-muted); color: var(--color-text-secondary); font-weight: 500; font-size: 12px; }
.versions-table tr:last-child td { border-bottom: none; }

@media (max-width: 1100px) {
  .detail-body.two-col { grid-template-columns: 1fr; }
  .detail-side { position: static; }
}
@media (max-width: 820px) {
  .kb-shell { display: block; height: auto; }
  .kb-catalog { border-right: 0; border-bottom: 1px solid var(--color-border); max-height: none; }
  .kb-main { padding: 20px 16px 48px; }
  .form-grid { grid-template-columns: 1fr; }
}
</style>
