/**
 * useTaskTimeline — 阶段 3 写作工作台时间线与恢复（方案 §9.2）：
 * - 刷新/重连后从业务库（/api/tasks/<id>/timeline）恢复当前步骤、待确认大纲、引用与可用操作；
 * - 对 SSE 缺失的事件（游标失效/切换空间旧订阅）按事件序列补录业务时间线；
 * - 提供业务阶段归组（资料检索 → 大纲确认 → 章节写作 → 审校 → 终态）供时间线视图展示。
 */
import { ref, computed } from 'vue'
import * as api from '@/services/api'

export interface TimelineStep {
  key: string
  label: string
  status: 'pending' | 'active' | 'done' | 'failed' | 'cancelled'
  detail?: string
  time?: string
  round?: number
}

export interface TimelineEntry {
  seq: number
  eventId: string
  type: string
  stage: string
  message: string
  time: string
  progress?: number
  detail?: string
  data?: Record<string, any>
}

// 阶段顺序与 TS 主链路一致：大纲（planner）→ 人工确认 → 调研 → 章节写作 → 组装/审校 → 交付
const STAGE_GROUPS: Array<{ key: string; label: string; stages: string[] }> = [
  { key: 'outline', label: '大纲与确认', stages: ['planner', 'plan', 'outline_review', 'outline_confirmed'] },
  { key: 'research', label: '资料检索', stages: ['researcher', 'research', 'search'] },
  { key: 'writing', label: '章节写作', stages: ['writer', 'write', 'coder', 'artist'] },
  { key: 'review', label: '审校与组装', stages: ['reviewer', 'assembler', 'assemble'] },
  { key: 'done', label: '交付', stages: ['done', 'complete', 'cancelled', 'failed', 'error'] },
]

const STAGE_KEY_BY_STAGE: Record<string, string> = {}
for (const group of STAGE_GROUPS) {
  for (const stage of group.stages) STAGE_KEY_BY_STAGE[stage] = group.key
}

export function stageGroupKey(stage: string): string {
  return STAGE_KEY_BY_STAGE[stage] || ''
}

export function useTaskTimeline() {
  const timeline = ref<api.TaskTimeline | null>(null)
  const events = ref<TimelineEntry[]>([])
  const seen = new Set<string>()
  let maxSeq = 0

  const status = computed(() => timeline.value?.status || '')
  const awaitingApproval = computed(() => Boolean(timeline.value?.awaiting_approval))
  const pendingRound = computed(() => Number(timeline.value?.pending_approval_round || 0))
  const permissions = computed(() => timeline.value?.permissions || [])
  const outline = computed(() => timeline.value?.outline || null)
  const lastSeq = computed(() => Math.max(maxSeq, Number(timeline.value?.last_seq || 0)))

  function reset() {
    timeline.value = null
    events.value = []
    seen.clear()
    maxSeq = 0
  }

  function _toEntry(e: api.TaskTimelineEvent): TimelineEntry {
    const data = e.data || {}
    return {
      seq: Number(e.seq || 0),
      eventId: String(e.event_id || ''),
      type: String(e.type || 'progress'),
      stage: String(data.stage || ''),
      message: String(data.message || ''),
      time: String(e.ts || data._ts || ''),
      progress: typeof data.progress === 'number' ? data.progress : undefined,
      detail: data.detail ? String(data.detail) : undefined,
      data: data as Record<string, any>,
    }
  }

  /** 追加一条事件（SSE 或时间线来源）：按 event_id 去重、按 seq 拒绝倒退。 */
  function append(raw: { event_id?: string; event_type?: string; type?: string; seq?: number; stage?: string; message?: string; progress?: number; ts?: string; [key: string]: any }) {
    const eventId = String(raw.event_id || raw.id || '')
    const seq = Number(raw.seq || 0)
    if (eventId && seen.has(eventId)) return false
    if (seq && seq <= maxSeq && maxSeq > 0 && eventId && seen.has(eventId)) return false
    if (eventId) seen.add(eventId)
    if (seq > maxSeq) maxSeq = seq
    const entry: TimelineEntry = {
      seq,
      eventId,
      type: String(raw.event_type || raw.type || 'progress'),
      stage: String(raw.stage || ''),
      message: String(raw.message || ''),
      time: String(raw.ts || raw._ts || ''),
      progress: typeof raw.progress === 'number' ? raw.progress : undefined,
      detail: raw.detail ? String(raw.detail) : undefined,
      data: raw as Record<string, any>,
    }
    events.value = [...events.value, entry].sort((a, b) => (a.seq || 0) - (b.seq || 0) || (a.time || '').localeCompare(b.time || ''))
    return true
  }

  /** 从业务库拉取时间线（刷新/重连恢复）。返回时间线对象；失败返回 null。 */
  async function restore(taskId: string): Promise<api.TaskTimeline | null> {
    const data = await api.getTaskTimeline(taskId)
    if (!data.success) return null
    timeline.value = data
    events.value = []
    seen.clear()
    maxSeq = 0
    for (const ev of data.events || []) {
      if (seen.has(ev.event_id)) continue
      seen.add(ev.event_id)
      if (Number(ev.seq || 0) > maxSeq) maxSeq = Number(ev.seq)
      events.value.push(_toEntry(ev))
    }
    return data
  }

  /** 本地更新（SSE 事件或审批动作后）保持时间线状态一致。 */
  function patchLocal(patch: Partial<api.TaskTimeline>) {
    if (!timeline.value) return
    timeline.value = { ...timeline.value, ...patch }
  }

  /** 业务阶段视图：按当前阶段/事件推导各组状态。 */
  const steps = computed<TimelineStep[]>(() => {
    const current = String(timeline.value?.current_stage || '')
    const st = String(timeline.value?.status || '')
    const terminal = ['completed', 'failed', 'cancelled'].includes(st)
    const reached = new Set<string>()
    for (const ev of events.value) {
      const key = stageGroupKey(ev.stage || '')
      if (key) reached.add(key)
      if (['outline_ready', 'awaiting_approval'].includes(ev.type)) reached.add('outline')
      if (ev.type === 'outline_confirmed') reached.add('outline')
      if (ev.type === 'section_done') reached.add('writing')
      if (ev.type === 'complete') reached.add('done')
      if (ev.type === 'error') reached.add('done')
      if (ev.type === 'cancelled') reached.add('done')
    }
    const currentKey = stageGroupKey(current) || (st === 'interrupted' || st === 'waiting_approval' ? 'outline' : '')
    const order = STAGE_GROUPS.map((g) => g.key)
    const currentIdx = currentKey ? order.indexOf(currentKey) : reached.size ? Math.max(...[...reached].map((k) => order.indexOf(k))) : -1
    return STAGE_GROUPS.map((group, idx) => {
      let stepStatus: TimelineStep['status'] = 'pending'
      const isReached = reached.has(group.key)
      if (group.key === 'done') {
        if (st === 'completed') stepStatus = 'done'
        else if (st === 'failed' || st === 'cancelled') stepStatus = st === 'failed' ? 'failed' : 'cancelled'
        else if (currentKey === 'done') stepStatus = 'active'
        else stepStatus = 'pending'
      } else if (terminal) {
        stepStatus = isReached || idx < currentIdx ? 'done' : 'pending'
      } else if (group.key === currentKey) {
        stepStatus = 'active'
      } else if (isReached || (currentIdx >= 0 && idx < currentIdx)) {
        stepStatus = 'done'
      }
      let detail = ''
      if (group.key === 'outline' && stepStatus === 'active' && awaitingApproval.value) {
        detail = `等待第 ${pendingRound.value} 轮大纲确认`
      }
      const lastEvent = [...events.value].reverse().find((ev) => stageGroupKey(ev.stage || '') === group.key)
      return { key: group.key, label: group.label, status: stepStatus, detail: detail || lastEvent?.message || '', time: lastEvent?.time }
    })
  })

  /** 待确认事项（工作台侧栏）：待审批大纲 + 审校问题 + 失败原因。 */
  const pendingItems = computed<Array<{ kind: string; text: string }>>(() => {
    const items: Array<{ kind: string; text: string }> = []
    if (awaitingApproval.value) {
      items.push({ kind: 'approval', text: `第 ${pendingRound.value} 轮大纲等待确认` })
    }
    for (const ev of [...events.value].reverse()) {
      const data = (ev.data || {}) as any
      if (ev.type === 'progress' && ev.stage === 'reviewer' && typeof data.issues === 'number' && data.issues > 0) {
        items.push({ kind: 'review', text: `审校发现 ${data.issues} 个问题（得分 ${data.review_score ?? '—'}）` })
        break
      }
    }
    if (timeline.value?.error) items.push({ kind: 'error', text: String(timeline.value.error) })
    return items
  })

  /** 章节进度（来自 section_done 事件，去重按 section_id / 标题）。 */
  const sections = computed<Array<{ id: string; title: string; wordCount?: number; done: boolean }>>(() => {
    const out: Array<{ id: string; title: string; wordCount?: number; done: boolean }> = []
    const seenIds = new Set<string>()
    for (const ev of events.value) {
      if (ev.type !== 'section_done') continue
      const key = ev.stage || ev.message || String(ev.seq)
      if (seenIds.has(key)) continue
      seenIds.add(key)
      const m = /章节完成[:：]\s*(.+)$/.exec(ev.message || '')
      out.push({ id: key, title: m ? m[1] : ev.message || '章节', done: true })
    }
    return out
  })

  return {
    timeline,
    events,
    status,
    awaitingApproval,
    pendingRound,
    permissions,
    outline,
    lastSeq,
    steps,
    pendingItems,
    sections,
    reset,
    append,
    restore,
    patchLocal,
  }
}
