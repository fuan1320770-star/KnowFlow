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
const expandedDraft = ref<Record<string, boolean>>({})

const pendingReviews = computed(() => runs.value.filter((run) => run.status === 'pending_review'))
const activeRuns = computed(() => runs.value.filter((run) => ['queued', 'running', 'pending_review'].includes(run.status)))
const currentTemplate = computed(() => templates.value.find((item) => item.id === selectedTemplate.value) || null)

const STEP_LABELS: Record<string, string> = {
  intake: '受理',
  retrieve: '检索',
  answer: '回答',
  draft: '起草',
  analyze: '审查分析',
  quality_check: '质量检查',
  human_review: '人工审核',
  approve: '通过',
  revise: '返工',
  reject: '拒绝'
}

const QUALITY_CHECK_LABELS: Record<string, string> = {
  required_sections: '必需章节',
  citations: '引用标记',
  length: '最小长度'
}

function stepLabel(name: string) {
  return STEP_LABELS[name] || name.replace(/_/g, ' ')
}

function templateLabel(template: WorkflowTemplate) {
  return template.display_name ? `${template.display_name}（${template.name}）` : template.name
}

function qualityStatusLabel(status?: string) {
  return ({ passed: '通过', needs_revision: '需要修订', skipped: '未启用' } as Record<string, string>)[status || ''] || status || '-'
}

async function refresh() {
  loading.value = true
  try {
    const [templateResponse, runResponse] = await Promise.all([getWorkflowTemplates(), getWorkflowRuns()])
    templates.value = templateResponse.templates || []
    runs.value = runResponse.runs || []
    if (!templates.value.some((item) => item.id === selectedTemplate.value) && templates.value.length) {
      selectedTemplate.value = templates.value[0].id
    }
  } finally {
    loading.value = false
  }
}

async function startWorkflow() {
  if (!topic.value.trim() || submitting.value) return
  submitting.value = true
  try {
    const response = await createWorkflowRun({
      template_id: selectedTemplate.value,
      name: runName.value,
      input: { topic: topic.value.trim() }
    })
    message.value = response.success ? `工作流已创建（${currentTemplate.value?.display_name || currentTemplate.value?.name || selectedTemplate.value}），等待人工审核` : (response.error || '创建失败')
    if (response.success) {
      topic.value = ''
      runName.value = ''
      await refresh()
    }
  } finally {
    submitting.value = false
  }
}

async function review(run: WorkflowRun, action: 'approve' | 'revise' | 'reject') {
  let comment = ''
  if (action === 'revise') {
    comment = window.prompt('返工意见（会作为修改要求传给模型）', '请补充业务依据后重新生成') ?? ''
  }
  const response = await reviewWorkflowRun(run.id, action, comment)
  message.value = response.success ? `已执行：${stepLabel(action)}` : (response.error || '操作失败')
  if (response.success) await refresh()
}

async function cancel(run: WorkflowRun) {
  const response = await cancelWorkflowRun(run.id)
  message.value = response.success ? '工作流已取消' : (response.error || '取消失败')
  if (response.success) await refresh()
}

function toggleDraft(runId: string) {
  expandedDraft.value = { ...expandedDraft.value, [runId]: !expandedDraft.value[runId] }
}

function statusLabel(status: string) {
  return ({ queued: '排队中', pending_review: '待审核', running: '处理中', completed: '已完成', rejected: '已拒绝', cancelled: '已取消', failed: '执行失败', handoff_failed: '交接失败' } as Record<string, string>)[status] || status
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
          <p class="subtitle">把知识检索、按模板生成和人工决策放进同一条可追踪链路。</p>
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
          <label>流程模板
            <select v-model="selectedTemplate" aria-label="流程模板">
              <option v-for="template in templates" :key="template.id" :value="template.id">{{ templateLabel(template) }}</option>
            </select>
          </label>
          <label>流程名称<input v-model="runName" placeholder="例如：Q3 CRM 方案" /></label>
          <p v-if="currentTemplate" class="template-hint wide">
            <span>{{ currentTemplate.description }}</span>
            <span class="hint-steps">
              <template v-for="(step, index) in currentTemplate.steps" :key="step">
                <i v-if="index > 0">→</i><b>{{ stepLabel(step) }}</b>
              </template>
            </span>
          </p>
          <label class="wide">业务请求<textarea v-model="topic" rows="3" placeholder="描述目标、背景或需要分析的资料" /></label>
        </div>
        <button class="primary" :disabled="!topic.trim() || submitting" @click="startWorkflow">{{ submitting ? '启动中...' : '启动工作流' }}</button>
      </section>

      <section class="runs-panel">
        <div class="panel-heading"><span>02</span><h2>运行实例</h2></div>
        <div v-if="loading" class="empty">正在读取工作流状态...</div>
        <div v-else-if="!runs.length" class="empty">还没有运行实例，从上方启动第一个流程。</div>
        <article v-for="run in runs" v-else :key="run.id" class="run-card">
          <div class="run-top">
            <div>
              <h3>{{ run.name }}</h3>
              <p>{{ run.template_name }} · {{ run.template_id }} · {{ run.id }}</p>
            </div>
            <span class="status" :class="run.status">{{ statusLabel(run.status) }}</span>
          </div>
          <p class="run-input">{{ run.input.topic }}</p>
          <div class="steps">
            <span v-for="step in run.steps" :key="step.name" :class="step.status" :title="step.name">{{ stepLabel(step.name) }}</span>
          </div>

          <div v-if="run.input.quality_check && !run.input.quality_check.skipped" class="quality-panel" :class="run.input.quality_check.status">
            <header>
              <strong>质量检查</strong>
              <span class="quality-status">{{ qualityStatusLabel(run.input.quality_check.status) }}</span>
            </header>
            <ul v-if="run.input.quality_check.checks?.length" class="quality-checks">
              <li v-for="check in run.input.quality_check.checks" :key="check.name" :class="{ passed: check.passed, failed: !check.passed }">
                <b>{{ QUALITY_CHECK_LABELS[check.name] || check.name }}</b>
                <span>{{ check.passed ? '通过' : '未通过' }}</span>
                <small>{{ check.detail }}</small>
              </li>
            </ul>
            <p v-if="run.input.quality_check.issues?.length" class="quality-issues">
              问题：{{ run.input.quality_check.issues.join('；') }}
            </p>
          </div>

          <div v-if="run.input.draft" class="draft-panel">
            <button class="draft-toggle" :aria-expanded="expandedDraft[run.id] ? 'true' : 'false'" @click="toggleDraft(run.id)">
              {{ expandedDraft[run.id] ? '收起生成内容' : '查看生成内容' }}
            </button>
            <pre v-if="expandedDraft[run.id]" class="draft-content">{{ run.input.draft }}</pre>
          </div>

          <div class="run-bottom">
            <div class="progress"><i :style="{ width: `${run.progress}%` }" /></div>
            <small>{{ stepLabel(run.current_step) }} · {{ run.progress }}%</small>
            <div v-if="run.status === 'pending_review'" class="actions">
              <button @click="review(run, 'approve')">通过</button>
              <button @click="review(run, 'revise')">返工</button>
              <button class="danger" @click="review(run, 'reject')">拒绝</button>
            </div>
            <button v-else-if="run.status === 'running'" class="text-button" @click="cancel(run)">取消</button>
          </div>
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
.template-hint { margin: 0; display: grid; gap: 8px; padding: 10px 12px; border: 1px dashed var(--color-border); border-radius: var(--radius-md); color: var(--color-text-secondary); font-size: 13px; line-height: 1.55; }
.hint-steps { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; font-size: 12px; color: var(--color-text-tertiary); }
.hint-steps b { padding: 2px 8px; border-radius: var(--radius-full); background: var(--color-secondary); color: var(--color-text-secondary); font-weight: 500; }
.hint-steps i { font-style: normal; color: var(--color-text-muted); }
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
.status.pending_review { background: var(--color-warning-light); color: var(--color-warning-dark, #b45309); }
.status.completed { background: var(--color-success-light); color: var(--color-success-dark, #15803d); }
.status.rejected, .status.cancelled, .status.failed, .status.handoff_failed { background: var(--color-error-light); color: var(--color-error-dark, #b91c1c); }
.status.running, .status.queued { background: var(--color-primary-light); color: var(--color-primary); }
.steps { display: flex; gap: 6px; margin: 16px 0; flex-wrap: wrap; }
.steps span { padding: 5px 10px; border-radius: var(--radius-full); background: var(--color-secondary); color: var(--color-text-tertiary); font-size: 12px; }
.steps span.completed { background: var(--color-success-light); color: var(--color-success-dark, #15803d); }
.steps span.running { background: var(--color-primary-light); color: var(--color-primary); }
.quality-panel { margin: 4px 0 14px; padding: 12px 14px; border: 1px solid var(--color-border); border-radius: var(--radius-md); background: var(--color-bg-subtle, var(--color-muted)); }
.quality-panel.passed { border-color: var(--color-success-light); }
.quality-panel.needs_revision { border-color: var(--color-warning-light); }
.quality-panel header { display: flex; align-items: center; justify-content: space-between; font-size: 13px; }
.quality-status { font-weight: 500; color: var(--color-text-secondary); }
.quality-checks { list-style: none; margin: 10px 0 0; padding: 0; display: grid; gap: 6px; }
.quality-checks li { display: grid; grid-template-columns: 90px 56px 1fr; gap: 10px; align-items: baseline; font-size: 12px; }
.quality-checks li b { font-weight: 500; color: var(--color-text-primary); }
.quality-checks li span { font-weight: 500; }
.quality-checks li.passed span { color: var(--color-success-dark, #15803d); }
.quality-checks li.failed span { color: var(--color-warning-dark, #b45309); }
.quality-checks li small { color: var(--color-text-tertiary); }
.quality-issues { margin: 8px 0 0; font-size: 12px; color: var(--color-warning-dark, #b45309); line-height: 1.55; }
.draft-panel { margin-bottom: 12px; }
.draft-toggle { border: 1px solid var(--color-border); border-radius: var(--radius-md); padding: 6px 12px; background: var(--color-bg-card); color: var(--color-text-primary); cursor: pointer; font-family: inherit; font-size: 13px; font-weight: 500; }
.draft-toggle:hover { background: var(--color-bg-hover); }
.draft-content { margin: 10px 0 0; padding: 14px; max-height: 420px; overflow: auto; white-space: pre-wrap; word-break: break-word; border: 1px solid var(--color-border); border-radius: var(--radius-md); background: var(--color-bg-input); color: var(--color-text-primary); font-family: var(--font-mono, ui-monospace, monospace); font-size: 12px; line-height: 1.65; }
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
  .quality-checks li { grid-template-columns: 1fr; gap: 2px; }
}
</style>
