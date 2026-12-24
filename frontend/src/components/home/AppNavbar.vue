<template>
  <aside class="dsh-sidebar" :aria-label="appConfig?.title || '导航'">
    <div class="sidebar-brand">
      <router-link to="/" class="brand-link" aria-label="Vibe Blog">
        <span class="brand-mark" aria-hidden="true">
          <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M12 3c2.5 3 4 6 4 9a4 4 0 0 1-8 0c0-3 1.5-6 4-9Z" />
            <path d="M12 14v7" />
          </svg>
        </span>
        <span class="brand-name">vibe-blog</span>
        <span class="brand-badge">HARNESS</span>
      </router-link>
      <button class="sidebar-toggle" title="折叠侧栏" aria-label="折叠侧栏">
        <PanelLeft :size="16" />
      </button>
    </div>

    <router-link to="/" class="new-task-btn">
      <CirclePlus :size="16" />
      <span>开始写作</span>
    </router-link>

    <nav class="sidebar-nav" aria-label="主导航">
      <router-link to="/" class="nav-item" exact-active-class="active">
        <PenLine :size="16" /><span>写作工作台</span>
      </router-link>
      <router-link to="/blog" class="nav-item">
        <FileText :size="16" /><span>文章库</span>
      </router-link>
      <router-link to="/books" class="nav-item">
        <Library :size="16" /><span>书架</span>
      </router-link>
      <router-link to="/xhs" class="nav-item">
        <NotebookPen :size="16" /><span>小红书</span>
      </router-link>
      <router-link to="/reviewer" class="nav-item">
        <ClipboardCheck :size="16" /><span>审稿</span>
      </router-link>
      <router-link to="/workflows" class="nav-item">
        <Workflow :size="16" /><span>工作流编排</span>
      </router-link>
      <router-link to="/dashboard" class="nav-item">
        <LayoutGrid :size="16" /><span>任务中心</span>
      </router-link>
      <router-link to="/cron" class="nav-item">
        <Clock :size="16" /><span>定时任务</span>
      </router-link>
      <router-link to="/workspace" class="nav-item">
        <Users :size="16" /><span>团队空间</span>
      </router-link>
    </nav>

    <div class="sidebar-section-label">知识库</div>
    <nav class="sidebar-nav" aria-label="知识库导航">
      <router-link to="/knowledge-base" class="nav-item">
        <Database :size="16" /><span>知识库</span>
      </router-link>
      <router-link to="/connectors" class="nav-item">
        <Cable :size="16" /><span>数据源</span>
      </router-link>
      <router-link to="/knowledge-base/debug" class="nav-item">
        <Search :size="16" /><span>检索调试</span>
      </router-link>
      <router-link to="/knowledge-base/evaluations" class="nav-item">
        <BookOpen :size="16" /><span>检索评测</span>
      </router-link>
    </nav>

    <div class="sidebar-spacer" />

    <div class="workspace-row">
      <WorkspaceSwitcher />
    </div>

    <div class="sidebar-footer">
      <button class="nav-item as-button" :title="isDarkMode ? '切换到浅色' : '切换到深色'" @click="toggleTheme">
        <Sun v-if="isDarkMode" :size="16" /><Moon v-else :size="16" />
        <span>{{ isDarkMode ? '浅色模式' : '深色模式' }}</span>
      </button>
      <a class="nav-item" href="http://localhost:8233" target="_blank" rel="noopener noreferrer" title="Temporal Web UI">
        <Activity :size="16" /><span>Temporal 控制台</span>
      </a>
    </div>
  </aside>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted } from 'vue'
import {
  Activity, BookOpen, Cable, CirclePlus, Clock, ClipboardCheck, Database, FileText, LayoutGrid,
  Library, Moon, NotebookPen, PanelLeft, PenLine, Search, Sun, Users, Workflow,
} from 'lucide-vue-next'
import { useThemeStore } from '../../stores/theme'
import WorkspaceSwitcher from '../workspace/WorkspaceSwitcher.vue'

defineProps<{ appConfig?: { title?: string; features?: Record<string, boolean> } }>()
const themeStore = useThemeStore()
const isDarkMode = computed(() => themeStore.isDark)
const toggleTheme = () => themeStore.toggleTheme()

// 侧栏为 fixed 定位：给 body 打标记，让各视图根容器通过全局规则让出左侧宽度
onMounted(() => document.body.classList.add('has-dsh-sidebar'))
onBeforeUnmount(() => document.body.classList.remove('has-dsh-sidebar'))
</script>

<style scoped>
.dsh-sidebar {
  position: fixed;
  top: 0;
  left: 0;
  bottom: 0;
  width: var(--dsh-sidebar-width, 280px);
  background: var(--dsh-sidebar-bg, #f9fafb);
  border-right: 1px solid var(--dsh-sidebar-border, #e9ecf2);
  display: flex;
  flex-direction: column;
  padding: 16px 12px 12px;
  gap: 4px;
  z-index: var(--z-fixed, 1200);
  overflow-y: auto;
  font-family: var(--font-sans);
}

.sidebar-brand {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 4px 8px 14px;
}

.brand-link {
  display: flex;
  align-items: center;
  gap: 8px;
  text-decoration: none;
  color: var(--color-text-primary);
}

.brand-mark {
  display: grid;
  place-items: center;
  width: 28px;
  height: 28px;
  border-radius: 8px;
  background: var(--color-text-primary);
  color: var(--color-background);
}

.brand-name {
  font-size: 17px;
  font-weight: 600;
  letter-spacing: -0.01em;
}

.brand-badge {
  font-size: 10px;
  font-weight: 700;
  letter-spacing: 0.06em;
  padding: 2px 5px;
  border-radius: 4px;
  background: var(--color-text-primary);
  color: var(--color-background);
  transform: translateY(1px);
}

.sidebar-toggle {
  display: grid;
  place-items: center;
  width: 28px;
  height: 28px;
  border: none;
  border-radius: 6px;
  background: transparent;
  color: var(--color-text-tertiary);
  cursor: pointer;
}

.sidebar-toggle:hover {
  background: var(--dsh-sidebar-hover);
  color: var(--color-text-primary);
}

.new-task-btn {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  height: 38px;
  margin: 0 2px 12px;
  border: 1px solid var(--color-border);
  border-radius: 10px;
  background: var(--color-background);
  color: var(--color-text-primary);
  font-size: 14px;
  font-weight: 500;
  text-decoration: none;
  box-shadow: var(--shadow-xs);
  transition: background-color 0.15s ease, border-color 0.15s ease;
}

.new-task-btn:hover {
  background: var(--dsh-sidebar-hover);
  border-color: var(--color-border-hover);
}

.sidebar-nav {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.nav-item {
  display: flex;
  align-items: center;
  gap: 10px;
  height: 36px;
  padding: 0 10px;
  border-radius: 8px;
  border: none;
  background: transparent;
  color: var(--color-text-secondary);
  font-size: 14px;
  font-family: inherit;
  text-decoration: none;
  cursor: pointer;
  transition: background-color 0.15s ease, color 0.15s ease;
}

.nav-item:hover {
  background: var(--dsh-sidebar-hover);
  color: var(--color-text-primary);
}

.nav-item.router-link-active,
.nav-item.router-link-exact-active,
.nav-item.active {
  background: var(--dsh-sidebar-active, #eceef0);
  color: var(--color-text-primary);
  font-weight: 500;
}

.nav-item.as-button {
  width: 100%;
  text-align: left;
}

.sidebar-section-label {
  padding: 14px 10px 6px;
  font-size: 12px;
  color: var(--color-text-muted);
}

.sidebar-spacer {
  flex: 1 1 auto;
  min-height: 16px;
}

.workspace-row {
  padding: 8px 4px;
  border-top: 1px solid var(--dsh-sidebar-border);
}

.workspace-row :deep(.workspace-switcher) {
  width: 100%;
  background: transparent;
  border-color: var(--color-border);
  padding: 4px 8px;
  border-radius: 8px;
}

.sidebar-footer {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding-top: 6px;
  border-top: 1px solid var(--dsh-sidebar-border);
}

@media (max-width: 960px) {
  .dsh-sidebar {
    width: 64px;
    padding: 12px 8px;
    align-items: center;
  }
  .brand-name, .brand-badge, .new-task-btn span, .nav-item span, .sidebar-section-label, .sidebar-toggle, .workspace-row {
    display: none;
  }
  .new-task-btn { width: 40px; padding: 0; }
  .nav-item { justify-content: center; padding: 0; width: 44px; }
  .sidebar-brand { padding: 4px 0 10px; }
}
</style>
