<template>
  <div class="content-card">
    <div class="content-card-header">
      <span class="file-name">正文</span>
      <span class="readonly-badge">只读预览</span>
    </div>
    <div class="content-card-body">
      <!-- 加载状态 -->
      <div v-if="isLoading" class="loading-state">
        <div class="spinner"></div>
        <div class="code-line">正在加载文章…</div>
      </div>
      <!-- 博客内容 -->
      <div v-else class="blog-content prose" v-html="content"></div>
    </div>
  </div>
</template>

<script setup lang="ts">
interface Props {
  content?: string
  isLoading?: boolean
}

defineProps<Props>()
</script>

<style scoped>
.content-card {
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  overflow: hidden;
  background: var(--color-bg-card);
}

.content-card-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 10px 24px;
  background: transparent;
  border-bottom: 1px solid var(--color-border-light);
}

.file-name {
  font-size: 13px;
  font-weight: 500;
  color: var(--color-text-secondary);
}

.readonly-badge {
  font-size: 12px;
  color: var(--color-text-tertiary);
}

.content-card-body {
  padding: 28px 36px 36px;
}

/* 加载状态 */
.loading-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 14px;
  text-align: center;
  padding: 48px;
  color: var(--color-text-tertiary);
}

.code-line {
  font-size: 13px;
}

.spinner {
  width: 28px;
  height: 28px;
  border: 3px solid var(--color-secondary);
  border-top-color: var(--color-primary);
  border-radius: 50%;
  animation: spin 1s linear infinite;
}

@keyframes spin {
  to { transform: rotate(360deg); }
}

/* 博客内容样式 */
.blog-content {
  font-size: calc(16px * var(--font-scale, 1));
  line-height: 1.8;
  color: var(--color-text-primary);
}

.blog-content :deep(h1),
.blog-content :deep(h2),
.blog-content :deep(h3) {
  margin-top: 28px;
  margin-bottom: 14px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--color-text-primary);
}

.blog-content :deep(h1) { font-size: 1.75rem; }
.blog-content :deep(h2) { font-size: 1.5rem; }
.blog-content :deep(h3) { font-size: 1.25rem; }

.blog-content :deep(p) {
  margin-bottom: 16px;
}

.blog-content :deep(code) {
  font-family: var(--font-mono);
  background: var(--color-secondary);
  padding: 2px 6px;
  border-radius: 5px;
  font-size: 0.88em;
  color: var(--color-text-primary);
}

.blog-content :deep(pre) {
  font-family: var(--font-mono);
  background: var(--color-muted);
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-lg);
  padding: 16px;
  overflow-x: auto;
  margin-bottom: 16px;
  font-size: 13px;
  line-height: 1.6;
}

.blog-content :deep(pre code) {
  background: transparent;
  padding: 0;
}

.blog-content :deep(ul),
.blog-content :deep(ol) {
  margin-bottom: 16px;
  padding-left: 24px;
}

.blog-content :deep(li) {
  margin-bottom: 8px;
}

.blog-content :deep(img) {
  max-width: 100%;
  height: auto;
  border-radius: 8px;
  margin: 16px 0;
  display: block;
  object-fit: contain;
}

.blog-content :deep(a) {
  color: var(--color-primary);
  text-decoration: none;
}

.blog-content :deep(a:hover) {
  text-decoration: underline;
}

/* 表格样式 */
.blog-content :deep(table) {
  width: 100%;
  border-collapse: collapse;
  margin: 20px 0;
  font-size: 0.92rem;
  background: var(--color-bg-card);
  border-radius: var(--radius-lg);
  overflow: hidden;
  border: 1px solid var(--color-border);
}

.blog-content :deep(th),
.blog-content :deep(td) {
  padding: 10px 14px;
  text-align: left;
  border-bottom: 1px solid var(--border);
}

.blog-content :deep(th) {
  background: var(--color-muted);
  font-weight: 500;
  font-size: 0.85rem;
  color: var(--color-text-secondary);
}

.blog-content :deep(tr:last-child td) {
  border-bottom: none;
}

.blog-content :deep(tr:hover td) {
  background: var(--color-muted);
}

/* Mermaid 图表样式 */
.blog-content :deep(.mermaid-container) {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 32px 24px;
  margin: 24px 0;
  text-align: center;
  overflow: visible;
  box-shadow: var(--shadow-sm);
  transition: all var(--transition);
}

.blog-content :deep(.mermaid-container:hover) {
  box-shadow: var(--shadow-md);
  border-color: var(--primary);
}

.blog-content :deep(.mermaid-container svg) {
  max-width: 100%;
  height: auto;
  overflow: visible;
  filter: drop-shadow(0 2px 4px rgba(0, 0, 0, 0.05));
}

/* Mermaid 图表内部元素优化 */
.blog-content :deep(.mermaid-container .node rect),
.blog-content :deep(.mermaid-container .node circle),
.blog-content :deep(.mermaid-container .node ellipse),
.blog-content :deep(.mermaid-container .node polygon) {
  transition: all 0.2s ease;
}

.blog-content :deep(.mermaid-container .node:hover rect),
.blog-content :deep(.mermaid-container .node:hover circle),
.blog-content :deep(.mermaid-container .node:hover ellipse),
.blog-content :deep(.mermaid-container .node:hover polygon) {
  filter: brightness(1.1);
  stroke-width: 2.5px;
}

.blog-content :deep(.mermaid-container .edgePath path) {
  transition: stroke-width 0.2s ease;
}

.blog-content :deep(.mermaid-container .edgePath:hover path) {
  stroke-width: 2.5px;
}

/* Mermaid 错误提示样式 */
.blog-content :deep(.mermaid-error-container) {
  background: var(--color-error-light);
  border: 1px solid var(--color-error);
  border-radius: var(--radius-lg);
  padding: var(--space-lg);
  margin: var(--space-lg) 0;
  font-family: var(--font-sans);
}

.blog-content :deep(.mermaid-error-header) {
  display: flex;
  align-items: center;
  gap: var(--space-sm);
  color: var(--color-error);
  font-weight: var(--font-weight-semibold);
  font-size: var(--font-size-base);
  margin-bottom: var(--space-md);
}

.blog-content :deep(.mermaid-error-header svg) {
  flex-shrink: 0;
}

.blog-content :deep(.mermaid-error-message) {
  background: var(--color-bg-elevated);
  padding: var(--space-sm) var(--space-md);
  border-radius: var(--radius-md);
  margin-bottom: var(--space-md);
  font-size: var(--font-size-sm);
  color: var(--color-text-primary);
  border-left: 3px solid var(--color-error);
}

.blog-content :deep(.mermaid-error-message strong) {
  color: var(--color-error);
}

.blog-content :deep(.mermaid-error-details) {
  margin: var(--space-md) 0;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  overflow: hidden;
}

.blog-content :deep(.mermaid-error-details summary) {
  background: var(--color-bg-input);
  padding: var(--space-sm) var(--space-md);
  cursor: pointer;
  font-size: var(--font-size-sm);
  font-weight: var(--font-weight-medium);
  color: var(--color-text-secondary);
  user-select: none;
  transition: var(--transition-colors);
}

.blog-content :deep(.mermaid-error-details summary:hover) {
  background: var(--color-bg-hover);
  color: var(--color-text-primary);
}

.blog-content :deep(.mermaid-error-details pre) {
  margin: 0;
  padding: var(--space-md);
  background: var(--color-bg-base);
  overflow-x: auto;
}

.blog-content :deep(.mermaid-error-details code) {
  font-family: var(--font-mono);
  font-size: var(--font-size-sm);
  color: var(--color-text-primary);
  line-height: var(--line-height-relaxed);
}

.blog-content :deep(.mermaid-error-tips) {
  background: var(--color-info-light);
  border: 1px solid var(--color-info);
  border-radius: var(--radius-md);
  padding: var(--space-md);
  font-size: var(--font-size-sm);
}

.blog-content :deep(.mermaid-error-tips strong) {
  color: var(--color-info);
  display: block;
  margin-bottom: var(--space-sm);
}

.blog-content :deep(.mermaid-error-tips ul) {
  margin: 0;
  padding-left: var(--space-lg);
  color: var(--color-text-secondary);
}

.blog-content :deep(.mermaid-error-tips li) {
  margin: var(--space-xs) 0;
  line-height: var(--line-height-relaxed);
}

@media (max-width: 768px) {
  .content-card-body {
    padding: 18px 16px 24px;
  }
  .content-card-header {
    padding: 10px 16px;
  }
}
</style>
