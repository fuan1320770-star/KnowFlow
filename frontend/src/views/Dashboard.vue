<template>
  <div class="dashboard-container" :class="{ 'dark-mode': isDarkMode }">
    <AppNavbar :app-config="{ title: '任务中心' }" />

    <div class="dashboard-content">
      <h1 class="dashboard-title">任务中心</h1>

      <!-- 统计卡片 -->
      <div class="stats-grid">
        <div class="stat-card">
          <div class="stat-value">{{ stats.running_count }}</div>
          <div class="stat-label">处理中</div>
        </div>
        <div class="stat-card">
          <div class="stat-value">{{ stats.queued_count }}</div>
          <div class="stat-label">等待中</div>
        </div>
        <div class="stat-card">
          <div class="stat-value">{{ stats.completed_today }}</div>
          <div class="stat-label">今日完成</div>
        </div>
        <div class="stat-card">
          <div class="stat-value">{{ stats.failed_count }}</div>
          <div class="stat-label">失败</div>
        </div>
        <div class="stat-card">
          <div class="stat-value">{{ stats.cancelled_count }}</div>
          <div class="stat-label">已取消</div>
        </div>
      </div>

      <!-- 处理中的任务 -->
      <section class="task-section" v-if="running.length">
        <h2>处理中</h2>
        <div class="task-list">
          <div class="task-card running" v-for="task in running" :key="task.id">
            <div class="task-header">
              <span class="task-name">{{ task.name }}</span>
              <span class="task-stage">{{ task.current_stage || '准备中...' }}</span>
            </div>
            <div class="progress-bar">
              <div class="progress-fill" :style="{ width: (task.progress || 0) + '%' }"></div>
            </div>
            <div class="task-footer">
              <span class="task-detail">{{ task.stage_detail || task.generation?.topic }}</span>
              <span class="task-progress-text">{{ task.progress || 0 }}%</span>
              <button class="btn-cancel" @click="cancelTask(task.id)">取消</button>
            </div>
          </div>
        </div>
      </section>

      <!-- 等待中的任务 -->
      <section class="task-section" v-if="queued.length">
        <h2>等待中</h2>
        <div class="task-list">
          <div class="task-card queued" v-for="task in queued" :key="task.id">
            <div class="task-header">
              <span class="task-name">{{ task.name }}</span>
              <span class="task-badge queued-badge">排队 #{{ task.queue_position }}</span>
            </div>
            <div class="task-footer">
              <span class="task-detail">{{ task.generation?.topic }}</span>
              <button class="btn-cancel" @click="cancelTask(task.id)">取消</button>
            </div>
          </div>
        </div>
      </section>

      <!-- 最近完成 -->
      <section class="task-section" v-if="history.length">
        <h2>最近完成</h2>
        <div class="task-list">
          <div class="task-card completed" v-for="record in history" :key="record.task_id">
            <div class="task-header">
              <span class="task-name">{{ record.task_name }}</span>
              <span class="task-badge" :class="record.status === 'completed' ? 'success-badge' : 'fail-badge'">
                {{ record.status === 'completed' ? '成功' : '失败' }}
              </span>
            </div>
            <div class="task-footer">
              <span class="task-detail">耗时 {{ formatDuration(record.duration_ms) }}</span>
              <span class="task-time">{{ formatTime(record.completed_at) }}</span>
            </div>
          </div>
        </div>
      </section>

      <!-- 失败的任务 -->
      <section class="task-section" v-if="failed.length">
        <h2>失败</h2>
        <div class="task-list">
          <div class="task-card failed" v-for="task in failed" :key="task.id">
            <div class="task-header">
              <span class="task-name">{{ task.name }}</span>
              <span class="task-badge fail-badge">失败</span>
            </div>
            <div class="task-footer">
              <span class="task-detail">{{ task.stage_detail || task.generation?.topic }}</span>
              <span class="task-time">{{ formatTime(task.completed_at || task.created_at) }}</span>
            </div>
          </div>
        </div>
      </section>

      <!-- 已取消的任务 -->
      <section class="task-section" v-if="cancelled.length">
        <h2>已取消</h2>
        <div class="task-list">
          <div class="task-card cancelled" v-for="task in cancelled" :key="task.id">
            <div class="task-header">
              <span class="task-name">{{ task.name }}</span>
              <span class="task-badge cancelled-badge">已取消</span>
            </div>
            <div class="task-footer">
              <span class="task-detail">{{ task.generation?.topic }}</span>
              <span class="task-time">{{ formatTime(task.completed_at || task.created_at) }}</span>
            </div>
          </div>
        </div>
      </section>

      <!-- 定时任务 -->
      <section class="task-section">
        <div class="section-header">
          <h2>定时任务</h2>
          <button class="btn-add" @click="showScheduleForm = !showScheduleForm">
            {{ showScheduleForm ? '收起' : '+ 新建' }}
          </button>
        </div>

        <!-- 新建定时任务表单 -->
        <div class="schedule-form" v-if="showScheduleForm">
          <div class="form-row">
            <input v-model="scheduleForm.name" placeholder="任务名称" class="form-input" />
            <input v-model="scheduleForm.topic" placeholder="博客主题" class="form-input" />
          </div>
          <div class="form-row">
            <input v-model="scheduleForm.scheduleText" placeholder="调度时间，如：每天上午9点" class="form-input flex-2" />
            <button class="btn-parse" @click="parseScheduleText">解析</button>
          </div>
          <div class="parsed-result" v-if="parsedSchedule">
            <span v-if="parsedSchedule.type !== 'error'">{{ parsedSchedule.description }}</span>
            <span v-else class="error-text">{{ parsedSchedule.error }}</span>
          </div>
          <button class="btn-create" @click="createScheduledTask" :disabled="!canCreateSchedule">创建定时任务</button>
        </div>

        <!-- 定时任务列表 -->
        <div class="task-list" v-if="scheduledTasks.length">
          <div class="task-card scheduled" v-for="st in scheduledTasks" :key="st.id">
            <div class="task-header">
              <span class="task-name">{{ st.name }}</span>
              <span class="task-badge" :class="st.enabled ? 'active-badge' : 'paused-badge'">
                {{ st.enabled ? '运行中' : '已暂停' }}
              </span>
            </div>
            <div class="task-footer">
              <span class="task-detail">
                {{ st.next_run_at ? '下次: ' + formatTime(st.next_run_at) : '已暂停' }}
                <span v-if="st.last_status === 'error'" class="error-text" style="margin-left: 8px">
                  ⚠ {{ st.last_error || '执行失败' }} (连续{{ st.consecutive_errors }}次)
                </span>
              </span>
              <div class="task-actions">
                <button v-if="st.last_status === 'error'" class="btn-sm" @click="retrySchedule(st.id)">重试</button>
                <button class="btn-sm" @click="toggleSchedule(st)">
                  {{ st.enabled ? '暂停' : '恢复' }}
                </button>
                <button class="btn-sm btn-danger" @click="deleteSchedule(st.id)">删除</button>
              </div>
            </div>
          </div>
        </div>
        <div class="empty-hint" v-else-if="!showScheduleForm">暂无定时任务</div>
      </section>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, reactive, computed, onMounted, onUnmounted } from 'vue'
import AppNavbar from '../components/home/AppNavbar.vue'
import { useThemeStore } from '../stores/theme'

const API_BASE = ''
const themeStore = useThemeStore()
const isDarkMode = computed(() => themeStore.isDark)

// --- 响应式状态 ---
const stats = reactive({
  running_count: 0,
  queued_count: 0,
  completed_today: 0,
  failed_count: 0,
  cancelled_count: 0,
})
const running = ref<any[]>([])
const queued = ref<any[]>([])
const failed = ref<any[]>([])
const cancelled = ref<any[]>([])
const history = ref<any[]>([])
const scheduledTasks = ref<any[]>([])

// 定时任务表单
const showScheduleForm = ref(false)
const scheduleForm = reactive({ name: '', topic: '', scheduleText: '' })
const parsedSchedule = ref<any>(null)
const canCreateSchedule = computed(() =>
  scheduleForm.name && scheduleForm.topic && parsedSchedule.value?.type !== 'error' && parsedSchedule.value
)

let pollTimer: ReturnType<typeof setInterval> | null = null

// --- API 调用 ---
async function fetchSnapshot() {
  try {
    const res = await fetch(`${API_BASE}/api/queue/tasks`)
    const data = await res.json()
    Object.assign(stats, data.stats || {})
    running.value = data.running || []
    queued.value = data.queued || []
    failed.value = data.failed || []
    cancelled.value = data.cancelled || []
  } catch { /* 静默 */ }
}

async function fetchHistory() {
  try {
    const res = await fetch(`${API_BASE}/api/queue/history?limit=10`)
    const data = await res.json()
    history.value = data.history || data || []
  } catch { /* 静默 */ }
}

async function fetchScheduledTasks() {
  try {
    const res = await fetch(`${API_BASE}/api/scheduler/tasks`)
    const data = await res.json()
    scheduledTasks.value = Array.isArray(data) ? data : []
  } catch { /* 静默 */ }
}

async function cancelTask(taskId: string) {
  await fetch(`${API_BASE}/api/queue/tasks/${taskId}`, { method: 'DELETE' })
  await fetchSnapshot()
}

async function parseScheduleText() {
  try {
    const res = await fetch(`${API_BASE}/api/scheduler/parse-schedule`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: scheduleForm.scheduleText }),
    })
    parsedSchedule.value = await res.json()
  } catch {
    parsedSchedule.value = { type: 'error', error: '解析失败' }
  }
}

async function createScheduledTask() {
  if (!canCreateSchedule.value || !parsedSchedule.value) return
  const trigger = parsedSchedule.value.type === 'cron'
    ? { type: 'cron', cron_expression: parsedSchedule.value.cron_expression }
    : { type: 'once', scheduled_at: parsedSchedule.value.scheduled_at }
  await fetch(`${API_BASE}/api/scheduler/tasks`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      name: scheduleForm.name,
      trigger,
      generation: { topic: scheduleForm.topic },
    }),
  })
  scheduleForm.name = ''
  scheduleForm.topic = ''
  scheduleForm.scheduleText = ''
  parsedSchedule.value = null
  showScheduleForm.value = false
  await fetchScheduledTasks()
}

async function toggleSchedule(st: any) {
  const action = st.enabled ? 'pause' : 'resume'
  await fetch(`${API_BASE}/api/scheduler/tasks/${st.id}/${action}`, { method: 'POST' })
  await fetchScheduledTasks()
}

async function retrySchedule(id: string) {
  await fetch(`${API_BASE}/api/scheduler/tasks/${id}/retry`, { method: 'POST' })
  await fetchScheduledTasks()
}

async function deleteSchedule(id: string) {
  await fetch(`${API_BASE}/api/scheduler/tasks/${id}`, { method: 'DELETE' })
  await fetchScheduledTasks()
}

// --- 格式化 ---
function formatDuration(ms: number) {
  if (!ms) return '-'
  if (ms < 1000) return `${ms}ms`
  const s = Math.round(ms / 1000)
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m${s % 60}s`
}

function formatTime(t: string) {
  if (!t) return '-'
  const d = new Date(t)
  return d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
}

// --- 生命周期 ---
async function refreshAll() {
  await Promise.all([fetchSnapshot(), fetchHistory(), fetchScheduledTasks()])
}

onMounted(() => {
  refreshAll()
  pollTimer = setInterval(refreshAll, 3000)
})

onUnmounted(() => {
  if (pollTimer) clearInterval(pollTimer)
})
</script>

<style scoped>
.dashboard-container {
  min-height: 100vh;
  background: var(--color-bg-base);
  color: var(--color-text-primary);
}
.dashboard-content {
  max-width: 920px;
  margin: 0 auto;
  padding: 40px 32px 60px;
}
.dashboard-title {
  font-size: 26px;
  font-weight: 600;
  letter-spacing: -0.01em;
  margin-bottom: 20px;
}

/* 统计卡片 */
.stats-grid {
  display: grid;
  grid-template-columns: repeat(5, 1fr);
  gap: 12px;
  margin-bottom: 32px;
}
.stat-card {
  background: var(--color-bg-card);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  padding: 16px;
  text-align: center;
}
.stat-value {
  font-size: 26px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  color: var(--color-text-primary);
  line-height: 1.2;
}
.stat-label {
  font-size: 12px;
  color: var(--color-text-tertiary);
  margin-top: 4px;
}

/* 任务区块 */
.task-section { margin-bottom: 28px; }
.task-section h2 {
  font-size: 15px;
  font-weight: 600;
  margin-bottom: 12px;
  color: var(--color-text-primary);
}
.section-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 12px;
}
.section-header h2 { margin-bottom: 0; }
.task-list { display: flex; flex-direction: column; gap: 8px; }

/* 任务卡片 */
.task-card {
  background: var(--color-bg-card);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  padding: 14px 16px;
  transition: border-color 0.15s ease;
}
.task-card:hover { border-color: var(--color-border-hover); }
.task-card.running { border-left: 3px solid var(--color-primary); }
.task-card.queued { border-left: 3px solid var(--color-warning); }
.task-card.completed { border-left: 3px solid var(--color-success); }
.task-card.failed { border-left: 3px solid var(--color-error); }
.task-card.cancelled { border-left: 3px solid var(--color-text-muted); }
.task-card.scheduled { border-left: 3px solid var(--color-primary); }

.task-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
}
.task-name { font-weight: 600; font-size: 14px; }
.task-stage { font-size: 12px; color: var(--color-primary); }
.task-badge {
  font-size: 12px;
  padding: 2px 9px;
  border-radius: var(--radius-full);
  font-weight: 500;
  white-space: nowrap;
}
.queued-badge { background: var(--color-warning-light); color: #b45309; }
.success-badge { background: var(--color-success-light); color: #15803d; }
.fail-badge { background: var(--color-error-light); color: #b91c1c; }
.active-badge { background: var(--color-primary-light); color: var(--color-primary); }
.paused-badge { background: var(--color-secondary); color: var(--color-text-secondary); }
.cancelled-badge { background: var(--color-secondary); color: var(--color-text-secondary); }

/* 进度条 */
.progress-bar {
  height: 4px;
  background: var(--color-secondary);
  border-radius: var(--radius-full);
  overflow: hidden;
  margin-bottom: 8px;
}
.progress-fill {
  height: 100%;
  background: var(--color-primary);
  border-radius: inherit;
  transition: width 0.3s ease;
}

.task-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 12px;
  color: var(--color-text-tertiary);
}
.task-detail { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.task-progress-text { font-size: 12px; font-weight: 600; color: var(--color-primary); margin: 0 8px; white-space: nowrap; font-variant-numeric: tabular-nums; }
.task-time { font-size: 12px; margin-left: 8px; white-space: nowrap; }
.task-actions { display: flex; gap: 6px; }

/* 按钮 */
.btn-cancel, .btn-sm {
  padding: 4px 12px;
  border-radius: var(--radius-md);
  border: 1px solid var(--color-border);
  background: var(--color-bg-card);
  color: var(--color-text-primary);
  font-family: inherit;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  transition: background-color 0.15s ease, border-color 0.15s ease;
}
.btn-cancel:hover, .btn-sm:hover {
  background: var(--color-bg-hover);
}
.btn-danger { color: var(--color-error); }
.btn-danger:hover { border-color: var(--color-error); background: var(--color-error-light); }
.btn-add {
  padding: 6px 14px;
  border-radius: var(--radius-md);
  border: 1px solid var(--color-border);
  background: var(--color-bg-card);
  font-family: inherit;
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  color: var(--color-text-primary);
  transition: background-color 0.15s ease;
}
.btn-add:hover { background: var(--color-bg-hover); }

/* 表单 */
.schedule-form {
  background: var(--color-bg-card);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  padding: 16px;
  margin-bottom: 12px;
}
.form-row { display: flex; gap: 10px; margin-bottom: 10px; }
.form-input {
  flex: 1;
  padding: 8px 12px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  background: var(--color-bg-input);
  color: var(--color-text-primary);
  font-family: inherit;
  font-size: 13px;
  outline: none;
  transition: border-color 0.15s ease;
}
.form-input:focus { border-color: var(--color-border-focus); background: var(--color-bg-card); }
.form-input.flex-2 { flex: 2; }
.btn-parse {
  padding: 8px 16px;
  border-radius: var(--radius-md);
  border: none;
  background: var(--color-primary);
  color: var(--color-primary-foreground);
  font-family: inherit;
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  transition: background-color 0.15s ease;
}
.btn-parse:hover { background: var(--color-primary-hover); }
.parsed-result {
  font-size: 13px;
  color: #15803d;
  margin-bottom: 10px;
  padding: 6px 10px;
  background: var(--color-success-light);
  border-radius: var(--radius-md);
}
.error-text { color: var(--color-error); }
.btn-create {
  width: 100%;
  padding: 10px;
  border-radius: var(--radius-md);
  border: none;
  background: var(--color-primary);
  color: var(--color-primary-foreground);
  font-family: inherit;
  font-size: 14px;
  font-weight: 500;
  cursor: pointer;
  transition: opacity 0.2s, background-color 0.15s ease;
}
.btn-create:hover:not(:disabled) { background: var(--color-primary-hover); }
.btn-create:disabled { opacity: 0.5; cursor: not-allowed; }
.empty-hint {
  text-align: center;
  color: var(--color-text-tertiary);
  font-size: 13px;
  padding: 20px;
}

/* 响应式 */
@media (max-width: 640px) {
  .dashboard-content { padding: 24px 16px 40px; }
  .stats-grid { grid-template-columns: repeat(2, 1fr); }
  .form-row { flex-direction: column; }
}
</style>
