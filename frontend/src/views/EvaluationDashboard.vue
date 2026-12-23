<template>
  <main class="evaluation-page">
    <header>
      <div><p>RAG EVALUATION</p><h1>Evaluation dashboard</h1></div>
      <button @click="load">Refresh</button>
    </header>
    <p v-if="message" class="message">{{ message }}</p>
    <section v-if="report">
      <p class="meta">Run {{ report.run_id || 'legacy' }} · {{ report.generated_at || 'no timestamp' }} · {{ report.top_k }} results per query</p>
      <table><thead><tr><th>Variant</th><th>Recall@{{ report.top_k }}</th><th>MRR</th><th>nDCG@{{ report.top_k }}</th><th>Context precision</th><th>Context recall</th><th>No-answer</th></tr></thead><tbody><tr v-for="item in report.variants" :key="item.name"><td>{{ item.name }}</td><td>{{ item.summary['chunk_recall@' + report.top_k] }}</td><td>{{ item.summary.mrr }}</td><td>{{ item.summary['ndcg@' + report.top_k] }}</td><td>{{ item.summary.context_precision }}</td><td>{{ item.summary.context_recall }}</td><td>{{ item.summary.no_answer_label_accuracy }}</td></tr></tbody></table>
    </section>
    <section v-if="history.length" class="history"><h2>Run history</h2><table><thead><tr><th>Run</th><th>Time</th><th>Best variant</th><th>Recall</th><th>MRR</th></tr></thead><tbody><tr v-for="entry in history" :key="entry.run_id"><td>{{ entry.run_id }}</td><td>{{ entry.generated_at }}</td><td>{{ best(entry)?.name }}</td><td>{{ best(entry)?.chunk_recall }}</td><td>{{ best(entry)?.mrr }}</td></tr></tbody></table></section>
    <section v-if="failures.length" class="failures"><h2>Failure samples</h2><ul><li v-for="failure in failures" :key="failure.variant + failure.id"><strong>{{ failure.variant }}</strong><span>{{ failure.id }}</span><small>{{ failure.category }}</small></li></ul></section>
  </main>
</template>
<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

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
.evaluation-page{max-width:1180px;margin:auto;padding:48px 24px;color:#15242b}.evaluation-page header{display:flex;align-items:end;justify-content:space-between;border-bottom:1px solid #cbd5dc;padding-bottom:18px}.evaluation-page h1{margin:4px 0;font-size:34px}.evaluation-page header p{margin:0;font:700 12px ui-monospace,monospace;color:#04786d;letter-spacing:1px}.evaluation-page button{background:#04786d;color:#fff;border:0;border-radius:4px;padding:9px 13px}.meta,.message{color:#61747d;font:12px ui-monospace,monospace}section{margin-top:28px}.history,.failures{border-top:1px solid #d4e0e3;padding-top:18px}.history h2,.failures h2{font-size:18px;margin:0}table{border-collapse:collapse;width:100%;margin-top:14px;background:#fff}th,td{padding:12px;border:1px solid #d4e0e3;text-align:left;font-size:13px}th{background:#edf5f3;white-space:nowrap}.failures ul{padding:0;margin:14px 0;list-style:none;border-top:1px solid #d4e0e3}.failures li{display:grid;grid-template-columns:220px 1fr 180px;gap:14px;padding:10px 0;border-bottom:1px solid #d4e0e3;font:13px ui-monospace,monospace}.failures small{color:#61747d}@media(max-width:760px){.evaluation-page{padding:28px 16px;overflow:auto}table{min-width:760px}.failures li{grid-template-columns:1fr;gap:4px}}
</style>
