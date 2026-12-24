<template>
  <nav class="breadcrumb-bar" aria-label="面包屑">
    <router-link to="/" class="crumb-link">首页</router-link>
    <ChevronRight :size="14" class="separator" />
    <router-link to="/blog" class="crumb-link">文章库</router-link>
    <ChevronRight :size="14" class="separator" />
    <span class="crumb-current">{{ title || '加载中...' }}</span>
  </nav>
</template>

<script setup lang="ts">
import { ChevronRight } from 'lucide-vue-next'

interface Props {
  title?: string
}

defineProps<Props>()
</script>

<style scoped>
.breadcrumb-bar {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 18px;
  font-size: 13px;
  color: var(--color-text-tertiary);
  min-width: 0;
}

.crumb-link {
  color: var(--color-text-secondary);
  text-decoration: none;
  transition: color 0.15s ease;
  white-space: nowrap;
}

.crumb-link:hover { color: var(--color-text-primary); }
.separator { color: var(--color-text-muted); flex-shrink: 0; }
.crumb-current {
  color: var(--color-text-primary);
  font-weight: 500;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
