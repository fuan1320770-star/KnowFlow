import { ref, readonly } from 'vue'
import { authHeaders, getCurrentWorkspaceId } from '@/services/api'

/**
 * 阶段 4：发布作业（显式确认 + 回执对账）
 */
export interface PublishJob {
  job_id: string
  workflow_id?: string
  engine?: string
  platform: string
  status: string
  pending_confirmation_round?: number
  confirmation_round?: number
  attempts?: number
  url?: string
  error?: string
  detail?: string
  history_id?: string
}

/**
 * 发布状态接口
 */
export interface PublishStatus {
  show: boolean
  success: boolean
  message: string
  url: string
}

/**
 * Cookie 接口
 */
export interface Cookie {
  name: string
  value: string
  domain: string
}

export interface PublishAccountStatus {
  platform: string
  platform_name: string
  bound: boolean
  account_id: string
  updated_at: string
}

/**
 * 发布功能 Composable
 *
 * 功能：
 * - 发布到各平台（CSDN、知乎、掘金）
 * - Cookie 解析
 * - 发布状态管理
 */
export function usePublish() {
  const showPublishModal = ref(false)
  const publishPlatform = ref('csdn')
  const publishCookie = ref('')
  const isPublishing = ref(false)
  const isBindingAccount = ref(false)
  const publishAccountStatus = ref<PublishAccountStatus | null>(null)
  const publishStatus = ref<PublishStatus>({
    show: false,
    success: false,
    message: '',
    url: ''
  })
  const showCookieHelp = ref(false)
  // 阶段 4：待显式确认的发布作业（POST /api/publish 返回 202 pending_confirmation）
  const pendingPublishJob = ref<PublishJob | null>(null)
  const isConfirmingPublish = ref(false)
  let jobPollTimer: ReturnType<typeof setTimeout> | null = null

  /**
   * 打开发布弹窗
   */
  const openPublishModal = (
    content: string,
    onError: (message: string) => void
  ) => {
    if (!content) {
      onError('没有可发布的内容')
      return
    }
    showPublishModal.value = true
    publishStatus.value = { show: false, success: false, message: '', url: '' }
    refreshPublishAccountStatus()
  }

  /**
   * 关闭发布弹窗
   */
  const closePublishModal = () => {
    showPublishModal.value = false
    publishCookie.value = ''
    showCookieHelp.value = false
    pendingPublishJob.value = null
    if (jobPollTimer) {
      clearTimeout(jobPollTimer)
      jobPollTimer = null
    }
  }

  const _publishHeaders = (withJson = false): Record<string, string> => {
    const extra: Record<string, string> = {}
    if (withJson) extra['Content-Type'] = 'application/json'
    const headers = authHeaders(extra)
    const workspaceId = getCurrentWorkspaceId()
    if (workspaceId) headers['X-Workspace-Id'] = workspaceId
    return headers
  }

  const _describeJobStatus = (job: PublishJob) => {
    switch (job.status) {
      case 'published':
        publishStatus.value = { show: true, success: true, message: '✅ 发布成功！', url: job.url || '' }
        return true
      case 'manual_review':
        publishStatus.value = { show: true, success: false, message: '⚠️ 发布结果未知，已转人工核对（请勿重复发布）', url: job.url || '' }
        return true
      case 'rejected':
      case 'cancelled':
      case 'timeout':
      case 'failed':
        publishStatus.value = { show: true, success: false, message: '❌ ' + (job.error || job.detail || '发布未完成'), url: job.url || '' }
        return true
      default:
        return false
    }
  }

  const _pollPublishJob = async (jobId: string, attempts = 0) => {
    try {
      const response = await fetch(`/api/publish/jobs/${encodeURIComponent(jobId)}`, { headers: _publishHeaders() })
      const data = await response.json()
      if (!data.success) return
      pendingPublishJob.value = data.job
      if (_describeJobStatus(data.job)) {
        pendingPublishJob.value = null
        isPublishing.value = false
        return
      }
      publishStatus.value = {
        show: true, success: false, url: '',
        message: `⏳ 发布中（${data.job.status}）...`
      }
    } catch (e) {
      // 轮询失败继续等待
    }
    if (attempts < 60) {
      jobPollTimer = setTimeout(() => { _pollPublishJob(jobId, attempts + 1) }, 1500)
    } else {
      isPublishing.value = false
    }
  }

  /**
   * 显式确认发布（approve/reject）：未确认时后端不会执行发布
   */
  const confirmPublishJob = async (action: 'approve' | 'reject', onError?: (message: string) => void) => {
    const job = pendingPublishJob.value
    if (!job || isConfirmingPublish.value) return
    isConfirmingPublish.value = true
    try {
      const response = await fetch(`/api/publish/jobs/${encodeURIComponent(job.job_id)}/confirm`, {
        method: 'POST',
        headers: _publishHeaders(true),
        body: JSON.stringify({ action, request_id: `ui-${job.job_id}-${job.pending_confirmation_round || 1}` })
      })
      const data = await response.json()
      if (!data.success) {
        onError?.(data.error || '确认发布失败')
        publishStatus.value = { show: true, success: false, message: '❌ ' + (data.error || '确认发布失败'), url: '' }
        return
      }
      pendingPublishJob.value = null
      if (action === 'reject') {
        publishStatus.value = { show: true, success: false, message: '已取消本次发布', url: '' }
        isPublishing.value = false
        return
      }
      publishStatus.value = { show: true, success: false, message: '⏳ 已确认，正在发布...', url: '' }
      isPublishing.value = true
      _pollPublishJob(job.job_id)
    } catch (error: any) {
      onError?.('确认发布失败: ' + error.message)
      publishStatus.value = { show: true, success: false, message: '❌ 确认发布失败: ' + error.message, url: '' }
      isPublishing.value = false
    } finally {
      isConfirmingPublish.value = false
    }
  }

  /**
   * 查询当前平台是否已扫码绑定账号
   */
  const refreshPublishAccountStatus = async () => {
    try {
      const response = await fetch(`/api/publish/accounts?platform=${encodeURIComponent(publishPlatform.value)}`, { headers: _publishHeaders() })
      const data = await response.json()
      publishAccountStatus.value = data.success ? data.account : null
    } catch (e) {
      publishAccountStatus.value = null
    }
  }

  /**
   * 打开浏览器扫码/网页登录，并保存后端登录态
   */
  const bindPublishAccount = async (onError: (message: string) => void) => {
    if (isBindingAccount.value) return
    isBindingAccount.value = true
    publishStatus.value = {
      show: true,
      success: false,
      message: '请在弹出的浏览器窗口中扫码/登录，完成后会自动绑定账号...',
      url: ''
    }
    try {
      const response = await fetch('/api/publish/accounts/bind', {
        method: 'POST',
        headers: _publishHeaders(true),
        body: JSON.stringify({
          platform: publishPlatform.value,
          timeout_seconds: 180
        })
      })
      const data = await response.json()
      if (data.success) {
        publishAccountStatus.value = data.account
        publishStatus.value = {
          show: true,
          success: true,
          message: data.message || '账号绑定成功，后续可直接发布',
          url: ''
        }
      } else {
        onError(data.error || data.message || '账号绑定失败')
        publishStatus.value = {
          show: true,
          success: false,
          message: '❌ ' + (data.error || data.message || '账号绑定失败'),
          url: ''
        }
      }
    } catch (error: any) {
      onError('账号绑定失败: ' + error.message)
      publishStatus.value = {
        show: true,
        success: false,
        message: '❌ 账号绑定失败: ' + error.message,
        url: ''
      }
    } finally {
      isBindingAccount.value = false
    }
  }

  /**
   * 解析 Cookie 字符串
   */
  const parseCookieString = (cookieStr: string, platform: string): Cookie[] => {
    const domainMap: Record<string, string> = {
      'csdn': '.csdn.net',
      'zhihu': '.zhihu.com',
      'juejin': '.juejin.cn'
    }
    const domain = domainMap[platform] || '.csdn.net'

    const cookies: Cookie[] = []
    const pairs = cookieStr.split(';')
    for (const pair of pairs) {
      const trimmed = pair.trim()
      if (!trimmed) continue

      const eqIndex = trimmed.indexOf('=')
      if (eqIndex === -1) continue

      const name = trimmed.substring(0, eqIndex).trim()
      const value = trimmed.substring(eqIndex + 1).trim()

      if (name) {
        cookies.push({ name, value, domain })
      }
    }
    return cookies
  }

  /**
   * 执行发布
   */
  const doPublish = async (
    title: string,
    content: string,
    onError: (message: string) => void,
    historyId?: string
  ) => {
    await refreshPublishAccountStatus()
    if (!publishCookie.value.trim() && !publishAccountStatus.value?.bound) {
      onError('请先扫码绑定账号，或输入 Cookie')
      return
    }

    if (isPublishing.value) return
    isPublishing.value = true

    let cookies: Cookie[] | any[] = []
    if (publishCookie.value.trim()) {
      try {
        cookies = JSON.parse(publishCookie.value)
        if (!Array.isArray(cookies)) {
          throw new Error('not array')
        }
      } catch (e) {
        cookies = parseCookieString(publishCookie.value, publishPlatform.value)
        if (cookies.length === 0) {
          onError('Cookie 格式错误，请检查输入')
          isPublishing.value = false
          return
        }
      }
    }

    publishStatus.value = {
      show: true,
      success: false,
      message: '⏳ 正在发布，请稍候...（约 30-60 秒）',
      url: ''
    }

    try {
      const response = await fetch('/api/publish', {
        method: 'POST',
        headers: _publishHeaders(true),
        body: JSON.stringify({
          platform: publishPlatform.value,
          cookies,
          title,
          content,
          history_id: historyId || undefined
        })
      })

      const data = await response.json()

      if (data.pending_confirmation && data.job) {
        // 阶段 4：未显式确认不会发布——等待用户确认后再执行
        pendingPublishJob.value = data.job as PublishJob
        isPublishing.value = false
        publishStatus.value = {
          show: true,
          success: false,
          message: '🔐 请确认发布（确认后才会执行到平台）',
          url: ''
        }
        return
      }

      if (data.success) {
        publishStatus.value = {
          show: true,
          success: true,
          message: '✅ 发布成功！',
          url: data.url || ''
        }
      } else {
        publishStatus.value = {
          show: true,
          success: false,
          message: '❌ ' + (data.error || '发布失败'),
          url: ''
        }
      }
    } catch (error: any) {
      publishStatus.value = {
        show: true,
        success: false,
        message: '❌ 发布失败: ' + error.message,
        url: ''
      }
    } finally {
      isPublishing.value = false
    }
  }

  /**
   * 查询发布作业详情（含尝试记录与回执）
   */
  const getPublishJob = async (jobId: string): Promise<{ job?: PublishJob; attempts?: any[] } | null> => {
    try {
      const response = await fetch(`/api/publish/jobs/${encodeURIComponent(jobId)}`, { headers: _publishHeaders() })
      const data = await response.json()
      return data.success ? { job: data.job, attempts: data.attempts } : null
    } catch {
      return null
    }
  }

  /**
   * 发布回执对账（结果未知时核对本地账本与远端状态）
   */
  const reconcilePublishJob = async (jobId: string): Promise<{ status?: string; url?: string; detail?: string } | null> => {
    try {
      const response = await fetch(`/api/publish/jobs/${encodeURIComponent(jobId)}/reconcile`, {
        method: 'POST',
        headers: _publishHeaders(true),
        body: JSON.stringify({})
      })
      const data = await response.json()
      return data.success ? data.reconcile : null
    } catch {
      return null
    }
  }

  return {
    // 状态（只读）
    showPublishModal: readonly(showPublishModal),
    publishPlatform,
    publishCookie,
    isPublishing: readonly(isPublishing),
    isBindingAccount: readonly(isBindingAccount),
    publishAccountStatus: readonly(publishAccountStatus),
    publishStatus: readonly(publishStatus),
    showCookieHelp,
    pendingPublishJob: readonly(pendingPublishJob),
    isConfirmingPublish: readonly(isConfirmingPublish),
    // 方法
    openPublishModal,
    closePublishModal,
    refreshPublishAccountStatus,
    bindPublishAccount,
    doPublish,
    confirmPublishJob,
    getPublishJob,
    reconcilePublishJob
  }
}
