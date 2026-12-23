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
:global(body) { margin: 0; background: #f5f1e8; color: #18201c; font-family: Georgia, 'Times New Roman', serif; }
.workspace { max-width: 1180px; margin: 0 auto; padding: 48px 28px 80px; }
.source-link { display: inline-block; margin-top: 18px; color: #bd5c3c; font: 12px ui-monospace, SFMono-Regular, Consolas, monospace; }
.hero { display: flex; justify-content: space-between; gap: 32px; border-bottom: 1px solid #bbc3b6; padding-bottom: 34px; }
.eyebrow { color: #53705e; font: 700 11px/1.2 ui-monospace, SFMono-Regular, Consolas, monospace; letter-spacing: 1.2px; }
h1 { margin: 12px 0 8px; font-size: clamp(38px, 5vw, 68px); font-weight: 500; letter-spacing: 0; }
.subtitle { max-width: 600px; margin: 0; color: #5a665e; font: 16px/1.6 ui-monospace, SFMono-Regular, Consolas, monospace; }
.metrics { display: grid; grid-template-columns: auto auto; align-content: center; gap: 5px 12px; min-width: 130px; color: #647168; font: 12px ui-monospace, SFMono-Regular, Consolas, monospace; }.metrics strong { color: #bd5c3c; font-size: 28px; }
.notice { margin: 20px 0; padding: 12px 16px; border-left: 4px solid #bd5c3c; background: #fffaf0; font: 13px ui-monospace, SFMono-Regular, Consolas, monospace; }
section { margin-top: 30px; padding: 25px; border: 1px solid #c7cec2; background: #fbf8f0; }.panel-heading { display: flex; align-items: center; gap: 14px; }.panel-heading span { color: #bd5c3c; font: 700 12px ui-monospace, SFMono-Regular, Consolas, monospace; }.panel-heading h2 { margin: 0 0 18px; font-size: 24px; font-weight: 500; }
.form-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }.form-grid label { display: grid; gap: 7px; color: #637066; font: 11px ui-monospace, SFMono-Regular, Consolas, monospace; text-transform: uppercase; }.wide { grid-column: 1 / -1; } input, select, textarea { width: 100%; box-sizing: border-box; border: 1px solid #bec8bc; background: #fffdf7; padding: 12px; color: #18201c; font: 15px Georgia, serif; } textarea { resize: vertical; }.primary { margin-top: 18px; border: 0; padding: 12px 20px; background: #bd5c3c; color: white; cursor: pointer; font: 700 12px ui-monospace, SFMono-Regular, Consolas, monospace; }.primary:disabled { opacity: .5; cursor: default; }
.run-card { margin-top: 14px; padding: 20px; border: 1px solid #d1d7cc; background: #fffdf8; }.run-top, .run-bottom { display: flex; align-items: center; gap: 14px; }.run-top { justify-content: space-between; }.run-card h3 { margin: 0 0 4px; font-size: 20px; font-weight: 500; }.run-card p { margin: 0; color: #758178; font: 12px ui-monospace, SFMono-Regular, Consolas, monospace; }.run-input { margin-top: 16px !important; color: #303a34 !important; font: 15px/1.5 Georgia, serif !important; }.status { padding: 5px 8px; font: 11px ui-monospace, SFMono-Regular, Consolas, monospace; background: #e4e9df; }.status.pending_review { background: #f2d9c4; color: #884529; }.status.completed { background: #d7e6d4; color: #35613b; }.status.rejected, .status.cancelled { background: #ead6d4; color: #8a3b34; }.steps { display: flex; gap: 6px; margin: 18px 0; flex-wrap: wrap; }.steps span { padding: 7px 9px; background: #edf0e9; color: #8a958b; font: 11px ui-monospace, SFMono-Regular, Consolas, monospace; }.steps span.completed { background: #d7e6d4; color: #35613b; }.steps span.running { background: #f2d9c4; color: #884529; }.progress { flex: 1; height: 6px; background: #e4e8e0; }.progress i { display: block; height: 100%; background: #53705e; }.run-bottom small { color: #718078; font: 11px ui-monospace, SFMono-Regular, Consolas, monospace; }.actions { display: flex; gap: 6px; margin-left: auto; }.actions button, .text-button { border: 1px solid #aebcaf; padding: 7px 10px; background: transparent; color: #385844; cursor: pointer; font: 11px ui-monospace, SFMono-Regular, Consolas, monospace; }.actions .danger { color: #9a4635; border-color: #d3a99c; }.text-button { margin-left: auto; }.empty { padding: 30px 0; color: #758178; font: 13px ui-monospace, SFMono-Regular, Consolas, monospace; }
@media (max-width: 700px) { .workspace { padding: 28px 16px 50px; }.hero { display: block; }.metrics { margin-top: 24px; }.form-grid { grid-template-columns: 1fr; }.wide { grid-column: auto; } section { padding: 18px; }.run-top, .run-bottom { align-items: flex-start; flex-wrap: wrap; }.progress { flex-basis: 100%; order: 3; }.actions { margin-left: 0; } }
</style>