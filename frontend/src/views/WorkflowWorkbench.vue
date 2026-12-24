<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import AppNavbar from '../components/home/AppNavbar.vue'
import {
  cancelWorkflowRun,
  createWorkflowRun,
  getWorkflowRuns,
  getWorkflowTemplates,
  reviewWorkflowRun,
  type WorkflowRun,
  type WorkflowTemplate
} from '../services/api'

const templates = ref<WorkflowTemplate[]>([])
const runs = ref<WorkflowRun[]>([])
const selectedTemplate = ref('solution_proposal')
const runName = ref('')
const topic = ref('')
const loading = ref(true)
const submitting = ref(false)
const message = ref('')

const pendingReviews = computed(() => runs.value.filter((run) => run.status === 'pending_review'))
const activeRuns = computed(() => runs.value.filter((run) => ['queued', 'running', 'pending_review'].includes(run.status)))

async function refresh() {
  loading.value = true
  const [templateResponse, runResponse] = await Promise.all([getWorkflowTemplates(), getWorkflowRuns()])
  templates.value = templateResponse.templates || []
  runs.value = runResponse.runs || []
  loading.value = false
}

async function startWorkflow() {
  if (!topic.value.trim() || submitting.value) return
  submitting.value = true
  const response = await createWorkflowRun({
    template_id: selectedTemplate.value,
    name: runName.value,
    input: { topic: topic.value.trim() }
  })
  message.value = response.success ? '工作流已创建，等待人工审核' : (response.error || '创建失败')
  if (response.success) {
    topic.value = ''
    runName.value = ''
    await refresh()
  }
  submitting.value = false
}

async function review(run: WorkflowRun, action: 'approve' | 'revise' | 'reject') {
  const comment = action === 'revise' ? '请补充业务依据后重新生成' : ''
  const response = await reviewWorkflowRun(run.id, action, comment)
  message.value = response.success ? `已执行 ${action}` : (response.error || '操作失败')
  if (response.success) await refresh()
}

async function cancel(run: WorkflowRun) {
  const response = await cancelWorkflowRun(run.id)
  message.value = response.success ? '工作流已取消' : (response.error || '取消失败')
  if (response.success) await refresh()
}

function statusLabel(status: string) {
  return ({ queued: '排队中', pending_review: '待审核', running: '处理中', completed: '已完成', rejected: '已拒绝', cancelled: '已取消', failed: '执行失败' } as Record<string, string>)[status] || status
}

onMounted(refresh)
</script>

<template>
  <div class="workbench">
    <AppNavbar :app-config="{ title: '企业工作流' }" />
    <main class="workspace">
      <header class="hero">
        <div>
          <p class="eyebrow">ENTERPRISE OPERATIONS / CONTROL ROOM</p>
          <h1>工作流编排台</h1>
          <p class="subtitle">把知识检索、Agent 处理和人工决策放进同一条可追踪链路。</p>
          <RouterLink class="source-link" to="/connectors">管理数据源 Connector →</RouterLink>
        </div>
        <div class="metrics">
          <strong>{{ activeRuns.length }}</strong><span>运行中</span>
          <strong>{{ pendingReviews.length }}</strong><span>待审核</span>
        </div>
      </header>

      <p v-if="message" class="notice">{{ message }}</p>

      <section class="create-panel">
        <div class="panel-heading"><span>01</span><h2>启动业务流程</h2></div>
        <div class="form-grid">
          <label>流程模板<select v-model="selectedTemplate"><option v-for="template in templates" :key="template.id" :value="template.id">{{ template.name }}</option></select></label>
          <label>流程名称<input v-model="runName" placeholder="例如：Q3 CRM 方案" /></label>
          <label class="wide">业务请求<textarea v-model="topic" rows="3" placeholder="描述目标、背景或需要分析的资料"></textarea></label>
        </div>
        <button class="primary" :disabled="!topic.trim() || submitting" @click="startWorkflow">{{ submitting ? '启动中...' : '启动工作流' }}</button>
      </section>

      <section class="runs-panel">
        <div class="panel-heading"><span>02</span><h2>运行实例</h2></div>
        <div v-if="loading" class="empty">正在读取工作流状态...</div>
        <div v-else-if="!runs.length" class="empty">还没有运行实例，从上方启动第一个流程。</div>
        <article v-for="run in runs" v-else :key="run.id" class="run-card">
          <div class="run-top"><div><h3>{{ run.name }}</h3><p>{{ run.template_name }} · {{ run.id }}</p></div><span class="status" :class="run.status">{{ statusLabel(run.status) }}</span></div>
          <p class="run-input">{{ run.input.topic }}</p>
          <div class="steps"><span v-for="step in run.steps" :key="step.name" :class="step.status">{{ step.name.replace('_', ' ') }}</span></div>
          <div class="run-bottom"><div class="progress"><i :style="{ width: `${run.progress}%` }"></i></div><small>{{ run.current_step }} · {{ run.progress }}%</small><div class="actions" v-if="run.status === 'pending_review'"><button @click="review(run, 'approve')">通过</button><button @click="review(run, 'revise')">返工</button><button class="danger" @click="review(run, 'reject')">拒绝</button></div><button v-else-if="run.status === 'running'" class="text-button" @click="cancel(run)">取消</button></div>
        </article>
      </section>
    </main>
  </div>
</template>

<style scoped>
.workspace { max-width: 1180px; margin: 0 auto; padding: 40px 32px 80px; }
.source-link { display: inline-block; margin-top: 14px; color: var(--color-primary); font-size: 13px; font-weight: 500; text-decoration: none; }
.source-link:hover { text-decoration: underline; }
.hero { display: flex; justify-content: space-between; gap: 32px; border-bottom: 1px solid var(--color-border); padding-bottom: 28px; }
.eyebrow { color: var(--color-text-tertiary); font-size: 12px; font-weight: 500; letter-spacing: 0.02em; }
h1 { margin: 10px 0 8px; font-size: 30px; font-weight: 600; letter-spacing: -0.01em; color: var(--color-text-primary); }
.subtitle { max-width: 600px; margin: 0; color: var(--color-text-secondary); font-size: 15px; line-height: 1.6; }
.metrics { display: grid; grid-template-columns: auto auto; align-content: center; gap: 4px 12px; min-width: 120px; color: var(--color-text-tertiary); font-size: 13px; }
.metrics strong { color: var(--color-text-primary); font-size: 26px; font-weight: 600; font-variant-numeric: tabular-nums; }
.notice { margin: 20px 0; padding: 12px 16px; border-left: 3px solid var(--color-primary); background: var(--color-primary-light); color: var(--color-text-primary); font-size: 13px; border-radius: 0 var(--radius-md) var(--radius-md) 0; }
section { margin-top: 24px; padding: 24px; border: 1px solid var(--color-border); border-radius: var(--radius-lg); background: var(--color-bg-card); }
.panel-heading { display: flex; align-items: center; gap: 10px; }
.panel-heading span { color: var(--color-text-muted); font-size: 12px; font-weight: 500; font-variant-numeric: tabular-nums; }
.panel-heading h2 { margin: 0 0 18px; font-size: 17px; font-weight: 600; color: var(--color-text-primary); }
.form-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
.form-grid label { display: grid; gap: 6px; color: var(--color-text-secondary); font-size: 13px; font-weight: 500; }
.wide { grid-column: 1 / -1; }
input, select, textarea { width: 100%; box-sizing: border-box; border: 1px solid var(--color-border); border-radius: var(--radius-md); background: var(--color-bg-input); padding: 10px 12px; color: var(--color-text-primary); font-family: inherit; font-size: 14px; outline: none; transition: border-color 150ms ease, background-color 150ms ease; }
input:focus, select:focus, textarea:focus { border-color: var(--color-border-focus); background: var(--color-bg-card); }
textarea { resize: vertical; }
.primary { margin-top: 18px; border: 0; border-radius: var(--radius-md); padding: 10px 18px; background: var(--color-primary); color: var(--color-primary-foreground); cursor: pointer; font-family: inherit; font-size: 14px; font-weight: 500; transition: background-color 150ms ease; }
.primary:hover:not(:disabled) { background: var(--color-primary-hover); }
.primary:disabled { opacity: 0.5; cursor: default; }
.run-card { margin-top: 12px; padding: 18px; border: 1px solid var(--color-border); border-radius: var(--radius-lg); background: var(--color-bg-card); }
.run-top, .run-bottom { display: flex; align-items: center; gap: 14px; }
.run-top { justify-content: space-between; }
.run-card h3 { margin: 0 0 4px; font-size: 16px; font-weight: 600; color: var(--color-text-primary); }
.run-card p { margin: 0; color: var(--color-text-tertiary); font-size: 12px; }
.run-input { margin-top: 14px !important; color: var(--color-text-secondary) !important; font-size: 14px; line-height: 1.55; }
.status { padding: 3px 9px; border-radius: var(--radius-full); font-size: 12px; font-weight: 500; background: var(--color-secondary); color: var(--color-text-secondary); white-space: nowrap; }
.status.pending_review { background: var(--color-warning-light); color: #b45309; }
.status.completed { background: var(--color-success-light); color: #15803d; }
.status.rejected, .status.cancelled, .status.failed { background: var(--color-error-light); color: #b91c1c; }
.status.running, .status.queued { background: var(--color-primary-light); color: var(--color-primary); }
.steps { display: flex; gap: 6px; margin: 16px 0; flex-wrap: wrap; }
.steps span { padding: 5px 10px; border-radius: var(--radius-full); background: var(--color-secondary); color: var(--color-text-tertiary); font-size: 12px; }
.steps span.completed { background: var(--color-success-light); color: #15803d; }
.steps span.running { background: var(--color-primary-light); color: var(--color-primary); }
.progress { flex: 1; height: 5px; border-radius: var(--radius-full); background: var(--color-secondary); overflow: hidden; }
.progress i { display: block; height: 100%; border-radius: inherit; background: var(--color-primary); transition: width 200ms ease; }
.run-bottom small { color: var(--color-text-tertiary); font-size: 12px; font-variant-numeric: tabular-nums; }
.actions { display: flex; gap: 6px; margin-left: auto; }
.actions button, .text-button { border: 1px solid var(--color-border); border-radius: var(--radius-md); padding: 6px 12px; background: var(--color-bg-card); color: var(--color-text-primary); cursor: pointer; font-family: inherit; font-size: 13px; font-weight: 500; transition: background-color 150ms ease, border-color 150ms ease; }
.actions button:hover, .text-button:hover { background: var(--color-bg-hover); }
.actions button:first-child { border-color: transparent; background: var(--color-primary); color: var(--color-primary-foreground); }
.actions button:first-child:hover { background: var(--color-primary-hover); }
.actions .danger { color: var(--color-error); border-color: var(--color-border); background: var(--color-bg-card); }
.actions .danger:hover { background: var(--color-error-light); }
.text-button { margin-left: auto; }
.empty { padding: 26px 0; color: var(--color-text-tertiary); font-size: 14px; }
@media (max-width: 700px) {
  .workspace { padding: 24px 16px 50px; }
  .hero { display: block; }
  .metrics { margin-top: 20px; }
  .form-grid { grid-template-columns: 1fr; }
  .wide { grid-column: auto; }
  section { padding: 18px; }
  .run-top, .run-bottom { align-items: flex-start; flex-wrap: wrap; }
  .progress { flex-basis: 100%; order: 3; }
  .actions { margin-left: 0; }
}
</style>
