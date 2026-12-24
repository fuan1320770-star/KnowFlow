<template>
  <nav class="detail-nav">
    <div class="detail-nav-left">
      <router-link to="/blog" class="back-link" aria-label="返回文章库">
        <ArrowLeft :size="16" />
      </router-link>
      <span class="nav-path">{{ category || '文章' }}</span>
    </div>
    <div class="detail-nav-right">
      <router-link to="/blog" class="nav-cmd">文章库</router-link>
      <router-link to="/" class="nav-cmd">开始写作</router-link>
      <FontSizeControl />
      <button class="theme-toggle" :title="isDark ? '切换到浅色' : '切换到深色'" @click="themeStore.toggleTheme()">
        <Sun v-if="isDark" :size="16" />
        <Moon v-else :size="16" />
      </button>
    </div>
  </nav>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { ArrowLeft, Moon, Sun } from 'lucide-vue-next'
import { useThemeStore } from '../../stores/theme'
import FontSizeControl from '@/components/ui/FontSizeControl.vue'

interface Props {
  category?: string
}

defineProps<Props>()

const themeStore = useThemeStore()
const isDark = computed(() => themeStore.isDark)
</script>

<style scoped>
.detail-nav {
  display: flex;
  justify-content: space-between;
  align-items: center;
  height: 56px;
  padding: 0 24px;
  background: var(--color-bg-card);
  border-bottom: 1px solid var(--color-border);
  position: sticky;
  top: 0;
  z-index: 100;
  font-family: var(--font-sans);
}

.detail-nav-left, .detail-nav-right {
  display: flex;
  align-items: center;
  gap: 8px;
}

.back-link {
  display: grid;
  place-items: center;
  width: 32px;
  height: 32px;
  border-radius: var(--radius-md);
  color: var(--color-text-secondary);
  transition: background-color 0.15s ease, color 0.15s ease;
}

.back-link:hover {
  background: var(--color-bg-hover);
  color: var(--color-text-primary);
}

.nav-path {
  font-size: 14px;
  font-weight: 500;
  color: var(--color-text-primary);
}

.nav-cmd {
  font-size: 13px;
  color: var(--color-text-secondary);
  text-decoration: none;
  padding: 6px 12px;
  border-radius: var(--radius-md);
  transition: background-color 0.15s ease, color 0.15s ease;
}

.nav-cmd:hover {
  background: var(--color-bg-hover);
  color: var(--color-text-primary);
}

.theme-toggle {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  background: transparent;
  border: 1px solid var(--color-border);
  cursor: pointer;
  border-radius: var(--radius-md);
  transition: background-color 0.15s ease, color 0.15s ease, border-color 0.15s ease;
  color: var(--color-text-secondary);
}

.theme-toggle:hover {
  background: var(--color-bg-hover);
  color: var(--color-text-primary);
  border-color: var(--color-border-hover);
}

@media (max-width: 768px) {
  .detail-nav {
    padding: 0 12px;
  }
  .nav-cmd { display: none; }
}
</style>
