<template>
  <div class="workspace-page">
    <AppNavbar :app-config="{ title: '团队空间' }" />
    <main class="ws-main">
      <header class="ws-hero">
        <div>
          <p class="eyebrow">TEAM WORKSPACE</p>
          <h1>{{ store.current?.name || '我的空间' }}</h1>
          <p class="subtitle">
            {{ store.current?.description || '在同一空间内组织知识库、写作任务、大纲审批与文章产物。' }}
          </p>
        </div>
        <div class="ws-identity">
          <span v-if="store.user" class="who">{{ store.user.display_name || store.user.user_id }}<em v-if="store.user.is_admin"> · 管理员</em></span>
          <span v-else class="who muted">未登录会话（本地模式）</span>
          <span v-if="store.current?.member_role" class="role-chip">{{ roleLabel(store.current.member_role) }}</span>
        </div>
      </header>

      <p v-if="store.error" class="notice error" role="alert">{{ store.error }}</p>

      <nav class="ws-tabs" role="tablist">
        <button role="tab" :aria-selected="tab === 'tasks'" :class="{ active: tab === 'tasks' }" @click="tab = 'tasks'">写作任务 <b>{{ tasksTotal }}</b></button>
        <button role="tab" :aria-selected="tab === 'approvals'" :class="{ active: tab === 'approvals' }" @click="tab = 'approvals'">待审批 <b v-if="approvals.length">{{ approvals.length }}</b></button>
        <button role="tab" :aria-selected="tab === 'members'" :class="{ active: tab === 'members' }" @click="tab = 'members'">成员</button>
        <button role="tab" :aria-selected="tab === 'usage'" :class="{ active: tab === 'usage' }" @click="tab = 'usage'">用量</button>
      </nav>

      <p v-if="message" class="notice" role="status">{{ message }}</p>

      <!-- 写作任务 -->
      <section v-if="tab === 'tasks'" class="panel">
        <div class="filters">
          <input v-model="keyword" type="search" placeholder="搜索任务/负责人/标题" aria-label="搜索任务" @keydown.enter="loadTasks(1)" />
          <select v-model="statusFilter" aria-label="按状态筛选" @change="loadTasks(1)">
            <option value="">全部状态</option>
            <option value="running">运行中</option>
            <option value="interrupted">待审批</option>
            <option value="completed">已完成</option>
            <option value="failed">失败</option>
            <option value="cancelled">已取消</option>
          </select>
          <select v-model="engineFilter" aria-label="按引擎筛选" @change="loadTasks(1)">
            <option value="">全部引擎</option>
            <option value="temporal">Temporal</option>
            <option value="python">Python</option>
          </select>
          <button type="button" class="primary" :disabled="tasksLoading" @click="loadTasks(1)">{{ tasksLoading ? '加载中…' : '查询' }}</button>
          <router-link v-if="store.canCreate" class="ghost-link" to="/">＋ 新建写作任务</router-link>
        </div>
        <div v-if="tasksLoading" class="empty">正在读取任务…</div>
        <div v-else-if="!tasks.length" class="empty">该空间暂无任务。{{ store.canCreate ? '从首页发起第一个写作任务。' : '' }}</div>
        <table v-else class="task-table">
          <thead>
            <tr><th>任务</th><th>状态</th><th>引擎</th><th>负责人</th><th>进度</th><th>更新时间</th><th></th></tr>
          </thead>
          <tbody>
            <tr v-for="item in tasks" :key="item.task_id">
              <td>
                <strong class="task-name">{{ item.name || item.task_id }}</strong>
                <small class="mono">{{ item.task_id }}</small>
              </td>
              <td><span class="status" :class="statusOf(item)">{{ statusLabel(statusOf(item)) }}</span></td>
              <td class="mono">{{ item.engine || 'python' }}</td>
              <td class="mono">{{ item.owner_id || '—' }}</td>
              <td>
                <div class="progress"><i :style="{ width: `${Number(item.progress || 0)}%` }"></i></div>
                <small class="mono">{{ item.current_stage || '—' }} · {{ Number(item.progress || 0) }}%</small>
              </td>
              <td class="mono small">{{ shortTime(item.updated_at) }}</td>
              <td class="actions">
                <router-link :to="`/generate/${item.task_id}`" class="row-link">打开</router-link>
                <router-link v-if="item.pending_approval_round" :to="`/generate/${item.task_id}`" class="row-link accent">去审批</router-link>
              </td>
            </tr>
          </tbody>
        </table>
        <div v-if="pages > 1" class="pager">
          <button type="button" :disabled="page <= 1" @click="loadTasks(page - 1)">上一页</button>
          <span>{{ page }} / {{ pages }}</span>
          <button type="button" :disabled="page >= pages" @click="loadTasks(page + 1)">下一页</button>
        </div>
      </section>

      <!-- 待审批 -->
      <section v-if="tab === 'approvals'" class="panel">
        <div v-if="approvalsLoading" class="empty">正在读取待审批任务…</div>
        <div v-else-if="!approvals.length" class="empty">当前没有待审批的大纲。</div>
        <div v-else>
          <p v-if="!canApprove" class="notice warn">你在当前空间的角色为「{{ roleLabel(store.current?.member_role || 'member') }}」，没有审批权限，可查看或转交审批者处理。</p>
          <article v-for="item in approvals" :key="item.task_id" class="approval-card">
            <div>
              <h3>{{ item.name || item.task_id }}</h3>
              <p class="mono">{{ item.task_id }} · 负责人 {{ item.owner_id || '—' }} · 第 {{ item.pending_approval_round }} 轮大纲确认</p>
            </div>
            <div class="approval-actions">
              <router-link :to="`/generate/${item.task_id}`" class="row-link">查看大纲</router-link>
            </div>
          </article>
        </div>
      </section>

      <!-- 成员 -->
      <section v-if="tab === 'members'" class="panel">
        <h2>成员管理</h2>
        <p v-if="!canManageMembers" class="notice warn">仅空间管理员可添加/移出成员。</p>
        <form v-if="canManageMembers" class="member-form" @submit.prevent="addMember">
          <input v-model="memberUserId" placeholder="用户 ID（飞书 union_id / open_id 或平台用户）" aria-label="成员用户 ID" />
          <select v-model="memberRole" aria-label="成员角色">
            <option value="creator">创作者 creator（可建/写/取消）</option>
            <option value="approver">审批者 approver（可审批）</option>
            <option value="member">成员 member（只读）</option>
            <option value="admin">管理员 admin（全权）</option>
          </select>
          <button type="submit" class="primary" :disabled="!memberUserId.trim() || memberBusy">添加 / 更新</button>
        </form>
        <div v-if="membersLoading" class="empty">正在读取成员…</div>
        <div v-else-if="!members.length" class="empty">暂无成员。</div>
        <table v-else class="member-table">
          <thead><tr><th>用户</th><th>角色</th><th>来源</th><th>状态</th><th></th></tr></thead>
          <tbody>
            <tr v-for="m in members" :key="m.user_id">
              <td class="mono">{{ m.user_id }}</td>
              <td><span class="role-chip">{{ roleLabel(m.role) }}</span></td>
              <td class="mono small">{{ m.source || 'manual' }}</td>
              <td class="mono small">{{ m.status || 'active' }}</td>
              <td>
                <button v-if="canManageMembers" type="button" class="row-link danger" :disabled="memberBusy" @click="removeMember(m.user_id)">移出</button>
              </td>
            </tr>
          </tbody>
        </table>
        <p v-if="canManageMembers && store.isAdmin" class="hint">
          飞书组织架构同步：<button type="button" class="ghost" :disabled="syncing" @click="runFeishuSync">{{ syncing ? '同步中…' : '从飞书同步部门与成员' }}</button>
        </p>
      </section>

      <!-- 用量 -->
      <section v-if="tab === 'usage'" class="panel">
        <div v-if="usageLoading" class="empty">正在汇总空间用量…</div>
        <div v-else-if="usageError" class="empty">{{ usageError }}</div>
        <template v-else-if="usage">
          <div class="metrics">
            <div><strong>{{ usage.tasks }}</strong><span>任务总数</span></div>
            <div><strong>{{ usage.members }}</strong><span>成员</span></div>
            <div><strong>{{ usage.llm_calls }}</strong><span>模型调用</span></div>
            <div><strong>{{ usage.degraded_llm_calls }}</strong><span>降级调用</span></div>
            <div><strong>${{ Number(usage.cost_usd || 0).toFixed(4) }}</strong><span>估算成本</span></div>
          </div>
          <h3>任务终态分布</h3>
          <div v-if="Object.keys(usage.terminal_by_status || {}).length" class="chips">
            <span v-for="(count, status) in usage.terminal_by_status" :key="status" class="status" :class="String(status)">{{ statusLabel(String(status)) }} · {{ count }}</span>
          </div>
          <p v-else class="empty">暂无任务。</p>
          <h3>按成员用量</h3>
          <table v-if="Object.keys(usage.by_owner || {}).length" class="member-table">
            <thead><tr><th>成员</th><th>模型调用</th><th>降级</th><th>成本 (USD)</th></tr></thead>
            <tbody>
              <tr v-for="(row, owner) in usage.by_owner" :key="owner">
                <td class="mono">{{ owner }}</td><td class="mono">{{ row.calls }}</td><td class="mono">{{ row.degraded }}</td><td class="mono">${{ Number(row.cost_usd || 0).toFixed(4) }}</td>
              </tr>
            </tbody>
          </table>
          <p v-else class="empty">暂无模型调用记录。</p>
        </template>
      </section>
    </main>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import AppNavbar from '../components/home/AppNavbar.vue'
import { useWorkspaceStore } from '../stores/workspace'
import * as api from '../services/api'

const store = useWorkspaceStore()
const tab = ref<'tasks' | 'approvals' | 'members' | 'usage'>('tasks')
const message = ref('')

// ── 任务列表 ──
const tasks = ref<api.WorkspaceTaskItem[]>([])
const tasksTotal = ref(0)
const tasksLoading = ref(false)
const page = ref(1)
const pages = ref(1)
const keyword = ref('')
const statusFilter = ref('')
const engineFilter = ref('')

// ── 待审批 ──
const approvals = ref<api.WorkspaceApprovalItem[]>([])
const approvalsLoading = ref(false)
const canApprove = ref(false)

// ── 成员 ──
const members = ref<api.WorkspaceMember[]>([])
const membersLoading = ref(false)
const memberBusy = ref(false)
const memberUserId = ref('')
const memberRole = ref('creator')
const syncing = ref(false)

// ── 用量 ──
const usage = ref<api.WorkspaceUsageSummary | null>(null)
const usageLoading = ref(false)
const usageError = ref('')

const ROLE_LABELS: Record<string, string> = { admin: '管理员', creator: '创作者', approver: '审批者', member: '成员' }
function roleLabel(role: string) { return ROLE_LABELS[role] || role }
const STATUS_LABELS: Record<string, string> = {
  queued: '排队中', submitted: '已提交', running: '运行中', interrupted: '待审批', waiting_approval: '待审批',
  completed: '已完成', failed: '失败', failed_terminal: '失败', cancelled: '已取消', canceled: '已取消', handoff_failed: '交接失败',
}
function statusLabel(status: string) { return STATUS_LABELS[status] || status }
function statusOf(item: api.WorkspaceTaskItem) { return String(item.settlement?.status || item.status || 'unknown') }
function shortTime(value?: string) { return value ? value.replace('T', ' ').slice(0, 19) : '—' }

const canManageMembers = computed(() => store.isAdmin || store.currentPermissions.includes('workspace:admin'))

async function loadTasks(targetPage = page.value) {
  if (!store.currentId) { tasks.value = []; tasksTotal.value = 0; return }
  tasksLoading.value = true
  try {
    const resp = await api.listWorkspaceTasks(store.currentId, {
      status: statusFilter.value, engine: engineFilter.value, keyword: keyword.value.trim(),
      page: targetPage, page_size: 20,
    })
    if (resp.success) {
      tasks.value = resp.items || []
      tasksTotal.value = resp.total || 0
      page.value = resp.page || targetPage
      pages.value = resp.pages || 1
    } else {
      tasks.value = []
      message.value = resp.error || '加载任务失败（可能已无该空间访问权限）'
    }
  } finally {
    tasksLoading.value = false
  }
}

async function loadApprovals() {
  if (!store.currentId) { approvals.value = []; return }
  approvalsLoading.value = true
  try {
    const resp = await api.listWorkspaceApprovals(store.currentId)
    if (resp.success) {
      approvals.value = resp.items || []
      canApprove.value = Boolean(resp.can_approve)
    } else {
      approvals.value = []
      message.value = resp.error || '加载待审批失败'
    }
  } finally {
    approvalsLoading.value = false
  }
}

async function loadMembers() {
  if (!store.currentId) { members.value = []; return }
  membersLoading.value = true
  try {
    const resp = await api.listWorkspaceMembers(store.currentId)
    members.value = resp.success ? (resp.members || []) : []
    if (!resp.success) message.value = resp.error || '加载成员失败'
  } finally {
    membersLoading.value = false
  }
}

async function loadUsage() {
  if (!store.currentId) { usage.value = null; return }
  usageLoading.value = true
  usageError.value = ''
  try {
    const resp = await api.getWorkspaceUsage(store.currentId)
    if (resp.success && resp.summary) usage.value = resp.summary
    else usageError.value = resp.error || '加载用量失败'
  } finally {
    usageLoading.value = false
  }
}

async function addMember() {
  if (!memberUserId.value.trim() || !store.currentId) return
  memberBusy.value = true
  try {
    const resp = await api.upsertWorkspaceMember(store.currentId, memberUserId.value.trim(), memberRole.value)
    message.value = resp.success ? `已保存成员 ${memberUserId.value.trim()}（${roleLabel(memberRole.value)}）` : (resp.error || '保存成员失败')
    if (resp.success) { memberUserId.value = ''; await loadMembers() }
  } finally {
    memberBusy.value = false
  }
}

async function removeMember(userId: string) {
  if (!store.currentId) return
  memberBusy.value = true
  try {
    const resp = await api.removeWorkspaceMember(store.currentId, userId)
    message.value = resp.success ? `已移出成员 ${userId}（权限立即失效）` : (resp.error || '移出成员失败')
    if (resp.success) await loadMembers()
  } finally {
    memberBusy.value = false
  }
}

async function runFeishuSync() {
  syncing.value = true
  try {
    const resp = await api.syncFeishuOrg('')
    if (resp.success) {
      const s = resp.stats || {}
      message.value = `飞书同步完成：部门 ${s.departments ?? 0}，新建空间 ${s.workspaces_created ?? 0}，成员新增 ${s.members_added ?? 0}，移除 ${s.members_removed ?? 0}`
      await store.load(true)
      await loadMembers()
    } else {
      message.value = resp.error || '飞书同步失败'
    }
  } finally {
    syncing.value = false
  }
}

function reloadForTab() {
  if (tab.value === 'tasks') loadTasks(1)
  else if (tab.value === 'approvals') loadApprovals()
  else if (tab.value === 'members') loadMembers()
  else if (tab.value === 'usage') loadUsage()
}

let onWorkspaceChanged: (() => void) | null = null

watch(tab, reloadForTab)
watch(() => store.currentId, () => {
  message.value = ''
  tasks.value = []; approvals.value = []; members.value = []; usage.value = null
  reloadForTab()
})

onMounted(async () => {
  onWorkspaceChanged = () => { reloadForTab() }
  window.addEventListener('workspace-changed', onWorkspaceChanged)
  if (!store.loaded) await store.load()
  reloadForTab()
})
onUnmounted(() => {
  if (onWorkspaceChanged) window.removeEventListener('workspace-changed', onWorkspaceChanged)
})
</script>

<style scoped>
.workspace-page { min-height: 100vh; background: var(--color-bg-base); color: var(--color-text-primary); }
.ws-main { max-width: 1180px; margin: 0 auto; padding: 40px 32px 80px; }
.ws-hero { display: flex; justify-content: space-between; gap: 24px; align-items: flex-end; border-bottom: 1px solid var(--color-border); padding-bottom: 22px; }
.eyebrow { margin: 0; font-size: 12px; font-weight: 500; color: var(--color-text-tertiary); letter-spacing: 0.02em; }
h1 { margin: 8px 0 6px; font-size: 30px; font-weight: 600; letter-spacing: -0.01em; }
.subtitle { margin: 0; color: var(--color-text-secondary); font-size: 15px; max-width: 620px; }
.ws-identity { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.who { font-size: 13px; color: var(--color-text-secondary); }
.who em { font-style: normal; color: var(--color-primary); font-weight: 500; }
.who.muted { color: var(--color-text-tertiary); }
.role-chip { padding: 2px 9px; border-radius: var(--radius-full); background: var(--color-primary-light); color: var(--color-primary); font-size: 12px; font-weight: 500; }
.notice { margin: 14px 0; padding: 10px 14px; border-left: 3px solid var(--color-primary); border-radius: 0 var(--radius-md) var(--radius-md) 0; background: var(--color-primary-light); font-size: 13px; }
.notice.error { border-left-color: var(--color-error); background: var(--color-error-light); }
.notice.warn { border-left-color: var(--color-warning); background: var(--color-warning-light); }
.ws-tabs { display: flex; gap: 4px; margin: 22px 0 16px; border-bottom: 1px solid var(--color-border); flex-wrap: wrap; }
.ws-tabs button { border: none; background: transparent; padding: 10px 14px; cursor: pointer; font-size: 14px; color: var(--color-text-secondary); border-bottom: 2px solid transparent; margin-bottom: -1px; font-family: inherit; transition: color 150ms ease; }
.ws-tabs button:hover { color: var(--color-text-primary); }
.ws-tabs button.active { color: var(--color-text-primary); border-bottom-color: var(--color-primary); font-weight: 600; }
.ws-tabs b { font-size: 11px; margin-left: 4px; color: var(--color-primary); font-weight: 600; font-variant-numeric: tabular-nums; }
.panel { border: 1px solid var(--color-border); background: var(--color-bg-card); border-radius: var(--radius-lg); padding: 20px; }
.panel h2 { margin: 0 0 12px; font-size: 17px; font-weight: 600; }
.panel h3 { margin: 18px 0 8px; font-size: 14px; font-weight: 600; }
.filters { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 14px; align-items: center; }
.filters input, .filters select, .member-form input, .member-form select { border: 1px solid var(--color-border); border-radius: var(--radius-md); padding: 8px 10px; font-size: 13px; background: var(--color-bg-input); font-family: inherit; color: var(--color-text-primary); outline: none; }
.filters input:focus, .filters select:focus, .member-form input:focus, .member-form select:focus { border-color: var(--color-border-focus); background: var(--color-bg-card); }
.filters input { flex: 1; min-width: 180px; }
.primary { border: 0; border-radius: var(--radius-md); padding: 8px 16px; background: var(--color-primary); color: var(--color-primary-foreground); cursor: pointer; font-size: 13px; font-weight: 500; font-family: inherit; transition: background-color 150ms ease; }
.primary:hover:not(:disabled) { background: var(--color-primary-hover); }
.primary:disabled { opacity: .55; cursor: default; }
.ghost-link, .ghost { border: 1px solid var(--color-border); border-radius: var(--radius-md); padding: 8px 12px; background: var(--color-bg-card); color: var(--color-text-primary); text-decoration: none; font-size: 13px; font-weight: 500; cursor: pointer; font-family: inherit; }
.ghost-link:hover, .ghost:hover { background: var(--color-bg-hover); }
.ghost-link { margin-left: auto; }
.empty { padding: 28px 0; color: var(--color-text-tertiary); font-size: 13px; text-align: center; }
.task-table, .member-table { width: 100%; border-collapse: collapse; font-size: 13px; }
.task-table th, .member-table th { text-align: left; color: var(--color-text-tertiary); font-weight: 500; font-size: 12px; padding: 8px 8px; border-bottom: 1px solid var(--color-border); white-space: nowrap; }
.task-table td, .member-table td { padding: 10px 8px; border-bottom: 1px solid var(--color-border-light); vertical-align: middle; }
.task-table tbody tr:hover, .member-table tbody tr:hover { background: var(--color-muted); }
.task-name { display: block; font-weight: 500; color: var(--color-text-primary); }
.mono { font-family: var(--font-mono); font-size: 12px; color: var(--color-text-tertiary); }
.mono.small { font-size: 11px; }
.status { display: inline-block; padding: 2px 9px; border-radius: var(--radius-full); font-size: 12px; font-weight: 500; background: var(--color-secondary); color: var(--color-text-secondary); white-space: nowrap; }
.status.running, .status.submitted, .status.queued { background: var(--color-primary-light); color: var(--color-primary); }
.status.interrupted, .status.waiting_approval { background: var(--color-warning-light); color: #b45309; }
.status.completed { background: var(--color-success-light); color: #15803d; }
.status.failed, .status.failed_terminal, .status.handoff_failed, .status.cancelled, .status.canceled { background: var(--color-error-light); color: #b91c1c; }
.progress { height: 4px; background: var(--color-secondary); border-radius: var(--radius-full); overflow: hidden; min-width: 80px; }
.progress i { display: block; height: 100%; background: var(--color-primary); transition: width 200ms ease; }
.actions { white-space: nowrap; }
.row-link { color: var(--color-primary); text-decoration: none; font-size: 12px; font-weight: 500; margin-right: 10px; border: none; background: transparent; cursor: pointer; padding: 0; font-family: inherit; }
.row-link:hover { text-decoration: underline; }
.row-link.accent { color: var(--color-primary); font-weight: 600; }
.row-link.danger { color: var(--color-error); }
.pager { display: flex; gap: 10px; align-items: center; justify-content: center; margin-top: 14px; font-size: 13px; color: var(--color-text-secondary); }
.pager button { border: 1px solid var(--color-border); border-radius: var(--radius-md); padding: 6px 12px; background: var(--color-bg-card); color: var(--color-text-primary); cursor: pointer; font-family: inherit; font-size: 13px; }
.pager button:hover:not(:disabled) { background: var(--color-bg-hover); }
.pager button:disabled { opacity: .5; cursor: default; }
.approval-card { display: flex; justify-content: space-between; gap: 12px; align-items: center; padding: 14px 16px; border: 1px solid var(--color-border); border-radius: var(--radius-lg); margin-bottom: 10px; background: var(--color-bg-card); }
.approval-card h3 { margin: 0 0 4px; font-size: 15px; font-weight: 600; }
.approval-card p { margin: 0; }
.member-form { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 14px; }
.member-form input { flex: 1; min-width: 200px; }
.hint { margin-top: 14px; font-size: 13px; color: var(--color-text-secondary); }
.metrics { display: grid; grid-template-columns: repeat(5, 1fr); gap: 12px; }
.metrics div { border: 1px solid var(--color-border); border-radius: var(--radius-lg); padding: 14px; text-align: center; background: var(--color-bg-card); }
.metrics strong { display: block; font-size: 24px; font-weight: 600; color: var(--color-text-primary); font-variant-numeric: tabular-nums; }
.metrics span { font-size: 12px; color: var(--color-text-tertiary); }
.chips { display: flex; gap: 8px; flex-wrap: wrap; }
@media (max-width: 760px) {
  .ws-main { padding: 24px 16px 60px; }
  .ws-hero { display: block; }
  .ws-identity { margin-top: 12px; }
  .metrics { grid-template-columns: repeat(2, 1fr); }
  .task-table { display: block; overflow-x: auto; }
}
</style>
