<template>
  <div class="sidebar-card stats-card">
    <div class="sidebar-card-header">
      <span class="card-title">文章数据</span>
    </div>
    <div class="sidebar-card-body">
      <div class="stat-tags-row">
        <span class="stat-tag type">
          <span class="stat-tag-key">类型</span>
          <span class="stat-tag-value">{{ articleType }}</span>
        </span>
        <span class="stat-tag sections">
          <span class="stat-tag-key">章节</span>
          <span class="stat-tag-value">{{ sectionsCount }}</span>
        </span>
        <span class="stat-tag images">
          <span class="stat-tag-key">图片</span>
          <span class="stat-tag-value">{{ imagesCount }}</span>
        </span>
        <span class="stat-tag code">
          <span class="stat-tag-key">代码块</span>
          <span class="stat-tag-value">{{ codeBlocksCount }}</span>
        </span>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
interface Props {
  articleType?: string
  sectionsCount?: number
  imagesCount?: number
  codeBlocksCount?: number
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

.stat-tags-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.stat-tag {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 10px;
  background: var(--color-muted, var(--surface));
  border-radius: var(--radius-md, 6px);
  font-size: 12px;
  cursor: default;
}

.stat-tag-key { color: var(--color-text-tertiary, var(--function)); }
.stat-tag-value { color: var(--color-text-primary, var(--text)); font-weight: 600; font-variant-numeric: tabular-nums; }
</style>
