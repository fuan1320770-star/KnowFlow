/**
 * 阶段 3 — 工作空间/SSO 客户端测试：
 * - api：令牌/当前空间存取、createBlogTask 自动携带 workspace_id 与 Authorization、createTaskStream 带 token/last_id、
 *   getTaskTimeline / resumeTaskWithRound、工作空间 REST 封装；
 * - store：load（当前空间校验回落）、setCurrent（switchEpoch + workspace-changed 事件）、create。
 */
import { describe, it, expect, beforeAll, afterAll, afterEach, beforeEach, vi } from 'vitest'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { setActivePinia, createPinia } from 'pinia'
import {
  setAuthToken,
  getAuthToken,
  setCurrentWorkspaceId,
  getCurrentWorkspaceId,
  createBlogTask,
  createMiniBlogTask,
  createTaskStream,
  getTaskTimeline,
  resumeTaskWithRound,
  getAuthMe,
  listWorkspaces,
  listWorkspaceTasks,
  listWorkspaceApprovals,
  getWorkspaceUsage,
  upsertWorkspaceMember,
  removeWorkspaceMember,
  ssoAuthorizeUrl,
} from '@/services/api'
import { useWorkspaceStore } from '@/stores/workspace'

const server = setupServer()

beforeAll(() => server.listen({ onUnhandledRequest: 'bypass' }))
afterEach(() => {
  server.resetHandlers()
  vi.restoreAllMocks()
})
afterAll(() => server.close())

beforeEach(() => {
  localStorage.clear()
})

describe('auth token & current workspace storage', () => {
  it('persists and clears token', () => {
    expect(getAuthToken()).toBe('')
    setAuthToken('tok-1')
    expect(getAuthToken()).toBe('tok-1')
    setAuthToken('')
    expect(getAuthToken()).toBe('')
  })

  it('persists and clears current workspace id', () => {
    expect(getCurrentWorkspaceId()).toBe('')
    setCurrentWorkspaceId('ws_1')
    expect(getCurrentWorkspaceId()).toBe('ws_1')
    setCurrentWorkspaceId('')
    expect(getCurrentWorkspaceId()).toBe('')
  })
})

describe('task creation carries workspace and auth', () => {
  it('createBlogTask sends workspace_id from current workspace and Authorization header', async () => {
    localStorage.setItem('vibe-blog-token', 'token-abc')
    localStorage.setItem('vibe-blog-workspace', 'ws_team')
    let body: any = null
    let auth = ''
    server.use(
      http.post('/api/blog/generate', async ({ request }) => {
        body = await request.json()
        auth = request.headers.get('authorization') || ''
        return HttpResponse.json({ success: true, task_id: 't1' })
      })
    )
    const result = await createBlogTask({ topic: 'hello' })
    expect(result.task_id).toBe('t1')
    expect(body.workspace_id).toBe('ws_team')
    expect(body.topic).toBe('hello')
    expect(auth).toBe('Bearer token-abc')
  })

  it('explicit workspace_id overrides current workspace', async () => {
    localStorage.setItem('vibe-blog-workspace', 'ws_team')
    let body: any = null
    server.use(
      http.post('/api/blog/generate/mini', async ({ request }) => {
        body = await request.json()
        return HttpResponse.json({ success: true, task_id: 't2' })
      })
    )
    await createMiniBlogTask({ topic: 'x', workspace_id: 'ws_explicit' })
    expect(body.workspace_id).toBe('ws_explicit')
  })

  it('omits workspace_id when none selected', async () => {
    let body: any = null
    server.use(
      http.post('/api/blog/generate', async ({ request }) => {
        body = await request.json()
        return HttpResponse.json({ success: true, task_id: 't3' })
      })
    )
    await createBlogTask({ topic: 'x' })
    expect(body.workspace_id).toBeUndefined()
  })
})

describe('SSE stream connection', () => {
  class FakeEventSource {
    url: string
    constructor(url: string) {
      this.url = url
    }
  }

  it('createTaskStream appends token and last_id query params', () => {
    const original = globalThis.EventSource
    ;(globalThis as any).EventSource = FakeEventSource
    try {
      localStorage.setItem('vibe-blog-token', 'tok-sse')
      const es = createTaskStream('task-1', '1700000-0') as unknown as FakeEventSource
      expect(es.url).toContain('/api/tasks/task-1/stream?')
      expect(es.url).toContain('token=tok-sse')
      expect(es.url).toContain('last_id=1700000-0')
      // 无 token 时只带 last_id
      localStorage.removeItem('vibe-blog-token')
      const es2 = createTaskStream('task-2') as unknown as FakeEventSource
      expect(es2.url).toBe('/api/tasks/task-2/stream')
    } finally {
      ;(globalThis as any).EventSource = original
    }
  })
})

describe('timeline & approval round API', () => {
  it('getTaskTimeline returns timeline payload with auth header', async () => {
    localStorage.setItem('vibe-blog-token', 'tok-tl')
    let auth = ''
    server.use(
      http.get('/api/tasks/t-1/timeline', ({ request }) => {
        auth = request.headers.get('authorization') || ''
        return HttpResponse.json({
          success: true,
          task_id: 't-1',
          status: 'interrupted',
          awaiting_approval: true,
          pending_approval_round: 2,
          outline: { title: '大纲', sections: [{ id: 's1', title: '一' }] },
          events: [{ event_id: 'e1', type: 'awaiting_approval', seq: 1, data: { round: 2 } }],
        })
      })
    )
    const tl = await getTaskTimeline('t-1')
    expect(tl.success).toBe(true)
    expect(tl.awaiting_approval).toBe(true)
    expect(tl.pending_approval_round).toBe(2)
    expect(tl.outline?.title).toBe('大纲')
    expect(auth).toBe('Bearer tok-tl')
  })

  it('resumeTaskWithRound sends round in body', async () => {
    let body: any = null
    server.use(
      http.post('/api/tasks/t-1/resume', async ({ request }) => {
        body = await request.json()
        return HttpResponse.json({ success: true, duplicate: false, delivered: true })
      })
    )
    const resp = await resumeTaskWithRound('t-1', 'accept', undefined, 2)
    expect(resp.success).toBe(true)
    expect(body).toEqual({ action: 'accept', round: 2 })
  })

  it('resumeTaskWithRound omits round when not provided', async () => {
    let body: any = null
    server.use(
      http.post('/api/tasks/t-1/resume', async ({ request }) => {
        body = await request.json()
        return HttpResponse.json({ success: true })
      })
    )
    await resumeTaskWithRound('t-1', 'edit', { title: 't' })
    expect(body.action).toBe('edit')
    expect('round' in body).toBe(false)
  })
})

describe('workspace REST helpers', () => {
  it('auth me / list / tasks / approvals / usage / members', async () => {
    localStorage.setItem('vibe-blog-token', 'tok-ws')
    let seenAuth = ''
    server.use(
      http.get('/api/auth/me', ({ request }) => {
        seenAuth = request.headers.get('authorization') || ''
        return HttpResponse.json({ success: true, user: { user_id: 'u1', display_name: '张三', roles: ['user'], is_admin: false, authenticated: true } })
      }),
      http.get('/api/workspaces', () => HttpResponse.json({ success: true, workspaces: [{ id: 'ws1', name: '研发', permissions: ['task:read'] }], current: 'ws1' })),
      http.get('/api/workspaces/ws1/tasks', ({ request }) => {
        const url = new URL(request.url)
        return HttpResponse.json({ success: true, items: [{ task_id: 't1', status: 'running' }], total: 1, page: Number(url.searchParams.get('page') || 1), pages: 1 })
      }),
      http.get('/api/workspaces/ws1/approvals', () => HttpResponse.json({ success: true, items: [{ task_id: 't1', pending_approval_round: 1 }], total: 1, can_approve: true })),
      http.get('/api/workspaces/ws1/usage', () => HttpResponse.json({ success: true, summary: { tasks: 1, terminal_by_status: {}, members: 2, llm_calls: 3, cost_usd: 0.01, degraded_llm_calls: 0, by_owner: {} } })),
      http.post('/api/workspaces/ws1/members', () => HttpResponse.json({ success: true })),
      http.delete('/api/workspaces/ws1/members/u2', () => HttpResponse.json({ success: true, removed: true }))
    )
    const me = await getAuthMe()
    expect(me.user?.display_name).toBe('张三')
    expect(seenAuth).toBe('Bearer tok-ws')
    expect((await listWorkspaces()).workspaces?.[0].name).toBe('研发')
    expect((await listWorkspaceTasks('ws1', { status: 'running', page: 2 })).total).toBe(1)
    expect((await listWorkspaceApprovals('ws1')).can_approve).toBe(true)
    expect((await getWorkspaceUsage('ws1')).summary?.llm_calls).toBe(3)
    expect((await upsertWorkspaceMember('ws1', 'u2', 'creator')).success).toBe(true)
    expect((await removeWorkspaceMember('ws1', 'u2')).success).toBe(true)
  })

  it('ssoAuthorizeUrl encodes redirect', () => {
    expect(ssoAuthorizeUrl('feishu', '/workspace')).toBe('/api/auth/feishu/authorize?redirect=%2Fworkspace')
    expect(ssoAuthorizeUrl('oidc')).toBe('/api/auth/oidc/authorize')
  })
})

describe('useWorkspaceStore', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
  })

  it('loads workspaces and falls back when stored current id is inaccessible', async () => {
    localStorage.setItem('vibe-blog-workspace', 'ws_removed')
    server.use(
      http.get('/api/auth/me', () => HttpResponse.json({ success: true, user: { user_id: 'u1', display_name: 'A', roles: [], is_admin: false, authenticated: true } })),
      http.get('/api/workspaces', () => HttpResponse.json({
        success: true, current: 'ws_b',
        workspaces: [
          { id: 'ws_a', name: 'A', member_role: 'creator', permissions: ['task:create', 'task:read'] },
          { id: 'ws_b', name: 'B', member_role: 'approver', permissions: ['task:read', 'task:approve'] },
        ],
      }))
    )
    const store = useWorkspaceStore()
    await store.load()
    expect(store.workspaces).toHaveLength(2)
    // 被移出的空间自动回落到服务端令牌当前空间
    expect(store.currentId).toBe('ws_b')
    expect(localStorage.getItem('vibe-blog-workspace')).toBe('ws_b')
    expect(store.canApprove).toBe(true)
    expect(store.canCreate).toBe(false) // approver 无 task:create
    expect(store.current?.name).toBe('B')
  })

  it('setCurrent bumps epoch and dispatches workspace-changed', async () => {
    const events: any[] = []
    const handler = (e: Event) => events.push((e as CustomEvent).detail)
    window.addEventListener('workspace-changed', handler)
    try {
      const store = useWorkspaceStore()
      store.workspaces = [{ id: 'w1', name: '一', permissions: [] }, { id: 'w2', name: '二', permissions: ['task:create'] }]
      store.setCurrent('w2')
      expect(store.currentId).toBe('w2')
      expect(localStorage.getItem('vibe-blog-workspace')).toBe('w2')
      expect(store.switchEpoch).toBe(1)
      expect(events).toEqual([{ workspaceId: 'w2' }])
      expect(store.canCreate).toBe(true)
    } finally {
      window.removeEventListener('workspace-changed', handler)
    }
  })

  it('create appends new workspace and switches to it', async () => {
    server.use(
      http.post('/api/workspaces', async ({ request }) => {
        const body: any = await request.json()
        return HttpResponse.json({ success: true, workspace: { id: 'ws_new', name: body.name } }, { status: 201 })
      })
    )
    const store = useWorkspaceStore()
    const resp = await store.create('新空间', '描述')
    expect(resp.success).toBe(true)
    expect(store.currentId).toBe('ws_new')
    expect(store.workspaces.some((w) => w.id === 'ws_new' && w.member_role === 'admin')).toBe(true)
  })
})
