/**
 * 阶段 3 — useTaskTimeline / useTaskStream（恢复与 TS 事件）测试。
 */
import { describe, it, expect, beforeEach, beforeAll, afterAll, afterEach, vi } from 'vitest'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

const server = setupServer()

beforeAll(() => server.listen({ onUnhandledRequest: 'bypass' }))
afterEach(() => server.resetHandlers())
afterAll(() => server.close())

import { useTaskTimeline, stageGroupKey } from '@/composables/useTaskTimeline'

beforeEach(() => {
  // handlers 由各用例通过 server.use 注册
})

describe('useTaskTimeline', () => {
  it('stageGroupKey maps stages to timeline groups', () => {
    expect(stageGroupKey('planner')).toBe('outline')
    expect(stageGroupKey('outline_review')).toBe('outline')
    expect(stageGroupKey('writer')).toBe('writing')
    expect(stageGroupKey('researcher')).toBe('research')
    expect(stageGroupKey('reviewer')).toBe('review')
    expect(stageGroupKey('done')).toBe('done')
    expect(stageGroupKey('unknown')).toBe('')
  })

  it('append dedupes by event_id and keeps seq order', () => {
    const tl = useTaskTimeline()
    expect(tl.append({ event_id: 'e1', event_type: 'progress', seq: 2, stage: 'writer', message: '写作中' })).toBe(true)
    expect(tl.append({ event_id: 'e1', event_type: 'progress', seq: 2, stage: 'writer', message: '写作中' })).toBe(false)
    expect(tl.append({ event_id: 'e0', event_type: 'progress', seq: 1, stage: 'planner', message: '生成大纲' })).toBe(true)
    expect(tl.events.value.map((e) => e.seq)).toEqual([1, 2])
    expect(tl.lastSeq.value).toBe(2)
  })

  it('restore reads timeline and derives steps/outline/awaiting state', async () => {
    server.use(
      http.get('/api/tasks/t-aw/timeline', () => HttpResponse.json({
        success: true,
        task_id: 't-aw',
        status: 'interrupted',
        current_stage: 'outline_review',
        awaiting_approval: true,
        pending_approval_round: 1,
        outline: { title: 'AI 工程实践', sections: [{ id: 's1', title: '背景' }] },
        events: [
          { event_id: 't-aw:progress:1', type: 'progress', seq: 1, data: { stage: 'planner', message: '正在生成大纲' } },
          { event_id: 't-aw:awaiting:1', type: 'awaiting_approval', seq: 2, data: { round: 1, stage: 'outline_review', outline: { title: 'AI 工程实践', sections: [{ id: 's1', title: '背景' }] } } },
        ],
        last_seq: 2,
        permissions: ['task:read', 'task:approve'],
      }))
    )
    const tl = useTaskTimeline()
    const data = await tl.restore('t-aw')
    expect(data?.status).toBe('interrupted')
    expect(tl.awaitingApproval.value).toBe(true)
    expect(tl.pendingRound.value).toBe(1)
    expect(tl.outline.value?.title).toBe('AI 工程实践')
    expect(tl.permissions.value).toContain('task:approve')
    expect(tl.events.value).toHaveLength(2)
    const byKey = Object.fromEntries(tl.steps.value.map((s) => [s.key, s]))
    expect(byKey.outline.status).toBe('active')
    expect(byKey.outline.detail).toContain('等待第 1 轮大纲确认')
    expect(byKey.research.status).toBe('pending')
    expect(tl.pendingItems.value[0].kind).toBe('approval')
  })

  it('derives done/failed terminal step and section progress', async () => {
    server.use(
      http.get('/api/tasks/t-done/timeline', () => HttpResponse.json({
        success: true,
        task_id: 't-done',
        status: 'completed',
        events: [
          { event_id: 'a', type: 'progress', seq: 1, data: { stage: 'researcher', message: '调研' } },
          { event_id: 'b', type: 'outline_confirmed', seq: 2, data: { round: 1, stage: 'outline_confirmed' } },
          { event_id: 'c', type: 'section_done', seq: 3, data: { stage: 'writer', message: '章节完成：背景', section_id: 's1' } },
          { event_id: 'd', type: 'progress', seq: 4, data: { stage: 'reviewer', message: '审校完成：得分 88', issues: 1, review_score: 88 } },
          { event_id: 'e', type: 'complete', seq: 5, data: { stage: 'done', message: '任务完成' } },
        ],
      }))
    )
    const tl = useTaskTimeline()
    await tl.restore('t-done')
    const byKey = Object.fromEntries(tl.steps.value.map((s) => [s.key, s]))
    expect(byKey.done.status).toBe('done')
    expect(byKey.research.status).toBe('done')
    expect(byKey.writing.status).toBe('done')
    expect(tl.sections.value).toHaveLength(1)
    expect(tl.sections.value[0].title).toBe('背景')
    expect(tl.pendingItems.value.some((p) => p.kind === 'review')).toBe(true)
  })

  it('restore returns null on failed timeline response', async () => {
    server.use(
      http.get('/api/tasks/nope/timeline', () => HttpResponse.json({ success: false, error: '任务不存在' }, { status: 404 }))
    )
    const tl = useTaskTimeline()
    const data = await tl.restore('nope')
    expect(data).toBeNull()
  })
})

describe('useTaskStream restore + TS events', () => {
  class FakeEventSource {
    static instances: FakeEventSource[] = []
    url: string
    readyState = 0
    listeners: Record<string, Array<(e: any) => void>> = {}
    onerror: (() => void) | null = null
    constructor(url: string) {
      this.url = url
      FakeEventSource.instances.push(this)
    }
    addEventListener(type: string, fn: (e: any) => void) {
      (this.listeners[type] ||= []).push(fn)
    }
    close() {
      this.readyState = 2
    }
    emit(type: string, data: any) {
      for (const fn of this.listeners[type] || []) fn({ data: JSON.stringify(data) })
    }
  }

  it('restoreFromTimeline rebuilds awaiting outline from timeline and confirmOutline sends round', async () => {
    const originalES = globalThis.EventSource
    ;(globalThis as any).EventSource = FakeEventSource
    FakeEventSource.instances = []
    try {
      let resumeBody: any = null
      server.use(
        http.get('/api/tasks/t-r/timeline', () => HttpResponse.json({
          success: true,
          task_id: 't-r',
          status: 'interrupted',
          awaiting_approval: true,
          pending_approval_round: 3,
          outline: { title: '恢复的大纲', sections: [{ id: 's1', title: '章节一' }] },
          events: [{ event_id: 'x1', type: 'awaiting_approval', seq: 1, data: { round: 3, outline: { title: '恢复的大纲', sections: [{ id: 's1', title: '章节一' }] } } }],
        })),
        http.post('/api/tasks/t-r/resume', async ({ request }) => {
          resumeBody = await request.json()
          return HttpResponse.json({ success: true, delivered: true })
        })
      )
      const { useTaskStream } = await import('@/composables/useTaskStream')
      const stream = useTaskStream()
      stream.currentTaskId.value = 't-r'
      const tl = await stream.restoreFromTimeline('t-r')
      expect(tl?.awaiting_approval).toBe(true)
      expect(stream.waitingForOutline.value).toBe(true)
      expect(stream.approvalRound.value).toBe(3)
      expect(stream.outlineData.value?.title).toBe('恢复的大纲')
      expect(stream.outlineData.value?.sections_titles).toEqual(['章节一'])
      expect(stream.restored.value).toBe(true)
      await stream.confirmOutline('accept')
      expect(resumeBody).toEqual({ action: 'accept', round: 3 })
      expect(stream.waitingForOutline.value).toBe(false)
    } finally {
      ;(globalThis as any).EventSource = originalES
    }
  })

  it('TS complete event with result_ref hydrates markdown and citations from history record', async () => {
    const originalES = globalThis.EventSource
    ;(globalThis as any).EventSource = FakeEventSource
    FakeEventSource.instances = []
    try {
      server.use(
        http.get('/api/history/hist-1', () => HttpResponse.json({
          success: true,
          record: { id: 'hist-1', topic: 'T', content_type: 'blog', created_at: '2026-01-01', markdown_content: '# 正文内容', citations: JSON.stringify([{ url: 'https://a', title: 'A', domain: 'a', snippet: 's' }]) },
        }))
      )
      const { useTaskStream } = await import('@/composables/useTaskStream')
      const stream = useTaskStream()
      stream.connectSSE('t-ts')
      const es = FakeEventSource.instances[FakeEventSource.instances.length - 1]
      expect(es.url).toContain('/api/tasks/t-ts/stream')
      // TS 主链路 progress 事件（逻辑类型 awaiting_approval）
      es.emit('progress', { event_type: 'awaiting_approval', round: 1, outline: { title: 'T', sections: [{ id: 's1', title: '一' }] }, stage: 'outline_review', message: '等待确认大纲', seq: 2, event_id: 'ev-a' })
      expect(stream.waitingForOutline.value).toBe(true)
      expect(stream.approvalRound.value).toBe(1)
      expect(stream.outlineData.value?.sections_titles).toEqual(['一'])
      // 重复 event_id 被去重
      const countBefore = stream.progressItems.value.length
      es.emit('progress', { event_type: 'awaiting_approval', round: 1, stage: 'outline_review', message: '等待确认大纲', seq: 2, event_id: 'ev-a' })
      expect(stream.progressItems.value.length).toBe(countBefore)
      es.emit('progress', { event_type: 'outline_confirmed', round: 1, stage: 'outline_confirmed', message: '大纲已确认，开始写作', seq: 3, event_id: 'ev-b' })
      expect(stream.waitingForOutline.value).toBe(false)
      // complete 只带 result_ref → 异步补齐正文与引用
      es.emit('complete', { stage: 'done', message: '任务完成', result_ref: 'hist-1', word_count: 100 })
      expect(stream.completedBlogId.value).toBe('hist-1')
      await new Promise((r) => setTimeout(r, 30))
      expect(stream.previewContent.value).toBe('# 正文内容')
      expect(stream.citations.value[0].title).toBe('A')
    } finally {
      ;(globalThis as any).EventSource = originalES
    }
  })

  it('cancelled event marks stream cancelled and closes', async () => {
    const originalES = globalThis.EventSource
    ;(globalThis as any).EventSource = FakeEventSource
    FakeEventSource.instances = []
    try {
      const { useTaskStream } = await import('@/composables/useTaskStream')
      const stream = useTaskStream()
      stream.connectSSE('t-c')
      const es = FakeEventSource.instances[FakeEventSource.instances.length - 1]
      es.emit('cancelled', { message: '任务已取消' })
      expect(stream.statusBadge.value).toBe('已取消')
      expect(stream.isLoading.value).toBe(false)
    } finally {
      ;(globalThis as any).EventSource = originalES
    }
  })
})
