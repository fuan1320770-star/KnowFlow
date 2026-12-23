<template>
  <nav class="navbar">
    <div class="nav-left">
      <router-link to="/knowledge-base" class="logo" aria-label="Enterprise Knowledge Base">&lt;knowledge-base /&gt;</router-link>
      <WorkspaceSwitcher />
    </div>
    <div class="nav-actions">
      <router-link to="/knowledge-base" class="nav-link" title="Knowledge base console"><Database :size="14" /><span>Knowledge Base</span></router-link>
      <router-link to="/connectors" class="nav-link" title="Data source connectors"><Cable :size="14" /><span>Connectors</span></router-link>
      <router-link to="/knowledge-base/debug" class="nav-link" title="RAG retrieval debug"><Search :size="14" /><span>RAG Debug</span></router-link>
      <router-link to="/knowledge-base/evaluations" class="nav-link" title="RAG evaluation report"><BookOpen :size="14" /><span>RAG Eval</span></router-link>
      <router-link to="/blog" class="nav-link" title="Generate content from knowledge"><PenLine :size="14" /><span>Knowledge Writing</span></router-link>
      <router-link to="/workspace" class="nav-link" title="Workspace tasks, approvals and members"><LayoutGrid :size="14" /><span>Workspace</span></router-link>
      <button class="theme-toggle" :title="isDarkMode ? 'Use light theme' : 'Use dark theme'" @click="toggleTheme"><Sun v-if="isDarkMode" :size="18" /><Moon v-else :size="18" /></button>
    </div>
  </nav>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { BookOpen, Cable, Database, LayoutGrid, Moon, PenLine, Search, Sun } from 'lucide-vue-next'
import { useThemeStore } from '../../stores/theme'
import WorkspaceSwitcher from '../workspace/WorkspaceSwitcher.vue'

defineProps<{ appConfig?: { title?: string; features?: Record<string, boolean> } }>()
const themeStore = useThemeStore()
const isDarkMode = computed(() => themeStore.isDark)
const toggleTheme = () => themeStore.toggleTheme()
</script>

<style scoped>
.navbar{position:fixed;top:0;left:0;right:0;height:60px;background:var(--glass-bg);backdrop-filter:blur(12px) saturate(180%);border-bottom:1px solid var(--color-border);display:flex;align-items:center;justify-content:space-between;padding:0 var(--space-xl);z-index:var(--z-fixed);box-shadow:var(--shadow-sm)}.nav-left{display:flex;align-items:center;gap:var(--space-md);min-width:0}.logo{font-family:var(--font-mono);font-size:var(--font-size-xl);font-weight:var(--font-weight-bold);background:var(--color-primary-gradient);-webkit-background-clip:text;-webkit-text-fill-color:transparent;background-clip:text;letter-spacing:0;text-decoration:none;white-space:nowrap}.nav-actions{display:flex;align-items:center;gap:var(--space-md)}.nav-link{display:flex;align-items:center;gap:var(--space-xs);padding:var(--space-sm) var(--space-md);border-radius:var(--radius-md);color:var(--color-text-secondary);text-decoration:none;font-size:var(--font-size-sm);font-weight:var(--font-weight-medium)}.nav-link:hover{color:var(--color-text-primary);background:var(--color-bg-input)}.nav-link.router-link-active{color:var(--color-primary);background:var(--color-primary-light)}.theme-toggle{display:flex;align-items:center;justify-content:center;width:36px;height:36px;border:none;border-radius:var(--radius-md);background:transparent;color:var(--color-text-secondary);cursor:pointer}@media(max-width:767px){.navbar{padding:0 var(--space-md);height:56px}.logo{font-size:var(--font-size-lg)}.nav-left{gap:var(--space-sm)}.nav-actions{gap:var(--space-sm)}.nav-link span{display:none}.nav-link{padding:var(--space-sm)}.theme-toggle{width:32px;height:32px}}
</style>
