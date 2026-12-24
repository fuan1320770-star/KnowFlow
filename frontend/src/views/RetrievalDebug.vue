<template>
  <div class="debug-page">
    <AppNavbar :app-config="{ title: '检索调试' }" />
    <main class="debug-content">
      <header class="page-header">
        <div>
          <p class="eyebrow">检索调试</p>
          <h1>检索调试控制台</h1>
        </div>
        <button class="btn" @click="load">刷新</button>
      </header>
      <label class="tenant-label">租户 <input v-model="tenantId" /></label>
      <p v-if="error" class="error">{{ error }}</p>
      <section>
        <article v-for="item in records" :key="item.id" class="record">
          <header><strong>{{ item.query }}</strong><time>{{ item.created_at }}</time></header>
          <div class="summary">
            <span>{{ item.latency_ms }} ms</span>
            <span>{{ item.result_count }} 条引用</span>
            <span>{{ item.trace.permission_filtered_documents || 0 }} 条被权限过滤</span>
            <span :class="{ refused: item.no_answer }">{{ item.no_answer ? 'NOT_FOUND' : '已回答' }}</span>
          </div>
          <div class="metrics">
            <span v-for="(value, key) in item.trace.stage_latency_ms" :key="key">{{ key }}: {{ value }} ms</span>
          </div>
          <div v-for="(candidates, stage) in item.trace.stage_candidates" :key="stage" class="stage">
            <h3>{{ stage }}</h3>
            <div v-for="candidate in candidates" :key="candidate.id" class="candidate">
              <code>{{ candidate.id }}</code>
              <span>BM25 {{ candidate.bm25_score }}</span>
              <span>Vector {{ candidate.vector_score }}</span>
              <span>RRF {{ candidate.rrf_score }}</span>
              <span>Rerank {{ candidate.rerank_score }}</span>
              <small>{{ candidate.retrieval_sources?.join(', ') }}</small>
            </div>
          </div>
          <details>
            <summary>最终上下文与原始 trace</summary>
            <pre>{{ JSON.stringify({ final_context: item.trace.final_context, trace: item.trace }, null, 2) }}</pre>
          </details>
        </article>
        <p v-if="!records.length" class="empty">该租户暂无检索审计记录。</p>
      </section>
    </main>
  </div>
</template>
<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import AppNavbar from '../components/home/AppNavbar.vue'
const tenantId = ref('default'), records = ref<any[]>([]), error = ref('')
async function load() { try { const response = await fetch('/api/knowledge-base/debug/retrievals', { headers: { 'X-Tenant-Id': tenantId.value } }); const body = await response.json(); records.value = body.retrievals || []; error.value = body.error || '' } catch { error.value = 'Unable to load retrieval audits.' } }
watch(tenantId, load); onMounted(load)
</script>
<style scoped>
.debug-page { min-height: 100vh; background: var(--color-bg-base); }
.debug-content { max-width: 1180px; margin: 0 auto; padding: 40px 32px 80px; color: var(--color-text-primary); }
.page-header { display: flex; justify-content: space-between; align-items: flex-end; border-bottom: 1px solid var(--color-border); padding-bottom: 18px; }
.eyebrow { margin: 0; font-size: 12px; font-weight: 500; color: var(--color-text-tertiary); letter-spacing: 0.02em; }
.debug-content h1 { margin: 8px 0 0; font-size: 30px; font-weight: 600; letter-spacing: -0.01em; }
.btn { background: var(--color-bg-card); color: var(--color-text-primary); border: 1px solid var(--color-border); border-radius: var(--radius-md); padding: 8px 14px; font-family: inherit; font-size: 13px; font-weight: 500; cursor: pointer; }
.btn:hover { background: var(--color-bg-hover); }
.tenant-label { display: inline-flex; align-items: center; gap: 8px; margin: 20px 0; font-size: 13px; color: var(--color-text-secondary); font-weight: 500; }
.tenant-label input { padding: 7px 10px; border: 1px solid var(--color-border); border-radius: var(--radius-md); background: var(--color-bg-input); font-family: inherit; font-size: 13px; color: var(--color-text-primary); outline: none; }
.tenant-label input:focus { border-color: var(--color-border-focus); background: var(--color-bg-card); }
.record { border: 1px solid var(--color-border); border-radius: var(--radius-lg); margin: 12px 0; padding: 16px 18px; background: var(--color-bg-card); }
.record header { display: flex; justify-content: space-between; gap: 16px; }
.record header strong { font-weight: 600; font-size: 14px; }
time { font-size: 12px; color: var(--color-text-tertiary); white-space: nowrap; }
.summary, .metrics { display: flex; gap: 6px; flex-wrap: wrap; margin: 12px 0; }
.summary span, .metrics span { background: var(--color-secondary); border-radius: var(--radius-sm); padding: 3px 8px; font-size: 12px; color: var(--color-text-secondary); font-variant-numeric: tabular-nums; }
.summary .refused { background: var(--color-warning-light); color: #b45309; }
.stage { border-top: 1px solid var(--color-border-light); padding: 12px 0; }
.stage h3 { margin: 0 0 8px; font-size: 13px; font-weight: 600; color: var(--color-text-secondary); }
.candidate { display: grid; grid-template-columns: minmax(180px, 1fr) repeat(4, 110px) minmax(90px, .5fr); gap: 8px; padding: 6px 0; border-top: 1px solid var(--color-border-light); font-size: 12px; font-family: var(--font-mono); color: var(--color-text-secondary); }
.candidate code { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--color-text-primary); }
.candidate small { color: var(--color-text-tertiary); }
details { margin-top: 12px; }
summary { cursor: pointer; font-size: 13px; color: var(--color-primary); font-weight: 500; }
pre { white-space: pre-wrap; background: var(--color-muted); border: 1px solid var(--color-border-light); border-radius: var(--radius-md); padding: 12px; margin-top: 8px; font-size: 12px; font-family: var(--font-mono); color: var(--color-text-secondary); overflow-x: auto; }
.error { color: var(--color-error); font-size: 13px; }
.empty { color: var(--color-text-tertiary); font-size: 14px; padding: 20px 0; }
@media (max-width: 760px) {
  .debug-content { padding: 24px 16px; }
  .candidate { grid-template-columns: 1fr 1fr; }
  .candidate code { grid-column: 1 / -1; }
}
</style>
