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
.content { max-width: 1180px; margin: auto; padding: 40px 32px 80px; }
.hero { display: flex; justify-content: space-between; gap: 24px; border-bottom: 1px solid var(--color-border); padding-bottom: 26px; }
.eyebrow { color: var(--color-text-tertiary); font-size: 12px; font-weight: 500; letter-spacing: 0.02em; }
h1 { margin: 10px 0; font-size: 30px; font-weight: 600; letter-spacing: -0.01em; color: var(--color-text-primary); }
.hero p:not(.eyebrow), .sync-config p, .connector p { color: var(--color-text-secondary); font-size: 14px; line-height: 1.6; }
.counter { display: flex; align-items: baseline; gap: 8px; color: var(--color-text-tertiary); font-size: 13px; white-space: nowrap; }
.counter strong { color: var(--color-text-primary); font-size: 34px; font-weight: 600; font-variant-numeric: tabular-nums; }
.notice { margin: 20px 0; padding: 12px 16px; border-left: 3px solid var(--color-primary); background: var(--color-primary-light); color: var(--color-text-primary); font-size: 13px; border-radius: 0 var(--radius-md) var(--radius-md) 0; }
.sync-config, .catalog, .jobs { margin-top: 20px; border: 1px solid var(--color-border); border-radius: var(--radius-lg); background: var(--color-bg-card); padding: 22px; }
.sync-config { display: flex; align-items: center; gap: 14px; }
.sync-config div { flex: 1; }
.sync-config b { font-size: 15px; font-weight: 600; color: var(--color-text-primary); }
.sync-config p { margin: 4px 0 0; font-size: 13px; }
input { width: 255px; border: 1px solid var(--color-border); border-radius: var(--radius-md); padding: 9px 12px; background: var(--color-bg-input); color: var(--color-text-primary); font-family: inherit; font-size: 14px; outline: none; }
input:focus { border-color: var(--color-border-focus); background: var(--color-bg-card); }
button { border: 1px solid transparent; border-radius: var(--radius-md); padding: 9px 14px; background: var(--color-primary); color: var(--color-primary-foreground); cursor: pointer; font-family: inherit; font-size: 13px; font-weight: 500; white-space: nowrap; transition: background-color 150ms ease; }
button:hover:not(:disabled) { background: var(--color-primary-hover); }
button:disabled { opacity: 0.5; cursor: default; }
.section-title { display: flex; gap: 10px; align-items: baseline; }
.section-title span { color: var(--color-text-muted); font-size: 12px; font-variant-numeric: tabular-nums; }
.section-title h2 { margin: 0 0 18px; font-size: 17px; font-weight: 600; color: var(--color-text-primary); }
.grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 12px; }
.connector, .job { border: 1px solid var(--color-border); border-radius: var(--radius-lg); padding: 18px; background: var(--color-bg-card); }
.connector-head { display: flex; align-items: center; gap: 12px; }
.symbol { display: grid; place-items: center; width: 32px; height: 32px; border-radius: var(--radius-md); background: var(--color-primary-light); color: var(--color-primary); font-size: 14px; font-weight: 600; }
.connector h3 { margin: 0 0 2px; font-size: 15px; font-weight: 600; color: var(--color-text-primary); }
.connector small, .job small { color: var(--color-text-tertiary); font-size: 12px; }
.status { margin-left: auto; padding: 3px 9px; border-radius: var(--radius-full); font-size: 12px; font-weight: 500; background: var(--color-success-light); color: #15803d; white-space: nowrap; }
.status.needs_setup, .status.failed { background: var(--color-error-light); color: #b91c1c; }
.status.running, .status.queued { background: var(--color-primary-light); color: var(--color-primary); }
.connector p { min-height: 44px; font-size: 13px; }
.capabilities { display: flex; gap: 5px; flex-wrap: wrap; margin: 12px 0; }
.capabilities span { padding: 3px 8px; border-radius: var(--radius-sm); background: var(--color-secondary); color: var(--color-text-secondary); font-size: 12px; }
.sync, .retry { background: var(--color-bg-card); color: var(--color-text-primary); border-color: var(--color-border); width: 100%; }
.sync:hover:not(:disabled), .retry:hover:not(:disabled) { background: var(--color-bg-hover); }
.retry { width: auto; }
.job-list { display: grid; gap: 10px; }
.job { display: grid; grid-template-columns: 1fr auto auto; gap: 14px; align-items: center; padding: 14px 16px; }
.job-main { display: grid; gap: 6px; min-width: 0; }
.job-main b { font-weight: 600; font-size: 14px; color: var(--color-text-primary); }
.progress { height: 4px; border-radius: var(--radius-full); background: var(--color-secondary); overflow: hidden; }
.progress i { display: block; height: 100%; background: var(--color-primary); transition: width .2s ease; }
.job-error { grid-column: 1 / -1; margin: 0; color: var(--color-error); font-size: 12px; }
.empty { padding: 24px 0; color: var(--color-text-tertiary); font-size: 14px; }
@media (max-width: 700px) {
  .content { padding: 24px 16px 50px; }
  .hero, .sync-config { display: block; }
  .counter { margin-top: 16px; }
  .sync-config input { width: 100%; box-sizing: border-box; margin: 12px 0; }
  .grid { grid-template-columns: 1fr; }
  .job { grid-template-columns: 1fr auto; }
  .job-error { grid-column: 1 / -1; }
}
</style>
