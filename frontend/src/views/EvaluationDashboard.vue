<template>
  <div class="evaluation-page">
    <AppNavbar :app-config="{ title: '检索评测' }" />
    <main class="evaluation-content">
      <header class="page-header">
        <div>
          <p class="eyebrow">检索评测</p>
          <h1>评测看板与问答调试</h1>
        </div>
        <button class="btn" @click="load">刷新</button>
      </header>

      <section class="ask-panel" aria-label="向知识库提问">
        <div class="ask-head">
          <div>
            <h2>向知识库提问</h2>
            <p class="ask-sub">在可访问的文档范围内检索并生成带引用的回答（Ctrl + Enter 发送）。</p>
          </div>
          <div class="identity">
            <label>租户 <input v-model="identity.tenantId" /></label>
            <label>用户 <input v-model="identity.userId" /></label>
            <label>角色 <input v-model="identity.roleIds" placeholder="engineering, manager" /></label>
            <label>用户组 <input v-model="identity.groupIds" placeholder="platform-team" /></label>
          </div>
        </div>
        <textarea
          v-model="question"
          class="ask-input"
          placeholder="基于可访问的文档提问（Ctrl + Enter 发送）"
          @keydown.ctrl.enter="ask"
        />
        <fieldset class="retrieval-options">
          <legend>检索选项</legend>
          <label><input v-model="options.rewrite" type="checkbox" /> 查询改写</label>
          <label><input v-model="options.hyde" type="checkbox" /> HyDE</label>
          <label><input v-model="options.multimodal" type="checkbox" /> 图片检索</label>
          <label><input v-model="options.rerank" type="checkbox" /> 交叉编码器重排</label>
          <label><input v-model="options.generateAnswer" type="checkbox" /> LLM 生成回答</label>
        </fieldset>
        <div class="ask-actions">
          <button class="btn primary" :disabled="!question.trim() || querying" @click="ask">
            {{ querying ? '检索中...' : '检索并回答' }}
          </button>
          <span v-if="askError" class="ask-error">{{ askError }}</span>
        </div>
        <article v-if="answer" class="answer">
          <h3>回答</h3>
          <p>{{ answer }}</p>
        </article>
        <div v-if="citations.length" class="citations">
          <h3>引用与检索分数（{{ citations.length }}）</h3>
          <article v-for="(item, index) in citations" :key="item.citation_chunk_id || item.citation_image_id || index">
            <header>
              <b>#{{ index + 1 }} {{ item.document_name }}</b>
              <code>{{ item.citation_chunk_id || item.citation_image_id }}</code>
            </header>
            <p>{{ item.content }}</p>
            <small>
              {{ item.citation_type }} | BM25 {{ fmt(item.bm25_score) }} | Vector {{ fmt(item.vector_score) }} |
              RRF {{ fmt(item.rrf_score) }} | Rerank {{ fmt(item.rerank_score) }}
            </small>
          </article>
        </div>
      </section>

      <p v-if="message" class="message">{{ message }}</p>
      <section v-if="report" class="report">
        <p class="meta">Run {{ report.run_id || 'legacy' }} · {{ report.generated_at || 'no timestamp' }} · 每个查询取 {{ report.top_k }} 条结果</p>
        <div class="table-wrap">
          <table>
            <thead><tr><th>变体</th><th>Recall@{{ report.top_k }}</th><th>MRR</th><th>nDCG@{{ report.top_k }}</th><th>Context precision</th><th>Context recall</th><th>No-answer</th></tr></thead>
            <tbody>
              <tr v-for="item in report.variants" :key="item.name">
                <td>{{ item.name }}</td>
                <td>{{ item.summary['chunk_recall@' + report.top_k] }}</td>
                <td>{{ item.summary.mrr }}</td>
                <td>{{ item.summary['ndcg@' + report.top_k] }}</td>
                <td>{{ item.summary.context_precision }}</td>
                <td>{{ item.summary.context_recall }}</td>
                <td>{{ item.summary.no_answer_label_accuracy }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
      <section v-if="history.length" class="history">
        <h2>运行历史</h2>
        <div class="table-wrap">
          <table>
            <thead><tr><th>Run</th><th>时间</th><th>最佳变体</th><th>Recall</th><th>MRR</th></tr></thead>
            <tbody>
              <tr v-for="entry in history" :key="entry.run_id">
                <td>{{ entry.run_id }}</td>
                <td>{{ entry.generated_at }}</td>
                <td>{{ best(entry)?.name }}</td>
                <td>{{ best(entry)?.chunk_recall }}</td>
                <td>{{ best(entry)?.mrr }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
      <section v-if="failures.length" class="failures">
        <h2>失败样本</h2>
        <ul>
          <li v-for="failure in failures" :key="failure.variant + failure.id">
            <strong>{{ failure.variant }}</strong><span>{{ failure.id }}</span><small>{{ failure.category }}</small>
          </li>
        </ul>
      </section>
    </main>
  </div>
</template>
<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import AppNavbar from '../components/home/AppNavbar.vue'

const report = ref<any>(null), history = ref<any[]>([]), message = ref('')
const identity = reactive({ tenantId: 'default', userId: 'anonymous', roleIds: '', groupIds: '' })
const options = reactive({ rewrite: true, hyde: false, multimodal: false, rerank: false, generateAnswer: false })
const question = ref(''), answer = ref(''), askError = ref('')
const citations = ref<any[]>([]), querying = ref(false)

const best = (entry: any) => [...(entry.variants || [])].sort((a, b) => (b.chunk_recall || 0) - (a.chunk_recall || 0))[0]
const failures = computed(() => (report.value?.variants || []).flatMap((variant: any) => variant.results.filter((item: any) => !item.negative_case && !item.chunk_hit).slice(0, 5).map((item: any) => ({ variant: variant.name, ...item }))))
const fmt = (value: any) => (typeof value === 'number' ? value.toFixed(3) : '-')

function identityHeaders() {
  return {
    'X-Tenant-Id': identity.tenantId,
    'X-User-Id': identity.userId,
    'X-Role-Ids': identity.roleIds,
    'X-Group-Ids': identity.groupIds,
  }
}

async function ask() {
  if (!question.value.trim() || querying.value) return
  querying.value = true
  askError.value = ''
  try {
    const response = await fetch('/api/knowledge-base/query', {
      method: 'POST',
      headers: { ...identityHeaders(), 'Content-Type': 'application/json' },
      body: JSON.stringify({
        query: question.value,
        options: {
          rewrite: options.rewrite,
          hyde: options.hyde,
          multimodal: options.multimodal,
          rerank: options.rerank,
          generate_answer: options.generateAnswer,
        },
      }),
    })
    const result = await response.json()
    answer.value = result.answer || ''
    citations.value = result.citations || []
    if (!result.success) askError.value = result.error || '检索失败'
  } catch (error) {
    askError.value = error instanceof Error ? error.message : '检索失败'
  } finally {
    querying.value = false
  }
}

async function load() {
  const [latest, historyResponse] = await Promise.all([
    fetch('/api/knowledge-base/evaluations/latest').then(response => response.json()),
    fetch('/api/knowledge-base/evaluations/history').then(response => response.json()),
  ])
  report.value = latest.report
  history.value = historyResponse.reports || []
  message.value = latest.message || latest.error || historyResponse.error || ''
}
onMounted(load)
</script>
<style scoped>
.evaluation-page { min-height: 100vh; background: var(--color-bg-base); }
.evaluation-content { max-width: 1180px; margin: auto; padding: 40px 32px 80px; color: var(--color-text-primary); }
.page-header { display: flex; align-items: flex-end; justify-content: space-between; border-bottom: 1px solid var(--color-border); padding-bottom: 18px; }
.eyebrow { margin: 0; font-size: 12px; font-weight: 500; color: var(--color-text-tertiary); letter-spacing: 0.02em; }
.evaluation-content h1 { margin: 8px 0 0; font-size: 30px; font-weight: 600; letter-spacing: -0.01em; }
.btn { background: var(--color-bg-card); color: var(--color-text-primary); border: 1px solid var(--color-border); border-radius: var(--radius-md); padding: 8px 14px; font-family: inherit; font-size: 13px; font-weight: 500; cursor: pointer; transition: background-color 150ms ease; }
.btn:hover:not(:disabled) { background: var(--color-bg-hover); }
.btn.primary { background: var(--color-primary); color: var(--color-primary-foreground); border-color: transparent; }
.btn.primary:hover:not(:disabled) { background: var(--color-primary-hover); }
.btn:disabled { opacity: .55; cursor: default; }
.meta, .message { color: var(--color-text-tertiary); font-size: 13px; margin-top: 12px; }

.ask-panel { border: 1px solid var(--color-border); border-radius: var(--radius-lg); background: var(--color-bg-card); padding: 20px 22px; margin-top: 24px; }
.ask-head { display: flex; justify-content: space-between; gap: 24px; align-items: flex-start; flex-wrap: wrap; }
.ask-head h2 { font-size: 16px; font-weight: 600; margin: 0; }
.ask-sub { margin: 4px 0 0; font-size: 13px; color: var(--color-text-secondary); }
.identity { display: grid; grid-template-columns: repeat(4, minmax(120px, 1fr)); gap: 8px 10px; }
.identity label { font-size: 12px; color: var(--color-text-secondary); font-weight: 500; }
.identity input { box-sizing: border-box; border: 1px solid var(--color-border); border-radius: var(--radius-md); background: var(--color-bg-input); padding: 6px 8px; width: 100%; display: block; margin-top: 4px; font-family: inherit; font-size: 13px; color: var(--color-text-primary); outline: none; }
.identity input:focus { border-color: var(--color-border-focus); background: var(--color-bg-card); }
.ask-input { display: block; width: 100%; box-sizing: border-box; min-height: 88px; resize: vertical; margin-top: 14px; border: 1px solid var(--color-border); border-radius: var(--radius-md); background: var(--color-bg-input); padding: 10px 12px; font-family: inherit; font-size: 14px; color: var(--color-text-primary); outline: none; line-height: 1.6; }
.ask-input:focus { border-color: var(--color-border-focus); background: var(--color-bg-card); }
.retrieval-options { display: flex; flex-wrap: wrap; gap: 8px 18px; margin: 12px 0 0; padding: 10px 12px; border: 1px solid var(--color-border); border-radius: var(--radius-md); }
.retrieval-options legend { font-size: 12px; color: var(--color-text-secondary); padding: 0 4px; }
.retrieval-options label { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; color: var(--color-text-primary); cursor: pointer; }
.retrieval-options input { margin: 0; accent-color: var(--color-primary); }
.ask-actions { display: flex; align-items: center; gap: 12px; margin-top: 12px; }
.ask-error { font-size: 13px; color: var(--color-danger, #d93025); }
.answer { background: var(--color-primary-light); border-left: 3px solid var(--color-primary); border-radius: 0 var(--radius-md) var(--radius-md) 0; padding: 14px 16px; margin-top: 18px; }
.answer h3, .citations h3 { font-size: 14px; font-weight: 600; margin: 0 0 6px; }
.answer p, .citations p { white-space: pre-wrap; line-height: 1.65; font-size: 14px; margin: 0; }
.citations { margin-top: 20px; }
.citations article { border-top: 1px solid var(--color-border-light); padding: 12px 0; }
.citations header { display: flex; justify-content: space-between; gap: 12px; margin-bottom: 4px; }
.citations header b { font-weight: 600; font-size: 14px; }
.citations code { font-size: 12px; color: var(--color-text-tertiary); font-family: var(--font-mono); }
.citations small { display: block; margin-top: 6px; font-size: 12px; color: var(--color-text-tertiary); }

section { margin-top: 24px; }
.report { border: 1px solid var(--color-border); border-radius: var(--radius-lg); background: var(--color-bg-card); padding: 18px 20px; }
.report .meta { margin-top: 0; }
.history, .failures { border-top: 1px solid var(--color-border); padding-top: 18px; }
.history h2, .failures h2 { font-size: 16px; font-weight: 600; margin: 0; }
.table-wrap { overflow-x: auto; margin-top: 12px; border: 1px solid var(--color-border); border-radius: var(--radius-lg); }
table { border-collapse: collapse; width: 100%; background: var(--color-bg-card); }
th, td { padding: 10px 12px; border-bottom: 1px solid var(--color-border-light); text-align: left; font-size: 13px; color: var(--color-text-primary); }
th { background: var(--color-muted); color: var(--color-text-secondary); font-weight: 500; white-space: nowrap; font-size: 12px; }
tbody tr:last-child td { border-bottom: none; }
td { font-variant-numeric: tabular-nums; }
.failures ul { padding: 0; margin: 14px 0; list-style: none; border: 1px solid var(--color-border); border-radius: var(--radius-lg); overflow: hidden; }
.failures li { display: grid; grid-template-columns: 220px 1fr 180px; gap: 14px; padding: 10px 14px; border-bottom: 1px solid var(--color-border-light); font-size: 13px; background: var(--color-bg-card); }
.failures li:last-child { border-bottom: none; }
.failures strong { font-weight: 600; }
.failures small { color: var(--color-text-tertiary); }
@media (max-width: 900px) {
  .identity { grid-template-columns: repeat(2, minmax(120px, 1fr)); }
}
@media (max-width: 760px) {
  .evaluation-content { padding: 24px 16px; }
  table { min-width: 760px; }
  .failures li { grid-template-columns: 1fr; gap: 4px; }
}
</style>
