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

      <!-- 定时任务（与 /cron 合并：新建、暂停/恢复、重试、删除、执行历史） -->
      <section class="task-section cron-section">
        <div class="section-header">
          <div class="cron-heading">
            <h2>定时任务</h2>
            <div class="cron-stats">
              <span class="cron-stat"><b class="ok">{{ cronActiveCount }}</b> 运行中</span>
              <span class="cron-stat"><b class="paused">{{ cronPausedCount }}</b> 已暂停</span>
              <span class="cron-stat"><b class="err">{{ cronErrorCount }}</b> 异常</span>
            </div>
          </div>
          <button class="btn-add" @click="openCronDrawer()">
            <Plus :size="14" />
            新建任务
          </button>
        </div>

        <div v-if="cronLoading" class="cron-loading">
          <Loader :size="20" class="spin" />
        </div>
        <div v-else-if="cronJobs.length" class="cron-list">
          <CronJobCard
            v-for="job in cronJobs"
            :key="job.id"
            :job="job"
            @edit="openCronDrawer(job)"
            @toggle="cronToggle"
            @delete="handleCronDelete"
            @retry="(j) => cronRetry(j.id)"
            @run="(j) => cronRun(j.id)"
            @view-history="openCronHistory"
          />
        </div>
        <div v-else class="cron-empty">
          <CalendarOff :size="32" />
          <p>暂无定时任务</p>
          <button class="btn-add" @click="openCronDrawer()">
            <Plus :size="14" />
            创建第一个任务
          </button>
        </div>

        <CronJobDrawer
          :visible="cronDrawerVisible"
          :job="editingCronJob"
          @close="cronDrawerVisible = false"
          @save="handleCronSave"
          @delete="handleCronDelete"
        />
        <CronExecutionHistory
          :visible="cronHistoryVisible"
          :job-id="cronHistoryJobId"
          :job-name="cronHistoryJobName"
          @close="cronHistoryVisible = false"
        />
      </section>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, reactive, computed, onMounted, onUnmounted } from 'vue'
import { Plus, Loader, CalendarOff } from 'lucide-vue-next'
import AppNavbar from '../components/home/AppNavbar.vue'
import CronJobCard from '../components/cron/CronJobCard.vue'
import CronJobDrawer from '../components/cron/CronJobDrawer.vue'
import CronExecutionHistory from '../components/cron/CronExecutionHistory.vue'
import { useCronJobs } from '../composables/useCronJobs'
import type { CronJobView } from '../composables/useCronJobs'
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
// --- 定时任务（复用 cron 模块）---
const {
  jobs: cronJobs, loading: cronLoading,
  activeCount: cronActiveCount, pausedCount: cronPausedCount, errorCount: cronErrorCount,
  create: cronCreate, remove: cronRemove, toggle: cronToggle, retry: cronRetry, run: cronRun,
} = useCronJobs(5000)

const cronDrawerVisible = ref(false)
const editingCronJob = ref<CronJobView | null>(null)
function openCronDrawer(job?: CronJobView) {
  editingCronJob.value = job || null
  cronDrawerVisible.value = true
}
async function handleCronSave(payload: Record<string, any>) {
  await cronCreate(payload)
  cronDrawerVisible.value = false
}
async function handleCronDelete(job: CronJobView | null | undefined) {
  if (!job) return
  await cronRemove(job.id)
  cronDrawerVisible.value = false
}
const cronHistoryVisible = ref(false)
const cronHistoryJobId = ref<string | null>(null)
const cronHistoryJobName = ref('')
function openCronHistory(job: CronJobView) {
  cronHistoryJobId.value = job.id
  cronHistoryJobName.value = job.name
  cronHistoryVisible.value = true
}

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

async function cancelTask(taskId: string) {
  await fetch(`${API_BASE}/api/queue/tasks/${taskId}`, { method: 'DELETE' })
  await fetchSnapshot()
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
  await Promise.all([fetchSnapshot(), fetchHistory()])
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

/* 定时任务 */
.cron-heading {
  display: flex;
  align-items: center;
  gap: 14px;
  flex-wrap: wrap;
}
.cron-stats {
  display: flex;
  gap: 8px;
}
.cron-stat {
  display: inline-flex;
  align-items: baseline;
  gap: 4px;
  padding: 2px 9px;
  border-radius: var(--radius-full);
  background: var(--color-secondary);
  color: var(--color-text-secondary);
  font-size: 12px;
}
.cron-stat b { font-size: 13px; font-weight: 600; font-variant-numeric: tabular-nums; }
.cron-stat b.ok { color: #15803d; }
.cron-stat b.paused { color: #b45309; }
.cron-stat b.err { color: var(--color-error); }
.cron-list { display: flex; flex-direction: column; gap: 10px; }
.cron-loading { display: flex; justify-content: center; padding: 32px 0; color: var(--color-text-tertiary); }
.cron-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
  padding: 40px 0;
  color: var(--color-text-tertiary);
  font-size: 13px;
}
.btn-add {
  display: inline-flex;
  align-items: center;
  gap: 6px;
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
.spin { animation: spin 1s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }

/* 响应式 */
@media (max-width: 640px) {
  .dashboard-content { padding: 24px 16px 40px; }
  .stats-grid { grid-template-columns: repeat(2, 1fr); }
  .form-row { flex-direction: column; }
}
</style>
