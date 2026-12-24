<template>
  <div class="sidebar-card">
    <div class="sidebar-card-header">
      <span class="card-title">作者</span>
      <div class="header-actions">
        <button class="action-btn" title="分享">
          <Share2 :size="14" />
        </button>
        <button
          class="action-btn favorite"
          :class="{ active: isFavorite }"
          title="收藏"
          @click="$emit('toggleFavorite')"
        >
          <Heart :size="14" :fill="isFavorite ? 'currentColor' : 'none'" />
        </button>
      </div>
    </div>
    <div class="sidebar-card-body">
      <div class="author-info">
        <img :src="authorAvatar" :alt="author" class="author-avatar">
        <div class="author-details">
          <div class="author-name">{{ author }}</div>
          <div class="author-category">{{ category }}</div>
        </div>
      </div>
      <a v-if="sourceUrl" :href="sourceUrl" target="_blank" class="source-link">
        <Github :size="15" />
        <span>查看原文</span>
      </a>
    </div>
  </div>
</template>

<script setup lang="ts">
import { Github, Heart, Share2 } from 'lucide-vue-next'

interface Props {
  author?: string
  authorAvatar?: string
  category?: string
  sourceUrl?: string
  isFavorite?: boolean
}

defineProps<Props>()
defineEmits<{ toggleFavorite: [] }>()
</script>

<style scoped>
.sidebar-card {
  border: 1px solid var(--color-border, var(--border));
  border-radius: var(--radius-lg, 12px);
  overflow: hidden;
  background: var(--color-bg-card, var(--glass-bg));
}

.sidebar-card-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 10px 16px;
  border-bottom: 1px solid var(--color-border-light, var(--border));
}

.card-title {
  font-size: 13px;
  font-weight: 500;
  color: var(--color-text-secondary, var(--text-muted));
}

.header-actions { display: flex; gap: 2px; }

.action-btn {
  display: grid;
  place-items: center;
  width: 28px;
  height: 28px;
  background: transparent;
  border: none;
  cursor: pointer;
  border-radius: var(--radius-sm, 6px);
  color: var(--color-text-tertiary, var(--text-muted));
  transition: background-color 0.15s ease, color 0.15s ease;
}

.action-btn:hover {
  background: var(--color-bg-hover, var(--surface-hover));
  color: var(--color-text-primary, var(--text));
}

.action-btn.favorite:hover,
.action-btn.favorite.active {
  color: #ef4444;
}

.sidebar-card-body { padding: 16px; }

.author-info {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 14px;
}

.author-avatar {
  width: 40px;
  height: 40px;
  border-radius: 50%;
  border: 1px solid var(--color-border, var(--border));
  object-fit: cover;
}

.author-details { flex: 1; min-width: 0; }

.author-name {
  font-size: 14px;
  font-weight: 600;
  color: var(--color-text-primary, var(--text));
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.author-category {
  font-size: 12px;
  color: var(--color-text-tertiary, var(--text-muted));
}

.source-link {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  padding: 9px 16px;
  background: var(--color-bg-card, var(--surface));
  border: 1px solid var(--color-border, var(--border));
  border-radius: var(--radius-md, 8px);
  color: var(--color-text-primary, var(--text));
  text-decoration: none;
  font-size: 13px;
  font-weight: 500;
  transition: background-color 0.15s ease, border-color 0.15s ease;
}

.source-link:hover {
  background: var(--color-bg-hover, var(--surface-hover));
  border-color: var(--color-border-hover, var(--primary));
}
</style>
