import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import * as api from '@/services/api'

/**
 * 工作空间 store（阶段 3，方案 §9.1/§9.2）：
 * - 当前空间（localStorage 持久化，应用左上角切换器使用）；
 * - 当前用户可访问空间列表与权限；
 * - 切换空间时递增 `switchEpoch` 并广播 `workspace-changed` 事件，供任务列表、审批待办与活跃 SSE 订阅同步刷新/重连。
 */
export const useWorkspaceStore = defineStore('workspace', () => {
  const workspaces = ref<api.Workspace[]>([])
  const currentId = ref<string>(api.getCurrentWorkspaceId())
  const loading = ref(false)
  const error = ref('')
  const switchEpoch = ref(0)
  const user = ref<api.CurrentUser | null>(null)
  const loaded = ref(false)

  const current = computed(() => workspaces.value.find((w) => w.id === currentId.value) || null)
  const currentPermissions = computed(() => current.value?.permissions || [])
  const canApprove = computed(() => currentPermissions.value.includes('task:approve'))
  const canCreate = computed(() => currentPermissions.value.includes('task:create'))
  const isAdmin = computed(() => Boolean(user.value?.is_admin))

  function persistCurrent(workspaceId: string) {
    currentId.value = workspaceId || ''
    api.setCurrentWorkspaceId(workspaceId || '')
  }

  function setCurrent(workspaceId: string) {
    persistCurrent(workspaceId)
    switchEpoch.value += 1
    try {
      window.dispatchEvent(new CustomEvent('workspace-changed', { detail: { workspaceId: workspaceId || '' } }))
    } catch {
      // SSR/测试环境无 window 事件派发能力时忽略
    }
  }

  async function load(force = false) {
    if (loading.value && !force) return
    loading.value = true
    error.value = ''
    try {
      const [me, list] = await Promise.all([api.getAuthMe(), api.listWorkspaces()])
      if (me.success && me.user) user.value = me.user
      if (list.success) {
        workspaces.value = list.workspaces || []
        loaded.value = true
        // 当前空间不在可访问列表（被移出/未同步）→ 回落到服务端令牌当前空间或首个可用空间
        const ids = new Set(workspaces.value.map((w) => w.id))
        if (currentId.value && !ids.has(currentId.value)) {
          const fallback = (list.current && ids.has(list.current) ? list.current : workspaces.value[0]?.id) || ''
          persistCurrent(fallback)
        } else if (!currentId.value && list.current && ids.has(list.current)) {
          persistCurrent(list.current)
        }
      } else {
        error.value = list.error || '加载工作空间失败'
      }
    } catch (e: any) {
      error.value = e?.message || '加载工作空间失败'
    } finally {
      loading.value = false
    }
  }

  async function create(name: string, description = '') {
    const resp = await api.createWorkspace({ name, description })
    if (resp.success && resp.workspace) {
      workspaces.value = [...workspaces.value, { ...resp.workspace, member_role: 'admin', permissions: ['workspace:admin', 'task:create', 'task:read', 'task:approve', 'task:cancel', 'kb:read', 'kb:write', 'generate:write'] }]
      setCurrent(resp.workspace.id)
    }
    return resp
  }

  async function ensurePersonal() {
    const resp = await api.ensurePersonalWorkspace()
    if (resp.success && resp.workspace) await load(true)
    return resp
  }

  return {
    workspaces,
    currentId,
    loading,
    error,
    loaded,
    switchEpoch,
    user,
    current,
    currentPermissions,
    canApprove,
    canCreate,
    isAdmin,
    load,
    setCurrent,
    create,
    ensurePersonal,
  }
})
