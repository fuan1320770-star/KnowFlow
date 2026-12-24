<template>
  <div class="sidebar-card download-card">
    <div class="sidebar-card-header">
      <span class="card-title">导出与发布</span>
    </div>
    <div class="sidebar-card-body">
      <button class="download-btn primary" :disabled="isDownloading" @click="$emit('download')">
        <Download v-if="!isDownloading" :size="15" />
        <span v-if="isDownloading" class="download-spinner"></span>
        {{ isDownloading ? '下载中...' : '下载 Markdown 与图片' }}
      </button>
      <button class="download-btn secondary" @click="$emit('openPublish')">
        <Share :size="15" />
        发布到内容平台
      </button>
      <div class="download-hint">
        下载完整的博客 ZIP 包（含 Markdown 与图片），或一键发布到已绑定的平台账号。
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { Download, Share } from 'lucide-vue-next'

defineProps<{ isDownloading?: boolean }>()
defineEmits<{ download: []; openPublish: [] }>()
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

.download-btn {
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  padding: 10px 16px;
  border-radius: var(--radius-md, 8px);
  font-family: inherit;
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  transition: background-color 0.15s ease, border-color 0.15s ease;
  border: 1px solid transparent;
  margin-bottom: 10px;
}

.download-btn.primary {
  background: var(--color-primary, var(--primary));
  color: var(--color-primary-foreground, #fff);
}

.download-btn.primary:hover:not(:disabled) {
  background: var(--color-primary-hover, var(--primary));
}

.download-btn.secondary {
  background: var(--color-bg-card, var(--surface));
  color: var(--color-text-primary, var(--text));
  border-color: var(--color-border, var(--border));
}

.download-btn.secondary:hover {
  background: var(--color-bg-hover, var(--surface-hover));
  border-color: var(--color-border-hover, var(--primary));
}

.download-btn:disabled {
  opacity: 0.7;
  cursor: not-allowed;
}

.download-spinner {
  width: 14px;
  height: 14px;
  border: 2px solid rgba(255, 255, 255, 0.35);
  border-top-color: #fff;
  border-radius: 50%;
  animation: spin 0.8s linear infinite;
}

@keyframes spin {
  to { transform: rotate(360deg); }
}

.download-hint {
  font-size: 12px;
  color: var(--color-text-tertiary, var(--text-muted));
  line-height: 1.55;
  margin-top: 4px;
}
</style>
