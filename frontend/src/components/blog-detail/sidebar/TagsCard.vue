<template>
  <div class="sidebar-card">
    <div class="sidebar-card-header">
      <span class="card-title">标签</span>
    </div>
    <div class="sidebar-card-body">
      <div class="tags-list">
        <span v-for="tag in tags" :key="tag" class="tag-item">
          {{ tag }}
        </span>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
interface Props {
  tags?: string[]
}

defineProps<Props>()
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

.sidebar-card-body { padding: 16px; }

.tags-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.tag-item {
  padding: 3px 10px;
  background: var(--color-secondary, var(--primary-light));
  border-radius: var(--radius-sm, 6px);
  font-size: 12px;
  color: var(--color-text-secondary, var(--primary));
  font-weight: 500;
}
</style>
