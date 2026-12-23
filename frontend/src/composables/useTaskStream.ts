/**
 * useTaskStream — SSE 任务流 composable
 * 从 Home.vue 提取的通用 SSE 事件处理逻辑
 *
 * 阶段 3 增强（方案 §9.2 写作工作台）：
 * - 刷新/重连恢复：`restoreFromTimeline` 从业务库（/api/tasks/<id>/timeline）恢复当前步骤、待确认大纲与产物；
 * - TS 链路事件：outline_ready / awaiting_approval / outline_confirmed / section_done / complete（result_ref）；
 * - 审批轮次：confirmOutline 携带当前待审批轮次，避免陈旧页面对已变更轮次重复审批；
 * - 断线续传：记录 last_event_id，重连时以 last_id 继续订阅。
 */
import { ref, onUnmounted } from 'vue'
import * as api from '@/services/api'
import type { Citation } from '@/utils/citationMatcher'
import type { TokenUsageSummary } from '@/types/token'

export interface ProgressItem {
  time: string
  message: string
  type: string
  data?: any
  detail?: string
}

export interface OutlineData {
  title: string
  sections_titles: string[]
  sections: any[]
}

function normalizeOutline(raw: any): OutlineData | null {
  if (!raw || typeof raw !== 'object') return null
  const sections = Array.isArray(raw.sections) ? raw.sections : []
  const titles = Array.isArray(raw.sections_titles)
    ? raw.sections_titles
    : sections.map((s: any) => String(s?.title || ''))
  return { title: String(raw.title || ''), sections_titles: titles, sections }
}

function parseJsonList(value: any): any[] {
  if (Array.isArray(value)) return value
  if (typeof value === 'string' && value.trim()) {
    try {
      const parsed = JSON.parse(value)
      return Array.isArray(parsed) ? parsed : []
    } catch {
      return []
    }
  }
  return []
}

export function useTaskStream() {
  // 状态
  const isLoading = ref(false)
  const showProgress = ref(false)
  const progressItems = ref<ProgressItem[]>([])
  const progressText = ref('')
  const statusBadge = ref('')
  const currentTaskId = ref('')
  const previewContent = ref('')
  const savedOutputPath = ref('')
  const outlineData = ref<OutlineData | null>(null)
  const waitingForOutline = ref(false)
  const approvalRound = ref(0)
  const citations = ref<Citation[]>([])
  const completedBlogId = ref('')
  const tokenUsage = ref<TokenUsageSummary | null>(null)
  const activeSectionIndex = ref(-1)  // 当前正在写的章节索引（从 0 开始）
  const restored = ref(false)
  const wsError = ref('')
  let sectionCount = 0                // 已见章节总数

  let eventSource: EventSource | null = null
  let lastEventId = ''
  let streamTaskId = ''
  let reconnectAttempts = 0
  const sectionContentMap = new Map<string, string>()  // section_title → accumulated content
  let sectionOrder: string[] = []                       // 保持章节出现顺序
  let previewTimer: ReturnType<typeof setTimeout> | null = null

  // 重建完整预览
  const rebuildPreview = () => {
    const parts: string[] = []
    for (const title of sectionOrder) {
      const content = sectionContentMap.get(title)
      if (content) parts.push(content)
    }
    return parts.join('\n\n')
  }

  // 节流更新预览
  const throttledUpdatePreview = () => {
    if (previewTimer) return
    previewTimer = setTimeout(() => {
      previewContent.value = rebuildPreview()
      previewTimer = null
    }, 100)
  }

  // 更新 token 用量（如果 SSE 事件中有 token_usage 字段）
  const updateTokenUsage = (data: any) => {
    if (data?.token_usage) {
      tokenUsage.value = data.token_usage
    }
  }

  // 添加进度项
  const addProgressItem = (message: string, type = 'info', detail?: string) => {
    progressItems.value.push({
      time: new Date().toLocaleTimeString(),
      message,
      type,
      ...(detail ? { detail } : {}),
    })
  }

  // 更新流式项
  const updateStreamItem = (content: string) => {
    const existing = progressItems.value.find((item) => item.type === 'stream')
    if (existing) {
      existing.message = content
    } else {
      addProgressItem(content, 'stream')
    }
  }

  const getStageIcon = (stage: string) => {
    const icons: Record<string, string> = {
      start: '🚀', research: '🔍', researcher: '🔍', plan: '📋', planner: '📋', write: '✍️', writer: '✍️',
      code: '💻', review: '✅', reviewer: '✅', image: '🎨', assemble: '📦', assembler: '📦',
      outline_review: '🧾', outline_confirmed: '✅', done: '🎉', complete: '🎉', error: '❌', failed: '❌',
    }
    return icons[stage] || '○'
  }

  const applyOutlineApprovalState = (data: any) => {
    const normalized = normalizeOutline(data?.outline)
    if (normalized) outlineData.value = normalized
    if (typeof data?.round === 'number' && data.round > 0) approvalRound.value = data.round
    waitingForOutline.value = true
    progressText.value = '等待大纲确认'
    statusBadge.value = '待审批'
  }

  // 处理 TS / 投影后的 progress 事件（带 event_type 逻辑类型）
  const handleWorkflowProgress = (d: any) => {
    const logicalType = String(d?.event_type || '')
    if (logicalType === 'outline_ready') {
      const normalized = normalizeOutline(d.outline)
      if (normalized) outlineData.value = normalized
      if (typeof d.progress === 'number') progressText.value = d.message || '大纲已生成'
    } else if (logicalType === 'awaiting_approval') {
      applyOutlineApprovalState(d)
      addProgressItem(`🧾 ${d.message || '等待确认大纲'}${approvalRound.value ? `（第 ${approvalRound.value} 轮）` : ''}`, 'info')
    } else if (logicalType === 'outline_confirmed') {
      waitingForOutline.value = false
      statusBadge.value = '运行中'
      addProgressItem(`✓ ${d.message || '大纲已确认，开始写作'}`, 'success')
    } else if (logicalType === 'section_done') {
      addProgressItem(`✍️ ${d.message || '章节完成'}`, 'success')
    }
  }

  // 连接 SSE（支持断线续传：lastEventId 走 last_id 查询参数）
  const connectSSE = (taskId: string, onComplete?: (data: any) => void) => {
    // 同一任务的恢复/重连保留已恢复的预览与大纲；切换任务时清空全部状态
    if (streamTaskId !== taskId) {
      streamTaskId = taskId
      lastEventId = ''
      reconnectAttempts = 0
      seenEventIds.clear()
      sectionContentMap.clear()
      sectionOrder = []
      sectionCount = 0
      activeSectionIndex.value = -1
      previewContent.value = ''
      savedOutputPath.value = ''
      citations.value = []
      completedBlogId.value = ''
      outlineData.value = null
      waitingForOutline.value = false
      approvalRound.value = 0
    }
    const es = api.createTaskStream(taskId, lastEventId)
    eventSource = es

    es.addEventListener('connected', () => {
      addProgressItem('🔗 已连接到服务器')
      if (!waitingForOutline.value) statusBadge.value = '运行中'
    })

    es.addEventListener('progress', (e: MessageEvent) => {
      if (e.lastEventId) lastEventId = e.lastEventId
      let d: any = {}
      try { d = JSON.parse(e.data) } catch { return }
      updateTokenUsage(d)
      // 重复事件（重连回放已处理过的 seq）跳过
      if (d.event_id && seenEventIds.has(d.event_id)) return
      if (d.event_id) seenEventIds.add(d.event_id)
      if (d.event_type) handleWorkflowProgress(d)
      const icon = getStageIcon(d.stage)
      addProgressItem(`${icon} ${d.message || d.stage || '进度更新'}`, d.stage === 'error' || d.stage === 'failed' ? 'error' : 'info')
      if (d.event_type !== 'awaiting_approval' && d.event_type !== 'outline_confirmed') progressText.value = d.message || progressText.value
    })

    es.addEventListener('log', (e: MessageEvent) => {
      if (e.lastEventId) lastEventId = e.lastEventId
      const d = JSON.parse(e.data)
      let icon = '📝'
      const loggerIcons: Record<string, string> = {
        generator: '⚙️', researcher: '🔍', planner: '📋', writer: '✍️',
        questioner: '❓', coder: '💻', artist: '🎨', reviewer: '✅',
        assembler: '📦', search_service: '🌐', blog_service: '🖼️',
      }
      icon = loggerIcons[d.logger] || icon
      const isSuccess = d.message?.includes('完成') || d.message?.includes('成功')
      addProgressItem(`${icon} ${d.message}`, isSuccess ? 'success' : 'info')
      progressText.value = d.message
    })

    es.addEventListener('stream', (e: MessageEvent) => {
      const d = JSON.parse(e.data)
      if (d.stage === 'outline') updateStreamItem(d.accumulated)
    })

    es.addEventListener('outline_ready', (e: MessageEvent) => {
      const d = JSON.parse(e.data)
      outlineData.value = {
        title: d.title || '',
        sections_titles: d.sections_titles || [],
        sections: d.sections || [],
      }
      waitingForOutline.value = true
      addProgressItem('📋 大纲已生成，等待确认...', 'info')
      progressText.value = '等待大纲确认'
    })

    es.addEventListener('writing_chunk', (e: MessageEvent) => {
      const d = JSON.parse(e.data)
      const sectionTitle = d.section_title || '_default'
      // 注册新章节（保持出现顺序）
      if (!sectionContentMap.has(sectionTitle)) {
        sectionContentMap.set(sectionTitle, '')
        sectionOrder.push(sectionTitle)
        sectionCount++
        activeSectionIndex.value = sectionCount - 1
      }
      if (d.accumulated) {
        sectionContentMap.set(sectionTitle, d.accumulated)
      } else if (d.delta) {
        sectionContentMap.set(sectionTitle, (sectionContentMap.get(sectionTitle) || '') + d.delta)
      }
      throttledUpdatePreview()
    })

    es.addEventListener('result', (e: MessageEvent) => {
      const d = JSON.parse(e.data)
      updateTokenUsage(d)
      const data = d.data || {}

      switch (d.type) {
        case 'search_started':
          progressItems.value.push({
            time: new Date().toLocaleTimeString(),
            message: `🔍 搜索: ${data.query || ''}`,
            type: 'search',
            data: { query: data.query, searching: true },
          })
          break
        case 'search_results': {
          // 替换最近一个 searching 骨架屏项（优先匹配 query，否则匹配任意 searching）
          let searchingIdx = -1
          for (let si = progressItems.value.length - 1; si >= 0; si--) {
            const it = progressItems.value[si]
            if (it.type === 'search' && it.data?.searching) {
              if (it.data?.query === data.query) {
                searchingIdx = si
                break
              }
              if (searchingIdx < 0) searchingIdx = si
            }
          }
          if (searchingIdx >= 0) {
            progressItems.value[searchingIdx] = {
              time: new Date().toLocaleTimeString(),
              message: `🔍 ${data.query || '搜索结果'}`,
              type: 'search',
              data,
            }
          } else {
            progressItems.value.push({
              time: new Date().toLocaleTimeString(),
              message: `🔍 ${data.query || '搜索结果'}`,
              type: 'search',
              data,
            })
          }
          break
        }
        case 'crawl_completed':
          if (data.url) {
            progressItems.value.push({
              time: new Date().toLocaleTimeString(),
              message: `📖 正在阅读: ${data.title || data.url}`,
              type: 'crawl',
              data,
            })
          } else if (data.count) {
            addProgressItem(`📖 深度抓取完成: ${data.count} 篇高质量素材`, 'success')
          }
          break
        case 'search_completed':
          // 将残留的 searching 骨架屏转换为完成状态（不删除，保留动画体验）
          for (let ci = progressItems.value.length - 1; ci >= 0; ci--) {
            const it = progressItems.value[ci]
            if (it.type === 'search' && it.data?.searching) {
              progressItems.value[ci] = {
                time: new Date().toLocaleTimeString(),
                message: `✅ 搜索完成: ${it.data?.query || ''}`,
                type: 'success',
              }
            }
          }
          addProgressItem(`✅ ${data.message || '搜索完成'}`, 'success')
          break
        case 'researcher_complete':
          // 兜底：清除所有残留的 searching 骨架屏
          for (let ci = progressItems.value.length - 1; ci >= 0; ci--) {
            const it = progressItems.value[ci]
            if (it.type === 'search' && it.data?.searching) {
              progressItems.value.splice(ci, 1)
            }
          }
          if (data.document_count > 0 || data.web_count > 0) {
            addProgressItem(`📊 知识来源: 文档 ${data.document_count} 条, 网络 ${data.web_count} 条`, 'info')
          }
          if (data.key_concepts?.length > 0) {
            addProgressItem(`💡 核心概念: ${data.key_concepts.join(', ')}`, 'success')
          }
          addProgressItem('素材收集阶段结束', 'divider')
          break
        case 'outline_complete':
          if (data.sections_titles?.length > 0) {
            const titles = data.sections_titles.map((t: string, i: number) => `${i + 1}. ${t}`).join('\n')
            addProgressItem(`📋 大纲: ${data.title}`, 'success', titles)
          }
          addProgressItem('大纲规划阶段结束', 'divider')
          break
        case 'section_complete':
          addProgressItem(`✍️ 章节 ${data.section_index} 完成: ${data.title} (${data.content_length} 字)`, 'success')
          break
        case 'check_knowledge_complete':
          if (data.gaps_count > 0) {
            addProgressItem(`🔎 知识空白: ${data.gaps_count} 个 (搜索 ${data.search_count}/${data.max_search_count})`, 'info', data.gaps?.join('\n'))
          }
          break
        case 'refine_search_complete':
          addProgressItem(`🌐 第 ${data.round} 轮搜索: 获取 ${data.results_count} 条结果`, 'info')
          break
        case 'enhance_knowledge_complete':
          addProgressItem(`📚 内容增强完成: 累积知识 ${data.knowledge_length} 字`, 'success')
          break
        case 'questioner_complete':
          addProgressItem(data.needs_deepen ? '❓ 内容需要深化' : '✅ 内容深度检查通过', data.needs_deepen ? 'info' : 'success')
          break
        case 'coder_complete':
          addProgressItem(`💻 代码示例: ${data.code_blocks_count} 个代码块`, 'success')
          break
        case 'artist_complete':
          addProgressItem(`🎨 配图描述: ${data.images_count} 张`, 'success')
          break
        case 'reviewer_complete':
          addProgressItem(`✅ 质量审核: ${data.score} 分 ${data.passed ? '通过' : '需修订'}`, data.passed ? 'success' : 'warning')
          addProgressItem('内容审核阶段结束', 'divider')
          break
        case 'assembler_complete':
          addProgressItem(`📦 文档组装完成: ${data.markdown_length} 字`, 'success')
          addProgressItem('文档组装阶段结束', 'divider')
          break
        default:
          if (data.message) {
            addProgressItem(`📌 ${data.message}`, 'info')
          }
      }
    })

    es.addEventListener('complete', (e: MessageEvent) => {
      const d = JSON.parse(e.data)
      updateTokenUsage(d)
      addProgressItem('🎉 生成完成！', 'success')
      statusBadge.value = '已完成'
      progressText.value = '生成完成'
      isLoading.value = false
      waitingForOutline.value = false

      if (d.citations) {
        citations.value = d.citations
      }
      if (d.markdown) {
        previewContent.value = d.markdown
      }
      savedOutputPath.value = d.saved_path || ''
      completedBlogId.value = d.id || d.result_ref || d.history_id || d.book_id || ''
      if (completedBlogId.value && (!d.markdown || !d.citations)) {
        // TS 主链路 complete 事件只带 result_ref：从产物记录补齐正文与引用
        void hydrateFromHistory(completedBlogId.value)
      }

      es.close()
      eventSource = null

      onComplete?.(d)
    })

    es.addEventListener('cancelled', (e: MessageEvent) => {
      let d: any = {}
      try { d = JSON.parse(e.data) } catch { /* ignore */ }
      addProgressItem(`⏹️ ${d.message || '任务已取消'}`, 'error')
      statusBadge.value = '已取消'
      progressText.value = '任务已取消'
      isLoading.value = false
      waitingForOutline.value = false
      es.close()
      eventSource = null
    })

    es.addEventListener('error', (e: MessageEvent) => {
      if (e.data) {
        const d = JSON.parse(e.data)
        addProgressItem(`❌ 错误: ${d.message}`, 'error')
      }
      statusBadge.value = '错误'
      isLoading.value = false
      if ((e as any).lastEventId) lastEventId = (e as any).lastEventId
    })

    es.onerror = () => {
      if (es.readyState === EventSource.CLOSED) {
        if (!isLoading.value) {
          addProgressItem('🔌 连接已关闭')
        } else if (reconnectAttempts < 3) {
          // 连接被服务端关闭但任务未终态：以时间线恢复后重连（游标续传 + 事件去重）
          reconnectAttempts += 1
          void restoreAndReconnect(taskId, onComplete)
        } else {
          addProgressItem('🔌 连接已断开，请刷新页面恢复任务状态', 'error')
          isLoading.value = false
        }
      }
    }
  }

  const seenEventIds = new Set<string>()

  // 从产物记录补齐正文与引用（TS 链路 complete 事件只带 result_ref）
  const hydrateFromHistory = async (historyId: string) => {
    try {
      const resp = await api.getHistoryRecord(historyId)
      if (!resp.success || !resp.record) return
      const rec = resp.record as any
      if (!previewContent.value && rec.markdown_content) previewContent.value = rec.markdown_content
      if (!citations.value.length) citations.value = parseJsonList(rec.citations)
    } catch {
      // 补齐失败不影响主流程
    }
  }

  /**
   * 刷新/重连恢复（阶段 3）：从业务库时间线恢复步骤、大纲待确认、产物与游标。
   * 返回时间线对象（失败为 null）。
   */
  const restoreFromTimeline = async (taskId: string): Promise<api.TaskTimeline | null> => {
    try {
      const tl = await api.getTaskTimeline(taskId)
      if (!tl.success) {
        wsError.value = tl.error_message || tl.error || ''
        return null
      }
      wsError.value = ''
      restored.value = true
      seenEventIds.clear()
      progressItems.value = []
      addProgressItem(`↻ 已恢复任务 ${taskId} 状态：${tl.status || '未知'}`)

      for (const ev of tl.events || []) {
        if (ev.event_id) seenEventIds.add(ev.event_id)
        const data = ev.data || {}
        if (['outline_ready', 'awaiting_approval'].includes(ev.type) && data.outline) {
          const normalized = normalizeOutline(data.outline)
          if (normalized) outlineData.value = normalized
          if (typeof data.round === 'number' && data.round > 0) approvalRound.value = data.round
        }
        if (ev.type === 'outline_confirmed') waitingForOutline.value = false
        if (ev.type === 'section_done') addProgressItem(`✍️ ${data.message || '章节完成'}`, 'success')
        if (ev.type === 'progress' && data.message) addProgressItem(`${getStageIcon(data.stage)} ${data.message}`, data.stage === 'error' || data.stage === 'failed' ? 'error' : 'info')
      }
      if (tl.outline) {
        const normalized = normalizeOutline(tl.outline)
        if (normalized) outlineData.value = normalized
      }
      if (tl.pending_approval_round && Number(tl.pending_approval_round) > 0) approvalRound.value = Number(tl.pending_approval_round)

      const terminal = ['completed', 'failed', 'cancelled'].includes(String(tl.status || ''))
      if (tl.awaiting_approval && !terminal) {
        waitingForOutline.value = true
        if (!tl.outline) {
          // 重连时待审批但事件里没有大纲：从已恢复数据推断
          approvalRound.value = Number(tl.pending_approval_round || approvalRound.value || 1)
          waitingForOutline.value = true
        }
        isLoading.value = false
        statusBadge.value = '待审批'
        progressText.value = '等待大纲确认'
      } else if (tl.status === 'completed') {
        waitingForOutline.value = false
        isLoading.value = false
        statusBadge.value = '已完成'
        progressText.value = '生成完成'
        const ref = String(tl.result_ref || '')
        if (ref) {
          completedBlogId.value = ref
          await hydrateFromHistory(ref)
        }
      } else if (tl.status === 'failed') {
        waitingForOutline.value = false
        isLoading.value = false
        statusBadge.value = '错误'
        if (tl.error) addProgressItem(`❌ ${tl.error}`, 'error')
      } else if (tl.status === 'cancelled') {
        waitingForOutline.value = false
        isLoading.value = false
        statusBadge.value = '已取消'
      } else {
        waitingForOutline.value = false
        isLoading.value = true
        statusBadge.value = '运行中'
        if (tl.current_stage) progressText.value = String(tl.current_stage)
      }
      return tl
    } catch (err: any) {
      wsError.value = err?.message || '恢复任务状态失败'
      return null
    }
  }

  const restoreAndReconnect = async (taskId: string, onComplete?: (data: any) => void) => {
    const tl = await restoreFromTimeline(taskId)
    const terminal = tl && ['completed', 'failed', 'cancelled'].includes(String(tl.status || ''))
    if (terminal) return
    // 重新建连：lastEventId 沿用 SSE 流 id（若为空，服务端回放全量事件，由 seenEventIds/时间线去重）
    connectSSE(taskId, onComplete)
  }

  // 确认大纲（阶段 3：携带当前待审批轮次，陈旧页面不重复投递已变更轮次）
  const confirmOutline = async (action: string, editedOutline?: any) => {
    if (!currentTaskId.value) return
    waitingForOutline.value = false
    try {
      const data = await api.resumeTaskWithRound(currentTaskId.value, action as 'accept' | 'edit', editedOutline, approvalRound.value || undefined)
      if (data.success) {
        addProgressItem(action === 'accept' ? '✓ 大纲已确认，开始写作' : '✓ 大纲已修改，重新规划', 'success')
        progressText.value = '写作中...'
        statusBadge.value = '运行中'
        if (data.duplicate) addProgressItem('审批请求已处理（幂等）', 'info')
      } else {
        addProgressItem(`✗ 大纲确认失败: ${data.error || '未知错误'}`, 'error')
        if (data.delivered === false || /轮次|刷新/.test(String(data.error || ''))) {
          await restoreFromTimeline(currentTaskId.value)
        }
      }
    } catch (error: any) {
      addProgressItem(`✗ 大纲确认失败: ${error.message}`, 'error')
    }
  }

  // 停止生成
  const stopGeneration = async () => {
    if (currentTaskId.value) {
      try {
        const data = await api.cancelTask(currentTaskId.value)
        if (data.success) {
          addProgressItem('⏹️ 任务已取消', 'error')
        } else {
          addProgressItem(`⚠️ 取消失败: ${data.error}`, 'error')
        }
      } catch {
        addProgressItem('⚠️ 取消请求失败', 'error')
      }
    }
    eventSource?.close()
    eventSource = null
    statusBadge.value = '已停止'
    isLoading.value = false
    waitingForOutline.value = false
  }

  // 关闭进度
  const closeProgress = () => {
    showProgress.value = false
    eventSource?.close()
    eventSource = null
  }

  // 重置状态
  const reset = () => {
    isLoading.value = false
    showProgress.value = false
    progressItems.value = []
    progressText.value = ''
    statusBadge.value = ''
    currentTaskId.value = ''
    previewContent.value = ''
    savedOutputPath.value = ''
    outlineData.value = null
    waitingForOutline.value = false
    approvalRound.value = 0
    citations.value = []
    completedBlogId.value = ''
    tokenUsage.value = null
    restored.value = false
    wsError.value = ''
    lastEventId = ''
    streamTaskId = ''
    reconnectAttempts = 0
    seenEventIds.clear()
    sectionContentMap.clear()
    sectionOrder = []
    activeSectionIndex.value = -1
    sectionCount = 0
  }

  onUnmounted(() => {
    eventSource?.close()
    eventSource = null
    if (previewTimer) {
      clearTimeout(previewTimer)
      previewTimer = null
    }
  })

  return {
    // 状态
    isLoading,
    showProgress,
    progressItems,
    progressText,
    statusBadge,
    currentTaskId,
    previewContent,
    savedOutputPath,
    outlineData,
    waitingForOutline,
    approvalRound,
    citations,
    completedBlogId,
    tokenUsage,
    activeSectionIndex,
    restored,
    wsError,
    // 方法
    connectSSE,
    restoreFromTimeline,
    confirmOutline,
    stopGeneration,
    closeProgress,
    addProgressItem,
    reset,
  }
}
