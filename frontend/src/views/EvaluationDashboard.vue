<template>
  <div class="evaluation-page">
    <AppNavbar :app-config="{ title: '检索评测' }" />
    <main class="evaluation-content">
      <header class="page-header">
        <div>
          <p class="eyebrow">检索评测</p>
          <h1>评测看板</h1>
        </div>
        <button class="btn" @click="load">刷新</button>
      </header>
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
import { computed, onMounted, ref } from 'vue'
import AppNavbar from '../components/home/AppNavbar.vue'

const report = ref<any>(null), history = ref<any[]>([]), message = ref('')
const best = (entry: any) => [...(entry.variants || [])].sort((a, b) => (b.chunk_recall || 0) - (a.chunk_recall || 0))[0]
const failures = computed(() => (report.value?.variants || []).flatMap((variant: any) => variant.results.filter((item: any) => !item.negative_case && !item.chunk_hit).slice(0, 5).map((item: any) => ({ variant: variant.name, ...item }))))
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
.btn { background: var(--color-bg-card); color: var(--color-text-primary); border: 1px solid var(--color-border); border-radius: var(--radius-md); padding: 8px 14px; font-family: inherit; font-size: 13px; font-weight: 500; cursor: pointer; }
.btn:hover { background: var(--color-bg-hover); }
.meta, .message { color: var(--color-text-tertiary); font-size: 13px; margin-top: 12px; }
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
@media (max-width: 760px) {
  .evaluation-content { padding: 24px 16px; }
  table { min-width: 760px; }
  .failures li { grid-template-columns: 1fr; gap: 4px; }
}
</style>
