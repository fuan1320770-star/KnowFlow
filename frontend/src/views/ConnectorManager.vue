<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import AppNavbar from '../components/home/AppNavbar.vue'
import {
  getConnectors,
  getConnectorSyncJobs,
  retryConnectorSyncJob,
  syncConnector,
  type ConnectorDescriptor,
  type ConnectorSyncJob,
} from '../services/api'

const connectors = ref<ConnectorDescriptor[]>([])
const jobs = ref<ConnectorSyncJob[]>([])
const loading = ref(true)
const submitting = ref('')
const message = ref('')
const localDirectory = ref('')
const feishuDocumentId = ref('')
let pollTimer: number | undefined

const readyCount = computed(() => connectors.value.filter((item) => ['ready', 'configured'].includes(item.status)).length)
const hasActiveJobs = computed(() => jobs.value.some((job) => ['queued', 'running'].includes(job.status)))

async function refresh() {
  loading.value = true
  try {
    const [catalog, jobResponse] = await Promise.all([getConnectors(), getConnectorSyncJobs()])
    connectors.value = catalog.connectors || []
    jobs.value = jobResponse.jobs || []
  } finally {
    loading.value = false
  }
}

async function refreshJobs() {
  const response = await getConnectorSyncJobs()
  jobs.value = response.jobs || []
}

async function sync(item: ConnectorDescriptor) {
  if (!item) return
  submitting.value = item.id
  try {
    const response = await syncConnector(item.id, item.id === 'local_files'
      ? { directory: localDirectory.value || undefined, async: true }
      : { document_id: feishuDocumentId.value || undefined, async: true })
    if (response.success && response.job) {
      message.value = `Sync job ${response.job.id} has been queued.`
      await refreshJobs()
    } else {
      message.value = response.error || 'This connector needs configuration before it can sync.'
    }
  } catch (error) {
    message.value = error instanceof Error ? error.message : 'Unable to submit the sync job.'
  } finally {
    submitting.value = ''
  }
}

async function retry(job: ConnectorSyncJob) {
  const response = await retryConnectorSyncJob(job.id)
  message.value = response.success ? `Retry queued for ${job.id}.` : (response.error || 'Unable to retry this job.')
  await refreshJobs()
}

function statusLabel(status: string) {
  return ({ ready: 'Ready', configured: 'Configured', needs_setup: 'Needs setup', queued: 'Queued', running: 'Running', completed: 'Completed', failed: 'Failed' } as Record<string, string>)[status] || status
}

onMounted(async () => {
  await refresh()
  pollTimer = window.setInterval(() => {
    if (hasActiveJobs.value) refreshJobs()
  }, 3000)
})

onBeforeUnmount(() => {
  if (pollTimer) window.clearInterval(pollTimer)
})
</script>

<template>
  <div class="connectors-page">
    <AppNavbar :app-config="{ title: 'Enterprise Knowledge Base' }" />
    <main class="content">
      <header class="hero">
        <div>
          <p class="eyebrow">KNOWLEDGE SOURCES / CONNECTOR CONTROL</p>
          <h1>Data source connectors</h1>
          <p>Ingest, track, retry, and audit every knowledge-source synchronization from one operational view.</p>
        </div>
        <div class="counter"><strong>{{ readyCount }}</strong><span>/ {{ connectors.length }} ready</span></div>
      </header>

      <p v-if="message" class="notice">{{ message }}</p>

      <section class="sync-config">
        <div><b>Local directory</b><p>New, modified, and deleted files are reconciled through checksum-based incremental sync.</p></div>
        <input v-model="localDirectory" placeholder="Optional path, e.g. materials" />
        <button @click="sync(connectors.find((item) => item.id === 'local_files')!)" :disabled="submitting === 'local_files'">{{ submitting === 'local_files' ? 'Submitting...' : 'Sync directory' }}</button>
      </section>

      <section class="sync-config">
        <div><b>Feishu document</b><p>Paste a Docx ID, Wiki token, or document URL. Revision changes are recorded for incremental refresh.</p></div>
        <input v-model="feishuDocumentId" placeholder="Feishu document or Wiki URL" />
        <button @click="sync(connectors.find((item) => item.id === 'feishu_docs')!)" :disabled="!feishuDocumentId.trim() || submitting === 'feishu_docs'">{{ submitting === 'feishu_docs' ? 'Submitting...' : 'Sync Feishu' }}</button>
      </section>

      <section class="catalog">
        <div class="section-title"><span>01</span><h2>Available sources</h2></div>
        <div v-if="loading" class="empty">Loading connector catalog...</div>
        <div v-else class="grid">
          <article v-for="item in connectors" :key="item.id" class="connector">
            <div class="connector-head"><div class="symbol">{{ item.kind === 'collaboration' ? 'C' : item.kind === 'cloud' ? 'D' : 'F' }}</div><div><h3>{{ item.name }}</h3><small>{{ item.id }}</small></div><span class="status" :class="item.status">{{ statusLabel(item.status) }}</span></div>
            <p>{{ item.description }}</p>
            <div class="capabilities"><span v-for="capability in item.capabilities" :key="capability">{{ capability }}</span></div>
            <button class="sync" @click="sync(item)" :disabled="item.status === 'needs_setup' || submitting === item.id">{{ item.status === 'needs_setup' ? 'Configure to sync' : submitting === item.id ? 'Submitting...' : 'Start sync' }}</button>
          </article>
        </div>
      </section>

      <section class="jobs">
        <div class="section-title"><span>02</span><h2>Synchronization jobs</h2></div>
        <div v-if="!jobs.length" class="empty">No synchronization jobs yet.</div>
        <div v-else class="job-list">
          <article v-for="job in jobs.slice(0, 10)" :key="job.id" class="job">
            <div class="job-main"><b>{{ job.connector_id }}</b><small>{{ job.id }}</small><div class="progress"><i :style="{ width: `${job.progress}%` }" /></div></div>
            <span class="status" :class="job.status">{{ statusLabel(job.status) }} {{ job.progress }}%</span>
            <button v-if="job.status === 'failed'" class="retry" @click="retry(job)">Retry</button>
            <p v-if="job.error_message" class="job-error">{{ job.error_message }}</p>
          </article>
        </div>
      </section>
    </main>
  </div>
</template>

<style scoped>
:global(body) { margin: 0; background: #eef2ee; color: #17221b; font-family: Georgia, 'Times New Roman', serif; }
.content { max-width: 1180px; margin: auto; padding: 48px 28px 80px; }.hero { display: flex; justify-content: space-between; gap: 24px; border-bottom: 1px solid #bbc8bc; padding-bottom: 32px; }.eyebrow { color: #3d7458; font: 700 11px ui-monospace, Consolas, monospace; letter-spacing: 1px; } h1 { margin: 12px 0; font-size: 52px; font-weight: 500; }.hero p:not(.eyebrow), .sync-config p, .connector p { color: #637168; font: 14px/1.6 ui-monospace, Consolas, monospace; }.counter { display: flex; align-items: baseline; gap: 8px; color: #637168; font: 12px ui-monospace, Consolas, monospace; }.counter strong { color: #bd5c3c; font: 42px Georgia, serif; }.notice { margin: 20px 0; padding: 12px 16px; border-left: 4px solid #bd5c3c; background: #fffaf0; font: 13px ui-monospace, Consolas, monospace; }
.sync-config, .catalog, .jobs { margin-top: 28px; border: 1px solid #c4d0c4; background: #fbfdf8; padding: 24px; }.sync-config { display: flex; align-items: center; gap: 14px; }.sync-config div { flex: 1; }.sync-config b { font-size: 20px; } input { width: 255px; border: 1px solid #b8c5b8; padding: 11px; background: white; } button { border: 1px solid #3d7458; padding: 10px 14px; background: #3d7458; color: white; cursor: pointer; font: 11px ui-monospace, Consolas, monospace; } button:disabled { opacity: .5; cursor: default; }
.section-title { display: flex; gap: 14px; align-items: baseline; }.section-title span { color: #bd5c3c; font: 12px ui-monospace, Consolas, monospace; }.section-title h2 { margin: 0 0 20px; font-size: 26px; font-weight: 500; }.grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 14px; }.connector, .job { border: 1px solid #d2dcd2; padding: 18px; background: white; }.connector-head { display: flex; align-items: center; gap: 12px; }.symbol { display: grid; place-items: center; width: 32px; height: 32px; background: #dcebe0; color: #3d7458; font-size: 14px; }.connector h3 { margin: 0 0 3px; font-size: 20px; font-weight: 500; }.connector small, .job small { color: #89968e; font: 11px ui-monospace, Consolas, monospace; }.status { margin-left: auto; padding: 5px 8px; font: 11px ui-monospace, Consolas, monospace; background: #dcebe0; color: #35613b; white-space: nowrap; }.status.needs_setup, .status.failed { background: #f2d9c4; color: #884529; }.status.running, .status.queued { background: #e5e8bf; color: #60671d; }.connector p { min-height: 46px; }.capabilities { display: flex; gap: 5px; flex-wrap: wrap; margin: 14px 0; }.capabilities span { padding: 5px 7px; background: #eef2ee; color: #68776d; font: 10px ui-monospace, Consolas, monospace; }.sync, .retry { background: transparent; color: #3d7458; }
.job-list { display: grid; gap: 10px; }.job { display: grid; grid-template-columns: 1fr auto auto; gap: 14px; align-items: center; }.job-main { display: grid; gap: 5px; min-width: 0; }.progress { height: 5px; background: #e8eee8; }.progress i { display: block; height: 100%; background: #3d7458; transition: width .2s ease; }.job-error { grid-column: 1 / -1; margin: 0; color: #884529; font: 12px ui-monospace, Consolas, monospace; }.empty { padding: 28px 0; color: #77857b; font: 13px ui-monospace, Consolas, monospace; }
@media (max-width: 700px) { .content { padding: 28px 16px 50px; }.hero, .sync-config { display: block; }.counter { margin-top: 20px; } input { width: 100%; box-sizing: border-box; margin: 14px 0; }.grid { grid-template-columns: 1fr; }.job { grid-template-columns: 1fr auto; }.job-error { grid-column: 1 / -1; } }
</style>
