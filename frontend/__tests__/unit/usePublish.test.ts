import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { usePublish } from '@/composables/usePublish'

function jsonResponse(body: any, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

describe('usePublish (phase 4 explicit confirmation + reconcile)', () => {
  const originalFetch = globalThis.fetch

  beforeEach(() => {
    localStorage.clear()
    localStorage.setItem('vibe-blog-token', 'tok-1')
    localStorage.setItem('vibe-blog-workspace', 'ws_1')
  })

  afterEach(() => {
    globalThis.fetch = originalFetch
    vi.useRealTimers()
  })

  it('creates a publish job and requires explicit confirmation before publishing', async () => {
    const calls: { url: string; init?: RequestInit }[] = []
    globalThis.fetch = vi.fn(async (url: any, init?: any) => {
      calls.push({ url: String(url), init })
      if (String(url).startsWith('/api/publish/accounts')) {
        return jsonResponse({ success: true, account: { platform: 'csdn', platform_name: 'CSDN', bound: true, account_id: 'default', updated_at: '' } })
      }
      if (String(url) === '/api/publish' && init?.method === 'POST') {
        return jsonResponse({ success: false, pending_confirmation: true, confirmation_required: true, job: { job_id: 'pub_1', status: 'awaiting_confirmation', pending_confirmation_round: 1, platform: 'csdn' } }, 202)
      }
      if (String(url) === '/api/publish/jobs/pub_1/confirm') {
        return jsonResponse({ success: true, delivered: true, job: { job_id: 'pub_1', status: 'publishing', pending_confirmation_round: 0 } }, 202)
      }
      if (String(url) === '/api/publish/jobs/pub_1') {
        return jsonResponse({ success: true, job: { job_id: 'pub_1', status: 'published', url: 'https://blog.csdn.net/a/1', platform: 'csdn' }, attempts: [] })
      }
      return jsonResponse({ success: false, error: 'unexpected ' + url }, 404)
    }) as any

    const pub = usePublish()
    const errors: string[] = []
    await pub.doPublish('标题', '正文', (m) => errors.push(m), 'h1')

    expect(errors).toEqual([])
    expect(pub.pendingPublishJob.value?.job_id).toBe('pub_1')
    expect(pub.isPublishing.value).toBe(false)
    expect(pub.publishStatus.value.message).toContain('请确认发布')
    const createCall = calls.find((c) => c.url === '/api/publish')!
    const createHeaders = createCall.init?.headers as Record<string, string>
    expect(createHeaders.Authorization).toBe('Bearer tok-1')
    expect(createHeaders['X-Workspace-Id']).toBe('ws_1')
    const body = JSON.parse(String(createCall.init?.body))
    expect(body.platform).toBe('csdn')
    expect(body.history_id).toBe('h1')

    await pub.confirmPublishJob('approve')
    const confirmCall = calls.find((c) => c.url === '/api/publish/jobs/pub_1/confirm')!
    expect(JSON.parse(String(confirmCall.init?.body))).toEqual({ action: 'approve', request_id: 'ui-pub_1-1' })
    await vi.waitFor(() => {
      expect(pub.publishStatus.value.success).toBe(true)
    })
    expect(pub.publishStatus.value.url).toBe('https://blog.csdn.net/a/1')
    expect(pub.pendingPublishJob.value).toBeNull()
    expect(pub.isPublishing.value).toBe(false)
  })

  it('rejecting a pending confirmation cancels the publish without polling', async () => {
    const calls: string[] = []
    globalThis.fetch = vi.fn(async (url: any) => {
      calls.push(String(url))
      if (String(url).startsWith('/api/publish/accounts')) {
        return jsonResponse({ success: true, account: { platform: 'csdn', platform_name: 'CSDN', bound: true, account_id: 'default', updated_at: '' } })
      }
      if (String(url) === '/api/publish') {
        return jsonResponse({ success: false, pending_confirmation: true, job: { job_id: 'pub_2', status: 'awaiting_confirmation', pending_confirmation_round: 1, platform: 'csdn' } }, 202)
      }
      if (String(url) === '/api/publish/jobs/pub_2/confirm') {
        return jsonResponse({ success: true, delivered: true, job: { job_id: 'pub_2', status: 'rejected', platform: 'csdn' } }, 202)
      }
      return jsonResponse({ success: true, job: { job_id: 'pub_2', status: 'rejected', platform: 'csdn' } })
    }) as any

    const pub = usePublish()
    await pub.doPublish('标题', '正文', () => {})
    expect(pub.pendingPublishJob.value?.job_id).toBe('pub_2')
    await pub.confirmPublishJob('reject')
    expect(pub.pendingPublishJob.value).toBeNull()
    expect(pub.isPublishing.value).toBe(false)
    expect(pub.publishStatus.value.message).toBe('已取消本次发布')
    expect(calls.some((c) => c === '/api/publish/jobs/pub_2')).toBe(false)
  })

  it('surfaces manual_review when publish outcome is unknown', async () => {
    globalThis.fetch = vi.fn(async (url: any) => {
      if (String(url).startsWith('/api/publish/accounts')) {
        return jsonResponse({ success: true, account: { platform: 'csdn', platform_name: 'CSDN', bound: true, account_id: 'default', updated_at: '' } })
      }
      if (String(url) === '/api/publish') {
        return jsonResponse({ success: false, pending_confirmation: true, job: { job_id: 'pub_3', status: 'awaiting_confirmation', pending_confirmation_round: 1, platform: 'csdn' } }, 202)
      }
      if (String(url) === '/api/publish/jobs/pub_3/confirm') {
        return jsonResponse({ success: true, delivered: true }, 202)
      }
      if (String(url) === '/api/publish/jobs/pub_3') {
        return jsonResponse({ success: true, job: { job_id: 'pub_3', status: 'manual_review', detail: '发布结果未知', platform: 'csdn' }, attempts: [] })
      }
      if (String(url) === '/api/publish/jobs/pub_3/reconcile') {
        return jsonResponse({ success: true, reconcile: { status: 'unknown', detail: '无法确认' } })
      }
      return jsonResponse({ success: false }, 404)
    }) as any

    const pub = usePublish()
    await pub.doPublish('标题', '正文', () => {})
    await pub.confirmPublishJob('approve')
    await vi.waitFor(() => {
      expect(pub.publishStatus.value.message).toContain('人工核对')
    })
    const reconciled = await pub.reconcilePublishJob('pub_3')
    expect(reconciled?.status).toBe('unknown')
    const detail = await pub.getPublishJob('pub_3')
    expect(detail?.job?.status).toBe('manual_review')
  })

  it('sends the session token on account status and bind requests (isolated per user)', async () => {
    const calls: { url: string; init?: RequestInit }[] = []
    globalThis.fetch = vi.fn(async (url: any, init?: any) => {
      calls.push({ url: String(url), init })
      if (String(url).startsWith('/api/publish/accounts?')) {
        return jsonResponse({ success: true, account: { platform: 'juejin', platform_name: '掘金', bound: true, account_id: 'default', updated_at: '' } })
      }
      if (String(url) === '/api/publish/accounts/bind') {
        return jsonResponse({ success: true, account: { platform: 'juejin', platform_name: '掘金', bound: true, account_id: 'default', updated_at: '' } })
      }
      return jsonResponse({ success: false }, 404)
    }) as any

    const pub = usePublish()
    pub.publishPlatform.value = 'juejin'
    await pub.refreshPublishAccountStatus()
    expect(pub.publishAccountStatus.value?.bound).toBe(true)
    const statusCall = calls.find((c) => c.url.startsWith('/api/publish/accounts?'))!
    const statusHeaders = statusCall.init?.headers as Record<string, string>
    expect(statusHeaders.Authorization).toBe('Bearer tok-1')
    expect(statusHeaders['X-Workspace-Id']).toBe('ws_1')

    await pub.bindPublishAccount(() => {})
    const bindCall = calls.find((c) => c.url === '/api/publish/accounts/bind')!
    const bindHeaders = bindCall.init?.headers as Record<string, string>
    expect(bindHeaders.Authorization).toBe('Bearer tok-1')
    expect(bindHeaders['Content-Type']).toBe('application/json')
  })
})
