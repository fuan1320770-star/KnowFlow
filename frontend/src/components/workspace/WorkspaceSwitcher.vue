<template>
  <div class="workspace-switcher">
    <template v-if="store.workspaces.length">
      <label class="ws-label" for="workspace-select">空间</label>
      <select
        id="workspace-select"
        class="ws-select"
        :value="store.currentId"
        :disabled="store.loading"
        aria-label="切换当前工作空间"
        @change="onChange"
      >
        <option v-for="ws in store.workspaces" :key="ws.id" :value="ws.id">
          {{ ws.name }}{{ ws.member_role ? ` · ${roleLabel(ws.member_role)}` : '' }}
        </option>
      </select>
      <button
        type="button"
        class="ws-refresh"
        title="刷新工作空间"
        :disabled="store.loading"
        @click="store.load(true)"
      >↻</button>
    </template>
    <template v-else>
      <!-- SSO 登录入口：仅在已配置飞书/OIDC 且当前无有效登录态时显示 -->
      <button v-if="sso.feishu" type="button" class="sso-btn" @click="login('feishu')">飞书登录</button>
      <button v-if="sso.oidc" type="button" class="sso-btn" @click="login('oidc')">企业登录</button>
      <span v-if="!sso.feishu && !sso.oidc && !store.loading" class="ws-hint">本地模式</span>
    </template>
  </div>
</template>

<script setup lang="ts">
import { onMounted, reactive } from 'vue'
import { useWorkspaceStore } from '../../stores/workspace'
import { getFrontendConfig, ssoAuthorizeUrl } from '../../services/api'

const store = useWorkspaceStore()
const sso = reactive({ feishu: false, oidc: false })

const ROLE_LABELS: Record<string, string> = {
  admin: '管理员',
  creator: '创作者',
  approver: '审批者',
  member: '成员',
}
function roleLabel(role: string) {
  return ROLE_LABELS[role] || role
}

function onChange(event: Event) {
  const value = (event.target as HTMLSelectElement).value
  store.setCurrent(value)
}

function login(provider: 'feishu' | 'oidc') {
  const redirect = `${window.location.origin}${window.location.pathname}`
  window.location.href = ssoAuthorizeUrl(provider, redirect)
}

onMounted(async () => {
  try {
    const cfg = await getFrontendConfig()
    const anyCfg = cfg as any
    const flags = anyCfg?.config?.sso || anyCfg?.config?.features || {}
    sso.feishu = Boolean(flags.feishu ?? flags.sso_feishu)
    sso.oidc = Boolean(flags.oidc ?? flags.sso_oidc)
  } catch {
    // 配置读取失败不阻断页面
  }
  if (!store.loaded) store.load().catch(() => {})
})
</script>

<style scoped>
.workspace-switcher{display:flex;align-items:center;gap:6px;padding:2px 6px;border-radius:var(--radius-md);background:var(--color-bg-input);border:1px solid var(--color-border)}
.ws-label{font-size:11px;color:var(--color-text-secondary);letter-spacing:.5px}
.ws-select{border:none;background:transparent;color:var(--color-text-primary);font-size:13px;font-family:inherit;padding:4px 2px;max-width:180px;cursor:pointer;outline:none}
.ws-select:disabled{opacity:.6;cursor:default}
.ws-refresh{border:none;background:transparent;color:var(--color-text-secondary);cursor:pointer;font-size:14px;line-height:1;padding:2px 4px}
.ws-refresh:hover{color:var(--color-primary)}
.sso-btn{border:1px solid var(--color-primary,#0b675e);background:transparent;color:var(--color-primary,#0b675e);border-radius:6px;font-size:12px;padding:4px 10px;cursor:pointer;font-family:inherit}
.sso-btn:hover{background:var(--color-primary,#0b675e);color:#fff}
.ws-hint{font-size:11px;color:var(--color-text-secondary);padding:0 4px}
@media(max-width:767px){.ws-label{display:none}.ws-select{max-width:110px;font-size:12px}}
</style>
