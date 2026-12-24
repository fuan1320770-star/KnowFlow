<template>
  <section class="stats-section">
    <div class="stat-item">
      <Star :size="15" class="stat-icon star" />
      <span class="stat-value">{{ stars || 0 }}</span>
      <span class="stat-label">收藏</span>
    </div>
    <div class="stat-item">
      <GitFork :size="15" class="stat-icon fork" />
      <span class="stat-value">{{ forks || 0 }}</span>
      <span class="stat-label">引用</span>
    </div>
    <div class="stat-item">
      <Calendar :size="15" class="stat-icon calendar" />
      <span class="stat-value">{{ formattedDate }}</span>
      <span class="stat-label">更新</span>
    </div>
  </section>
</template>

<script setup lang="ts">
import { Calendar, GitFork, Star } from 'lucide-vue-next'

interface Props {
  stars?: number
  forks?: number
  updatedAt?: string
  formatDate?: (date?: string) => string
}

const props = defineProps<Props>()

const formattedDate = props.formatDate ? props.formatDate(props.updatedAt) : props.updatedAt || 'N/A'
</script>

<style scoped>
.stats-section {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 20px;
  padding: 0 0 18px;
  margin-bottom: 20px;
  border-bottom: 1px solid var(--color-border);
}

.stat-item {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
}

.stat-icon { flex-shrink: 0; }
.stat-icon.star { color: #f59e0b; }
.stat-icon.fork { color: var(--color-primary); }
.stat-icon.calendar { color: #16a34a; }

.stat-value { color: var(--color-text-primary); font-weight: 500; font-variant-numeric: tabular-nums; }
.stat-label { color: var(--color-text-tertiary); }
</style>
