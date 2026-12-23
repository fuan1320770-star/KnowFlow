/**
 * 阶段 3 — 团队空间页面集成测试：任务筛选/审批待办/成员管理/用量视图，以及空间切换后重新加载。
 */
import { describe, it, expect, beforeAll, afterAll, afterEach, beforeEach, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia, type Pinia } from 'pinia'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'

vi.mock('vue-router', () => ({
  useRoute: () => ({ params: {}, query: {} }),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}))

const server = setupServer()

function mountWorkspace() {
  const pinia = createPinia()
  setActivePinia(pinia)
  const wrapper = mount(Workspace, { global: { plugins: [pinia] } })
  return { wrapper, pinia }
}

beforeAll(() => server.listen({ onUnhandledRequest: 'bypass' }))
afterEach(() => server.resetHandlers())

import Workspace from '@/views/Workspace.vue'
import { useWorkspaceStore } from '@/stores/workspace'
import TaskTimeline from '@/components/workbench/TaskTimeline.vue'

const flush = async () => {
  await new Promise((r) => setTimeout(r, 0))
  await flushPromises()
}
const flushPromises = () => new Promise((r) => setTimeout(r, 0))

function workspaceHandlers(opts: { canApprove?: boolean; canManage?: boolean } = {}) {
  return [
    http.get('/api/config', () => HttpResponse.json({ success: true, config: { features: {}, sso: { feishu: false, oidc: false } } })),
    http.get('/api/auth/me', () => HttpResponse.json({ success: true, user: { user_id: 'u1', display_name: '张三', roles: [], is_admin: false, authenticated: true } })),
    http.get('/api/workspaces', () => HttpResponse.json({
      success: true,
      current: 'ws1',
      workspaces: [{ id: 'ws1', name: '研发一部', description: '团队空间', member_role: opts.canManage ? 'admin' : 'approver', permissions: opts.canManage ? ['workspace:admin', 'task:read', 'task:approve', 'task:create'] : ['task:read', 'task:approve'] }],
    })),
    http.get('/api/workspaces/ws1/tasks', () => HttpResponse.json({
      success: true, total: 2, page: 1, pages: 1,
      items: [
        { task_id: 't1', name: 'AI 工程实践', status: 'interrupted', engine: 'temporal', owner_id: 'alice', progress: 30, current_stage: 'outline_review', pending_approval_round: 1, updated_at: '2026-12-24T10:00:00' },
        { task_id: 't2', name: '知识库检索', status: 'completed', engine: 'temporal', owner_id: 'bob', progress: 100, current_stage: 'done', settlement: { status: 'completed' }, updated_at: '2026-12-24T09:00:00' },
      ],
    })),
    http.get('/api/workspaces/ws1/approvals', () => HttpResponse.json({
      success: true, can_approve: opts.canApprove !== false, total: 1,
      items: [{ task_id: 't1', name: 'AI 工程实践', owner_id: 'alice', pending_approval_round: 1 }],
    })),
    http.get('/api/workspaces/ws1/members', () => HttpResponse.json({
      success: true, members: [{ workspace_id: 'ws1', user_id: 'alice', role: 'admin', source: 'manual', status: 'active' }, { workspace_id: 'ws1', user_id: 'u1', role: 'approver', source: 'feishu', status: 'active' }],
    })),
    http.get('/api/workspaces/ws1/usage', () => HttpResponse.json({
      success: true, summary: { tasks: 2, terminal_by_status: { completed: 1, interrupted: 1 }, members: 2, llm_calls: 3, cost_usd: 0.0123, degraded_llm_calls: 1, by_owner: { alice: { calls: 3, cost_usd: 0.0123, degraded: 1 } } },
    })),
  ]
}

describe('Workspace view', () => {
  beforeEach(() => {
    localStorage.clear()
  })

  it('renders tasks with status/engine and approval shortcut', async () => {
    server.use(...workspaceHandlers())
    const { wrapper } = mountWorkspace()
    await flush()
    expect(wrapper.text()).toContain('研发一部')
    expect(wrapper.text()).toContain('AI 工程实践')
    expect(wrapper.text()).toContain('待审批')
    expect(wrapper.findAll('tbody tr').length).toBe(2)
    expect(wrapper.text()).toContain('temporal')
    expect(wrapper.text()).toContain('去审批')
  })

  it('approvals tab lists pending items and can_approve=false shows warning', async () => {
    server.use(...workspaceHandlers({ canApprove: false }))
    const { wrapper } = mountWorkspace()
    await flush()
    const approvalsTab = wrapper.findAll('.ws-tabs button').find((b) => b.text().includes('待审批'))!
    await approvalsTab.trigger('click')
    await flush()
    expect(wrapper.find('.approval-card').exists()).toBe(true)
    expect(wrapper.find('.notice.warn').text()).toContain('没有审批权限')
  })

  it('members tab allows add member when admin and hides form otherwise', async () => {
    let posted: any = null
    server.use(
      ...workspaceHandlers({ canManage: true }),
      http.post('/api/workspaces/ws1/members', async ({ request }) => {
        posted = await request.json()
        return HttpResponse.json({ success: true })
      })
    )
    const { wrapper } = mountWorkspace()
    await flush()
    const membersTab = wrapper.findAll('.ws-tabs button').find((b) => b.text().includes('成员'))!
    await membersTab.trigger('click')
    await flush()
    expect(wrapper.find('.member-form').exists()).toBe(true)
    const input = wrapper.find('.member-form input')
    await input.setValue('newbie')
    await wrapper.find('.member-form form, form.member-form').trigger('submit')
    await flush()
    expect(posted).toEqual({ user_id: 'newbie', role: 'creator' })
    expect(wrapper.text()).toContain('u1')
    expect(wrapper.text()).toContain('feishu')
  })

  it('members tab hides management form for non-admin', async () => {
    server.use(...workspaceHandlers({ canManage: false }))
    const { wrapper } = mountWorkspace()
    await flush()
    const membersTab = wrapper.findAll('.ws-tabs button').find((b) => b.text().includes('成员'))!
    await membersTab.trigger('click')
    await flush()
    expect(wrapper.find('.member-form').exists()).toBe(false)
    expect(wrapper.find('.notice.warn').text()).toContain('仅空间管理员')
  })

  it('usage tab shows aggregated metrics and by-owner table', async () => {
    server.use(...workspaceHandlers())
    const { wrapper } = mountWorkspace()
    await flush()
    const usageTab = wrapper.findAll('.ws-tabs button').find((b) => b.text().includes('用量'))!
    await usageTab.trigger('click')
    await flush()
    expect(wrapper.text()).toContain('0.0123')
    expect(wrapper.text()).toContain('alice')
    expect(wrapper.text()).toContain('降级调用')
  })

  it('switching workspace reloads tasks for the new workspace', async () => {
    const seen: string[] = []
    server.use(...workspaceHandlers())
    // 后注册的 handler 优先（msw v2：最近一次 server.use 先匹配）
    server.use(http.get('/api/workspaces/ws2/tasks', ({ request }) => {
      seen.push(new URL(request.url).pathname)
      return HttpResponse.json({ success: true, total: 1, page: 1, pages: 1, items: [{ task_id: 'm1', name: '市场周报', status: 'running', engine: 'python', progress: 10 }] })
    }))
    server.use(http.get('/api/workspaces', () => HttpResponse.json({
      success: true, current: 'ws1',
      workspaces: [
        { id: 'ws1', name: '研发一部', member_role: 'approver', permissions: ['task:read', 'task:approve'] },
        { id: 'ws2', name: '市场部', member_role: 'creator', permissions: ['task:read', 'task:create'] },
      ],
    })))
    const { wrapper } = mountWorkspace()
    await flush()
    const store = useWorkspaceStore()
    expect(wrapper.text()).toContain('AI 工程实践')
    store.setCurrent('ws2')
    await flush()
    expect(seen).toContain('/api/workspaces/ws2/tasks')
    expect(wrapper.text()).toContain('市场周报')
    expect(wrapper.text()).toContain('市场部')
  })
})

describe('TaskTimeline component', () => {
  it('renders steps, pending items, sections and recent events', () => {
    const wrapper = mount(TaskTimeline, {
      props: {
        steps: [
          { key: 'outline', label: '大纲与确认', status: 'done', detail: '大纲已生成' },
          { key: 'writing', label: '章节写作', status: 'active' },
        ],
        events: [
          { seq: 1, eventId: 'e1', type: 'progress', stage: 'writer', message: '正在撰写：背景', time: '' },
          { seq: 2, eventId: 'e2', type: 'section_done', stage: 'writer', message: '章节完成：背景', time: '2026-12-24T10:00:00' },
        ],
        pendingItems: [{ kind: 'approval', text: '第 1 轮大纲等待确认' }],
        sections: [{ id: 's1', title: '背景', done: true }],
      },
    })
    expect(wrapper.findAll('.step').length).toBe(2)
    expect(wrapper.find('.step.active').text()).toContain('章节写作')
    expect(wrapper.find('.pending').text()).toContain('第 1 轮大纲等待确认')
    expect(wrapper.find('.sections').text()).toContain('背景')
    expect(wrapper.findAll('.events li').length).toBe(2)
  })
})
