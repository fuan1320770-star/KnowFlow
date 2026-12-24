<template>
  <div class="code-input-card" v-bind="dragHandlers" @paste="onPaste">
    <!-- 上下文行：保留终端圆点/标题类名（单测依赖），视觉上弱化为小型工作区标识 -->
    <div class="code-input-header">
      <div class="terminal-dots">
        <span class="terminal-dot red"></span>
        <span class="terminal-dot yellow"></span>
        <span class="terminal-dot green"></span>
      </div>
      <span class="terminal-title">vibe-blog ~ generate</span>
    </div>

    <!-- 输入区域 -->
    <div class="code-input-body">
      <TipTapEditor
        v-model="localTopic"
        class="code-input-textarea"
        placeholder="描述你想写的主题，如：LangGraph 入门教程、Redis 性能优化、Vue3 最佳实践..."
        :disabled="isLoading"
        @submit="handleGenerate"
      />

      <!-- 已上传文档列表 -->
      <div v-if="uploadedDocuments.length > 0" class="code-input-docs">
        <div
          v-for="doc in uploadedDocuments"
          :key="doc.id"
          class="code-doc-tag"
          :class="{
            'doc-error': doc.status === 'error',
            'doc-ready': doc.status === 'ready'
          }"
        >
          <FileText :size="14" class="doc-icon" />
          <span class="doc-name">{{ truncateFilename(doc.filename) }}</span>
          <FileCheck v-if="doc.status === 'ready'" :size="14" class="doc-status" />
          <Loader v-else-if="isSpinningStatus(doc.status)" :size="14" class="doc-status loading" />
          <button class="doc-remove" @click="$emit('removeDocument', doc.id)" aria-label="移除文档">
            <X :size="12" />
          </button>
        </div>
      </div>

      <!-- 底部工具栏 -->
      <div class="code-input-footer">
        <div class="code-input-actions-left">
          <label
            class="code-action-btn"
            title="添加附件（PDF / Markdown / TXT）"
            @mouseenter="showUploadTooltip = true"
            @mouseleave="showUploadTooltip = false"
          >
            <Plus :size="16" />
            <span>附件</span>
            <input
              type="file"
              accept=".pdf,.md,.txt,.markdown"
              multiple
              @change="handleFileUpload"
            >
          </label>
          <div v-if="showUploadTooltip" class="upload-tooltip">
            PDF 文件不超过 15 页<br>
            支持 PDF、Markdown、TXT 格式
          </div>
          <button
            class="code-action-btn"
            :class="{ active: showAdvancedOptions }"
            @click="$emit('update:showAdvancedOptions', !showAdvancedOptions)"
          >
            <SlidersHorizontal :size="15" />
            <span>高级选项</span>
          </button>
        </div>
        <div class="code-input-actions-right">
          <button
            class="enhance-btn"
            :class="{ enhancing: isEnhancing }"
            :disabled="isEnhancing || !localTopic.trim() || isLoading"
            @click="$emit('enhanceTopic')"
            title="优化主题描述"
            aria-label="优化主题"
          >
            <Wand2 v-if="!isEnhancing" :size="16" />
            <Loader v-else :size="16" class="enhance-spinner" />
          </button>
          <button
            class="code-generate-btn"
            :disabled="isLoading || !localTopic.trim()"
            @click="handleGenerate"
            :title="isLoading ? '生成中...' : '生成博客'"
          >
            <span v-if="isLoading" class="loading-spinner"></span>
            <ArrowUp v-else :size="16" />
            <span class="btn-text">{{ isLoading ? '生成中' : '生成' }}</span>
          </button>
        </div>
      </div>
    </div>

    <!-- 拖拽上传 overlay -->
    <Transition name="drag-fade">
      <div v-if="isDragging" class="drag-overlay">
        <div class="drag-overlay-content">
          <Upload :size="28" class="drag-icon" />
          <span class="drag-text">释放文件以上传</span>
          <span class="drag-hint">支持 PDF、Markdown、TXT 格式</span>
        </div>
      </div>
    </Transition>

    <!-- Prompt 增强动画 -->
    <Transition name="enhance-fade">
      <div v-if="isEnhancing" class="enhance-overlay">
        <div class="enhance-glow"></div>
        <span v-for="i in 6" :key="i" class="enhance-particle" :style="`--delay: ${i * 0.2}s; --left: ${20 + i * 12}%`"></span>
      </div>
    </Transition>
  </div>
</template>

<script setup lang="ts">
import { ref, computed } from 'vue'
import { ArrowUp, FileText, FileCheck, Loader, X, Wand2, Upload, Plus, SlidersHorizontal } from 'lucide-vue-next'
import TipTapEditor from './TipTapEditor.vue'
import { useDragUpload } from '@/composables/useDragUpload'
import { usePasteService } from '@/composables/usePasteService'

interface UploadedDocument {
  id: string
  filename: string
  status: string
  fileSize?: number
  wordCount?: number
  errorMessage?: string
}

interface Props {
  topic: string
  uploadedDocuments: UploadedDocument[]
  isLoading: boolean
  isEnhancing: boolean
  showAdvancedOptions: boolean
}

interface Emits {
  (e: 'update:topic', value: string): void
  (e: 'update:showAdvancedOptions', value: boolean): void
  (e: 'generate'): void
  (e: 'enhanceTopic'): void
  (e: 'fileUpload', files: FileList): void
  (e: 'removeDocument', docId: string): void
}

const props = defineProps<Props>()
const emit = defineEmits<Emits>()

const ALLOWED_EXTS = ['pdf', 'md', 'txt', 'markdown']

const { isDragging, dragHandlers } = useDragUpload({
  allowedExts: ALLOWED_EXTS,
  onFilesDropped: (files) => emit('fileUpload', files as unknown as FileList),
  enabled: computed(() => !props.isLoading),
})

const { onPaste } = usePasteService({
  allowedExts: ALLOWED_EXTS,
  onFilesPasted: (files) => emit('fileUpload', files as unknown as FileList),
  enabled: computed(() => !props.isLoading),
})

const showUploadTooltip = ref(false)

const localTopic = computed({
  get: () => props.topic,
  set: (value) => emit('update:topic', value)
})

const handleGenerate = () => {
  if (!props.topic.trim() || props.isLoading) return
  emit('generate')
}

const handleFileUpload = (e: Event) => {
  const input = e.target as HTMLInputElement
  const files = input.files
  if (!files?.length) return
  emit('fileUpload', files)
  input.value = ''
}

const truncateFilename = (name: string) => {
  return name.length > 20 ? name.substring(0, 18) + '...' : name
}

const isSpinningStatus = (status: string) => {
  return ['uploading', 'pending', 'processing'].includes(status)
}
</script>

<style scoped>
.code-input-card {
  position: relative;
  width: 100%;
  max-width: 760px;
  margin: 0 auto var(--space-lg);
  background: var(--color-card);
  border: 1px solid var(--color-border);
  border-radius: 20px;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.04), 0 8px 24px rgba(0, 0, 0, 0.05);
  box-sizing: border-box;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}

.code-input-card:focus-within {
  border-color: rgba(0, 0, 0, 0.2);
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.04), 0 10px 28px rgba(0, 0, 0, 0.07);
}

.dark-mode .code-input-card {
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.3), 0 8px 24px rgba(0, 0, 0, 0.35);
}

/* 上下文行：弱化为小型工作区标识 */
.code-input-header {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 12px 18px 0;
}

.terminal-dots {
  display: flex;
  gap: 5px;
}

.terminal-dot {
  width: 7px;
  height: 7px;
  border-radius: 9999px;
  opacity: 0.75;
}

.terminal-dot.red { background: var(--color-dot-red); }
.terminal-dot.yellow { background: var(--color-dot-yellow); }
.terminal-dot.green { background: var(--color-dot-green); }

.terminal-title {
  font-size: 12px;
  color: var(--color-text-muted);
  font-family: var(--font-sans);
  letter-spacing: 0.01em;
}

/* 输入区域 */
.code-input-body {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 8px 14px 12px;
}

.code-input-textarea {
  width: 100%;
}

/* 已上传文档列表 */
.code-input-docs {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  padding: 0 4px;
}

.code-doc-tag {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 4px 8px;
  background: var(--color-bg-input);
  border: 1px solid var(--color-border);
  border-radius: 8px;
  font-size: 12px;
  color: var(--color-text-secondary);
}

.code-doc-tag.doc-ready {
  background: var(--color-success-light);
  border-color: rgba(34, 197, 94, 0.35);
  color: var(--color-text-primary);
}

.code-doc-tag.doc-error {
  background: var(--color-error-light);
  border-color: rgba(236, 19, 19, 0.3);
}

.doc-icon { flex-shrink: 0; }

.doc-name {
  font-size: 12px;
}

.doc-status.loading {
  animation: spin 1s linear infinite;
}

@keyframes spin {
  from { transform: rotate(0deg); }
  to { transform: rotate(360deg); }
}

.doc-remove {
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 2px;
  background: transparent;
  border: none;
  color: var(--color-text-muted);
  cursor: pointer;
}

.doc-remove:hover {
  color: var(--color-error);
}

/* 底部工具栏 */
.code-input-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding-top: 4px;
}

.code-input-actions-left,
.code-input-actions-right {
  position: relative;
  display: flex;
  align-items: center;
  gap: 6px;
}

.code-action-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 32px;
  padding: 0 10px;
  background: transparent;
  border: 1px solid var(--color-border);
  border-radius: 9999px;
  color: var(--color-text-secondary);
  font-size: 13px;
  font-family: var(--font-sans);
  cursor: pointer;
  transition: background-color 0.15s ease, color 0.15s ease, border-color 0.15s ease;
}

.code-action-btn:hover {
  background: var(--color-bg-hover);
  color: var(--color-text-primary);
  border-color: var(--color-border-hover);
}

.code-action-btn.active {
  background: var(--color-primary-light);
  border-color: rgba(65, 118, 230, 0.35);
  color: var(--color-primary);
}

.code-action-btn input[type="file"] {
  display: none;
}

.upload-tooltip {
  position: absolute;
  bottom: 100%;
  left: 0;
  margin-bottom: 8px;
  padding: 6px 10px;
  background: var(--color-foreground);
  border-radius: 8px;
  color: var(--color-background);
  font-size: 12px;
  white-space: nowrap;
  z-index: 10;
}

/* Prompt 增强动画 */
.enhance-overlay {
  position: absolute;
  inset: 0;
  z-index: 2;
  pointer-events: none;
  border-radius: inherit;
  overflow: hidden;
}

.enhance-glow {
  position: absolute;
  inset: 0;
  background: linear-gradient(45deg, rgba(65, 118, 230, 0.08), rgba(103, 158, 254, 0.12), rgba(65, 118, 230, 0.08));
  background-size: 200% 200%;
  animation: glow-shift 2s linear infinite;
  border-radius: inherit;
}

@keyframes glow-shift {
  0% { background-position: 0% 50%; }
  100% { background-position: 200% 50%; }
}

.enhance-particle {
  position: absolute;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--color-primary);
  left: var(--left);
  top: 40%;
  animation: particle-float 1.5s ease-in-out infinite;
  animation-delay: var(--delay);
}

@keyframes particle-float {
  0%, 100% { transform: translateY(0); opacity: 0; scale: 0.5; }
  50% { transform: translateY(-20px); opacity: 1; scale: 1; }
}

.enhance-fade-enter-active,
.enhance-fade-leave-active {
  transition: opacity 0.3s ease;
}
.enhance-fade-enter-from,
.enhance-fade-leave-to {
  opacity: 0;
}

/* 魔法棒按钮 */
.enhance-btn {
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  width: 34px;
  height: 34px;
  padding: 0;
  background: transparent;
  border: 1px solid var(--color-border);
  border-radius: 9999px;
  color: var(--color-text-secondary);
  cursor: pointer;
  transition: background-color 0.15s ease, color 0.15s ease, border-color 0.15s ease;
}

.enhance-btn:hover:not(:disabled) {
  background: var(--color-primary-light);
  border-color: rgba(65, 118, 230, 0.35);
  color: var(--color-primary);
}

.enhance-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.enhance-btn.enhancing {
  border-color: rgba(65, 118, 230, 0.5);
  color: var(--color-primary);
}

.enhance-spinner {
  animation: spin 1s linear infinite;
}

.code-generate-btn {
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  white-space: nowrap;
  gap: 6px;
  height: 34px;
  padding: 0 14px;
  background: var(--color-primary);
  border: none;
  border-radius: 9999px;
  color: #ffffff;
  font-size: 13px;
  font-family: var(--font-sans);
  font-weight: 500;
  cursor: pointer;
  transition: background-color 0.15s ease, opacity 0.15s ease;
}

.code-generate-btn:hover:not(:disabled) {
  background: var(--color-primary-hover);
}

.code-generate-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}

.loading-spinner {
  width: 14px;
  height: 14px;
  border: 2px solid rgba(255, 255, 255, 0.35);
  border-top-color: #ffffff;
  border-radius: 9999px;
  animation: spin 0.8s linear infinite;
}

.btn-text {
  font-family: var(--font-sans);
}

/* Mobile Responsive */
@media (max-width: 767px) {
  .code-input-card {
    border-radius: 16px;
    margin-bottom: var(--space-md);
  }

  .code-input-body {
    padding: 8px 10px 10px;
  }

  .code-input-footer {
    flex-wrap: wrap;
  }

  .hide-mobile {
    display: none !important;
  }
}

@media (prefers-reduced-motion: reduce) {
  .enhance-particle,
  .loading-spinner,
  .doc-status.loading {
    animation: none;
  }
}

/* 拖拽上传 overlay */
.drag-overlay {
  position: absolute;
  inset: 0;
  z-index: 10;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--glass-bg, rgba(255, 255, 255, 0.9));
  backdrop-filter: blur(6px);
  border: 1.5px dashed var(--color-primary);
  border-radius: inherit;
}

.drag-overlay-content {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
}

.drag-icon {
  color: var(--color-primary);
}

.drag-text {
  font-size: 15px;
  color: var(--color-text-primary);
  font-weight: 500;
}

.drag-hint {
  font-size: 12px;
  color: var(--color-text-tertiary);
}

.drag-fade-enter-active,
.drag-fade-leave-active {
  transition: opacity 0.2s ease;
}
.drag-fade-enter-from,
.drag-fade-leave-to {
  opacity: 0;
}
</style>
