<template>
  <div id="app">
    <router-view />
  </div>
</template>

<script setup lang="ts">
import { onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { setAuthToken } from './services/api'

const router = useRouter()

// 阶段 3 企业 SSO 回调：后端 /api/auth/<provider>/callback 以 302 回跳前端并带 ?token=&user_id=
// 这里把令牌落盘（localStorage）并从地址栏移除，避免令牌留在历史记录/日志中。
function consumeSsoRedirect() {
  try {
    const url = new URL(window.location.href)
    const token = url.searchParams.get('token')
    if (!token) return
    setAuthToken(token)
    url.searchParams.delete('token')
    url.searchParams.delete('user_id')
    const clean = `${url.pathname}${url.search ? url.search : ''}${url.hash || ''}`
    window.history.replaceState({}, document.title, clean)
    void router.replace(clean).catch(() => {})
  } catch {
    // 环境不支持 URL/history 时忽略
  }
}

onMounted(consumeSsoRedirect)
</script>

<style>
* {
  margin: 0;
  padding: 0;
  box-sizing: border-box;
}

body {
  font-family: var(--font-sans);
  background: var(--color-bg-base);
  color: var(--color-foreground);
  min-height: 100vh;
  overflow-x: hidden;
}
</style>
