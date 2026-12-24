<template>
  <div v-if="coverVideo" class="sidebar-card video-card">
    <div class="sidebar-card-header">
      <span class="card-title">封面视频</span>
      <span class="video-badge">
        <Play :size="11" />
        VIDEO
      </span>
    </div>
    <div class="sidebar-card-body video-body">
      <div class="video-container">
        <video
          :src="coverVideo"
          controls
          loop
          muted
          autoplay
          playsinline
          class="cover-video"
        >
          您的浏览器不支持视频播放
        </video>
      </div>
      <div class="video-actions">
        <a :href="coverVideo" download class="video-download-btn">
          <Download :size="14" />
          下载视频
        </a>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { Download, Play } from 'lucide-vue-next'

interface Props {
  coverVideo?: string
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

.video-badge {
  display: flex;
  align-items: center;
  gap: 4px;
  font-size: 11px;
  color: #b45309;
  background: var(--color-warning-light, rgba(245, 158, 11, 0.15));
  padding: 2px 8px;
  border-radius: var(--radius-sm, 4px);
  font-weight: 600;
}

.video-body { padding: 0 !important; }

.video-container {
  position: relative;
  width: 100%;
  overflow: hidden;
  background: #151517;
}

.cover-video {
  width: 100%;
  display: block;
  max-height: 200px;
  object-fit: contain;
  transition: opacity 0.2s ease;
}

.cover-video:hover { opacity: 0.95; }

.video-actions {
  padding: 12px;
  display: flex;
  justify-content: center;
  border-top: 1px solid var(--color-border-light, var(--border));
}

.video-download-btn {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 7px 14px;
  background: var(--color-bg-card, var(--surface));
  border: 1px solid var(--color-border, var(--border));
  border-radius: var(--radius-md, 6px);
  color: var(--color-text-primary, var(--text));
  font-size: 13px;
  font-weight: 500;
  text-decoration: none;
  transition: background-color 0.15s ease, border-color 0.15s ease;
  cursor: pointer;
}

.video-download-btn:hover {
  background: var(--color-bg-hover, var(--surface-hover));
  border-color: var(--color-border-hover, var(--number));
}
</style>
