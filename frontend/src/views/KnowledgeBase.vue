<template>
  <div class="knowledge-page">
    <AppNavbar :app-config="{ title: '知识库' }" />
    <main class="kb-content">
      <header class="page-header">
        <div>
          <p class="eyebrow">知识库</p>
          <h1>知识库控制台</h1>
          <p class="subtitle">多源入库、带权限过滤的检索，以及带引用的回答。</p>
        </div>
        <div class="identity">
          <label>租户 <input v-model="identity.tenantId" /></label>
          <label>用户 <input v-model="identity.userId" /></label>
          <label>角色 <input v-model="identity.roleIds" placeholder="engineering, manager" /></label>
          <label>用户组 <input v-model="identity.groupIds" placeholder="platform-team" /></label>
        </div>
      </header>
      <section class="stats">
        <div><strong>{{ metrics.documents }}</strong><span>文档</span></div>
        <div><strong>{{ metrics.chunks }}</strong><span>分块</span></div>
        <div><strong>{{ metrics.ready_documents }}</strong><span>已就绪</span></div>
        <div><strong>{{ metrics.connectors }}</strong><span>数据源</span></div>
      </section>
      <section class="workbench">
        <div class="upload-panel">
          <h2>写入文档</h2>
          <input type="file" accept=".pdf,.docx,.pptx,.md,.markdown,.txt" @change="selectFile" />
          <select v-model="visibility">
            <option value="tenant">租户可见</option>
            <option value="restricted">受限</option>
          </select>
          <button :disabled="!file || uploading" @click="upload">{{ uploading ? '上传中...' : '上传并解析' }}</button>
          <p v-if="message" class="message">{{ message }}</p>
          <h2>可访问的文档</h2>
          <ul class="documents">
            <li v-for="document in documents" :key="document.id">
              <span>{{ document.filename }}</span>
              <small>{{ document.status }} | {{ document.file_type }}</small>
            </li>
          </ul>
        </div>
        <div class="query-panel">
          <h2>向知识库提问</h2>
          <textarea v-model="question" placeholder="基于可访问的文档提问（Ctrl + Enter 发送）" @keydown.ctrl.enter="ask" />
          <fieldset class="retrieval-options">
            <legend>检索选项</legend>
            <label><input v-model="options.rewrite" type="checkbox" /> 查询改写</label>
            <label><input v-model="options.hyde" type="checkbox" /> HyDE</label>
            <label><input v-model="options.multimodal" type="checkbox" /> 图片检索</label>
            <label><input v-model="options.rerank" type="checkbox" /> 交叉编码器重排</label>
            <label><input v-model="options.generateAnswer" type="checkbox" /> LLM 生成回答</label>
          </fieldset>
          <button :disabled="!question.trim() || querying" @click="ask">{{ querying ? '检索中...' : '检索并回答' }}</button>
          <article v-if="answer" class="answer">
            <h3>回答</h3>
            <p>{{ answer }}</p>
          </article>
          <div v-if="citations.length" class="citations">
            <h3>引用与检索分数</h3>
            <article v-for="item in citations" :key="item.citation_chunk_id || item.citation_image_id">
              <header><b>{{ item.document_name }}</b><code>{{ item.citation_chunk_id || item.citation_image_id }}</code></header>
              <p>{{ item.content }}</p>
              <small>{{ item.citation_type }} | BM25 {{ item.bm25_score }} | Vector {{ item.vector_score }} | RRF {{ item.rrf_score }} | Rerank {{ item.rerank_score }}</small>
            </article>
          </div>
        </div>
      </section>
    </main>
  </div>
</template>
<script setup lang="ts">
import { onMounted, reactive, ref, watch } from 'vue'
import AppNavbar from '../components/home/AppNavbar.vue'

const identity = reactive({ tenantId: 'default', userId: 'anonymous', roleIds: '', groupIds: '' })
const options = reactive({ rewrite: true, hyde: false, multimodal: false, rerank: false, generateAnswer: false })
const metrics = reactive({ documents: 0, chunks: 0, ready_documents: 0, connectors: 0 })
const documents = ref<any[]>([]), citations = ref<any[]>([]), file = ref<File | null>(null), visibility = ref('tenant'), question = ref(''), answer = ref(''), message = ref(''), uploading = ref(false), querying = ref(false)
const headers = () => ({ 'X-Tenant-Id': identity.tenantId, 'X-User-Id': identity.userId, 'X-Role-Ids': identity.roleIds, 'X-Group-Ids': identity.groupIds })
async function refresh() { const [dashboard, documentList] = await Promise.all([fetch('/api/knowledge-base/dashboard', { headers: headers() }).then(r => r.json()), fetch('/api/knowledge-base/documents', { headers: headers() }).then(r => r.json())]); Object.assign(metrics, dashboard.metrics || {}); documents.value = documentList.documents || [] }
function selectFile(event: Event) { file.value = (event.target as HTMLInputElement).files?.[0] || null }
async function upload() { if (!file.value) return; uploading.value = true; const data = new FormData(); data.append('file', file.value); data.append('visibility', visibility.value); const result = await fetch('/api/knowledge-base/documents', { method: 'POST', headers: headers(), body: data }).then(r => r.json()); message.value = result.success ? `Document ${result.document_id} was submitted for parsing.` : result.error; uploading.value = false; await refresh() }
async function ask() { querying.value = true; const result = await fetch('/api/knowledge-base/query', { method: 'POST', headers: { ...headers(), 'Content-Type': 'application/json' }, body: JSON.stringify({ query: question.value, options: { rewrite: options.rewrite, hyde: options.hyde, multimodal: options.multimodal, rerank: options.rerank, generate_answer: options.generateAnswer } }) }).then(r => r.json()); answer.value = result.answer || result.error || ''; citations.value = result.citations || []; querying.value = false }
watch(identity, refresh, { deep: true }); onMounted(refresh)
</script>
<style scoped>
.knowledge-page { min-height: 100vh; background: var(--color-bg-base); }
.kb-content { max-width: 1200px; margin: 0 auto; padding: 40px 32px 80px; color: var(--color-text-primary); }
.page-header { display: flex; justify-content: space-between; gap: 30px; border-bottom: 1px solid var(--color-border); padding-bottom: 24px; }
.eyebrow { margin: 0; font-size: 12px; font-weight: 500; color: var(--color-text-tertiary); letter-spacing: 0.02em; }
h1 { margin: 8px 0 6px; font-size: 30px; font-weight: 600; letter-spacing: -0.01em; }
.subtitle { margin: 0; color: var(--color-text-secondary); font-size: 15px; }
h2 { font-size: 16px; font-weight: 600; margin: 0 0 14px; }
.identity { display: grid; grid-template-columns: repeat(2, minmax(150px, 1fr)); gap: 8px 10px; align-content: end; }
.identity label { font-size: 12px; color: var(--color-text-secondary); font-weight: 500; }
.identity input, select, textarea, input { box-sizing: border-box; border: 1px solid var(--color-border); border-radius: var(--radius-md); background: var(--color-bg-input); padding: 8px 10px; width: 100%; display: block; margin-top: 5px; font-family: inherit; font-size: 14px; color: var(--color-text-primary); outline: none; }
.identity input:focus, select:focus, textarea:focus, input:focus { border-color: var(--color-border-focus); background: var(--color-bg-card); }
.stats { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-top: 20px; }
.stats div { padding: 18px 16px; border: 1px solid var(--color-border); border-radius: var(--radius-lg); background: var(--color-bg-card); }
.stats strong { display: block; font-size: 28px; font-weight: 600; color: var(--color-text-primary); font-variant-numeric: tabular-nums; }
.stats span { font-size: 12px; color: var(--color-text-tertiary); }
.workbench { display: grid; grid-template-columns: minmax(280px, .8fr) minmax(0, 1.6fr); gap: 20px; margin-top: 20px; }
.upload-panel, .query-panel { border: 1px solid var(--color-border); border-radius: var(--radius-lg); padding: 20px; background: var(--color-bg-card); }
button { margin-top: 12px; background: var(--color-primary); color: var(--color-primary-foreground); border: 0; border-radius: var(--radius-md); padding: 9px 14px; cursor: pointer; font-family: inherit; font-size: 13px; font-weight: 500; transition: background-color 150ms ease; }
button:hover:not(:disabled) { background: var(--color-primary-hover); }
button:disabled { opacity: .55; cursor: default; }
.message { font-size: 13px; color: var(--color-text-secondary); }
.documents { list-style: none; padding: 0; margin: 0; }
.documents li { padding: 10px 0; border-bottom: 1px solid var(--color-border-light); }
.documents span, .documents small { display: block; }
.documents span { font-size: 14px; }
.documents small, .citations small { font-size: 12px; color: var(--color-text-tertiary); }
.query-panel textarea { min-height: 88px; resize: vertical; }
.retrieval-options { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin: 14px 0 0; padding: 10px 12px; border: 1px solid var(--color-border); border-radius: var(--radius-md); }
.retrieval-options legend { font-size: 12px; color: var(--color-text-secondary); padding: 0 4px; }
.retrieval-options label { display: flex; align-items: center; gap: 6px; font-size: 13px; color: var(--color-text-primary); }
.retrieval-options input { width: auto; margin: 0; }
.answer { background: var(--color-primary-light); border-left: 3px solid var(--color-primary); border-radius: 0 var(--radius-md) var(--radius-md) 0; padding: 14px; margin-top: 20px; }
.answer h3, .citations h3 { font-size: 14px; font-weight: 600; margin: 0 0 6px; }
.answer p, .citations p { white-space: pre-wrap; line-height: 1.6; font-size: 14px; }
.citations { margin-top: 22px; }
.citations article { border-top: 1px solid var(--color-border-light); padding: 14px 0; }
.citations header { display: flex; justify-content: space-between; gap: 12px; }
.citations header b { font-weight: 600; font-size: 14px; }
.citations code { font-size: 12px; color: var(--color-text-tertiary); font-family: var(--font-mono); }
@media (max-width: 760px) {
  .kb-content { padding: 24px 16px; }
  .page-header, .workbench { display: block; }
  .identity { margin-top: 18px; }
  .stats { grid-template-columns: repeat(2, 1fr); }
  .upload-panel { margin-bottom: 16px; }
  .retrieval-options { grid-template-columns: 1fr; }
}
</style>
