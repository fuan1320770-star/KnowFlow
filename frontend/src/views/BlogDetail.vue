<template>
  <div class="blog-detail-container" :class="{ 'dark-mode': isDark }">
    <AppNavbar :app-config="{ title: '文章详情' }" />
    <!-- 顶部工具栏 -->
    <BlogDetailNav :category="blog?.category" />

    <!-- 主内容区 -->
    <div class="main-content">
      <!-- 左侧：博客内容 -->
      <div class="content-area">
        <BlogDetailBreadcrumb :title="blog?.title" />
        <BlogDetailTitle :title="blog?.title" :description="blog?.description" />
        <BlogDetailStats
          :stars="blog?.stars"
          :forks="blog?.forks"
          :updated-at="blog?.updatedAt"
          :format-date="formatDate"
        />
        <BlogDetailContent :content="renderedContent" :is-loading="isLoading" />
      </div>

      <!-- 右侧：侧边栏 -->
      <aside class="sidebar">
        <div class="sidebar-sticky">
          <AuthorCard
            :author="blog?.author"
            :author-avatar="blog?.authorAvatar"
            :category="blog?.category"
            :source-url="blog?.sourceUrl"
            :is-favorite="isFavorite"
            @toggle-favorite="toggleFavorite"
          />
          <TagsCard :tags="blog?.tags" />
          <StatsCard
            :article-type="blog?.articleType"
            :sections-count="blog?.sectionsCount"
            :images-count="blog?.imagesCount"
            :code-blocks-count="blog?.codeBlocksCount"
          />
          <DownloadCard
            :is-downloading="isDownloading"
            @download="handleDownload"
            @open-publish="handleOpenPublish"
          />
          <VideoCard :cover-video="blog?.coverVideo" />
        </div>
      </aside>
    </div>

    <!-- Toast 通知 -->
    <div v-if="toast.show" class="toast" :class="toast.type">
      <svg v-if="toast.type === 'success'" class="toast-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="16" height="16">
        <polyline points="20 6 9 17 4 12"></polyline>
      </svg>
      <svg v-else-if="toast.type === 'error'" class="toast-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="16" height="16">
        <line x1="18" x2="6" y1="6" y2="18"></line>
        <line x1="6" x2="18" y1="6" y2="18"></line>
      </svg>
      <svg v-else class="toast-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="16" height="16">
        <circle cx="12" cy="12" r="10"></circle>
        <path d="M12 16v-4"></path>
        <path d="M12 8h.01"></path>
      </svg>
      {{ toast.message }}
    </div>

    <!-- 引用悬浮卡片 -->
    <CitationTooltip
      :visible="tooltipVisible"
      :citation="tooltipCitation"
      :index="tooltipIndex"
      :position="tooltipPosition"
      @keep-visible="keepTooltipVisible"
      @request-hide="requestHideTooltip"
    />

    <!-- 发布弹窗 -->
    <PublishModal
      :show="showPublishModal"
      :platform="publishPlatform"
      :cookie="publishCookie"
      :is-publishing="isPublishing"
      :is-binding-account="isBindingAccount"
      :account-status="publishAccountStatus"
      :status="publishStatus"
      :show-help="showCookieHelp"
      :pending-job="pendingPublishJob"
      :is-confirming="isConfirmingPublish"
      @close="closePublishModal"
      @update:platform="handlePublishPlatformChange"
      @update:cookie="publishCookie = $event"
      @toggle-help="showCookieHelp = !showCookieHelp"
      @bind-account="handleBindPublishAccount"
      @publish="handlePublish"
      @confirm-publish="handleConfirmPublish"
    />

    <!-- 底部备案信息 -->
    <Footer />
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted, watch, computed, nextTick } from 'vue'
import { useRoute } from 'vue-router'
import { useThemeStore } from '../stores/theme'
import { useBlogDetail } from '../composables/useBlogDetail'
import { useMermaidRenderer } from '../composables/useMermaidRenderer'
import { useMarkdownRenderer } from '../composables/useMarkdownRenderer'
import { useDownload } from '../composables/useDownload'
import { usePublish } from '../composables/usePublish'
import { scanCitationLinks } from '@/utils/citationMatcher'
import type { Citation } from '@/utils/citationMatcher'

// 导入组件
import AppNavbar from '../components/home/AppNavbar.vue'
import BlogDetailNav from '../components/blog-detail/BlogDetailNav.vue'
import BlogDetailBreadcrumb from '../components/blog-detail/BlogDetailBreadcrumb.vue'
import BlogDetailTitle from '../components/blog-detail/BlogDetailTitle.vue'
import BlogDetailStats from '../components/blog-detail/BlogDetailStats.vue'
import BlogDetailContent from '../components/blog-detail/BlogDetailContent.vue'
import AuthorCard from '../components/blog-detail/sidebar/AuthorCard.vue'
import TagsCard from '../components/blog-detail/sidebar/TagsCard.vue'
import StatsCard from '../components/blog-detail/sidebar/StatsCard.vue'
import DownloadCard from '../components/blog-detail/sidebar/DownloadCard.vue'
import VideoCard from '../components/blog-detail/sidebar/VideoCard.vue'
import PublishModal from '../components/blog-detail/PublishModal.vue'
import CitationTooltip from '../components/generate/CitationTooltip.vue'
import Footer from '../components/Footer.vue'

const route = useRoute()
const themeStore = useThemeStore()
const isDark = computed(() => themeStore.isDark)

// 使用 composables
const {
  blog,
  isLoading,
  isFavorite,
  toast,
  loadBlog,
  showToast,
  formatDate,
  toggleFavorite
} = useBlogDetail()

const { renderMermaid } = useMermaidRenderer()

const renderedContent = computed(() => {
  if (!blog.value?.content) return ''
  const { renderedContent } = useMarkdownRenderer(blog.value.content)
  return renderedContent.value
})

const { isDownloading, downloadMarkdown } = useDownload()

const {
  showPublishModal,
  publishPlatform,
  publishCookie,
  isPublishing,
  isBindingAccount,
  publishAccountStatus,
  publishStatus,
  showCookieHelp,
  openPublishModal,
  closePublishModal,
  refreshPublishAccountStatus,
  bindPublishAccount,
  doPublish,
  pendingPublishJob,
  isConfirmingPublish,
  confirmPublishJob
} = usePublish()

// 下载处理
const handleDownload = () => {
  if (!blog.value) return
  downloadMarkdown(
    blog.value.content,
    blog.value.title,
    (message) => showToast(message, 'success'),
    (message) => showToast(message, 'error')
  )
}

// 打开发布弹窗
const handleOpenPublish = () => {
  if (!blog.value) return
  openPublishModal(blog.value.content, (message) => showToast(message, 'error'))
}

// 切换发布平台
const handlePublishPlatformChange = (platform: string) => {
  publishPlatform.value = platform
  refreshPublishAccountStatus()
}

// 扫码绑定发布账号
const handleBindPublishAccount = () => {
  bindPublishAccount((message) => showToast(message, 'error'))
}

// 发布处理
const handlePublish = () => {
  if (!blog.value) return
  doPublish(
    blog.value.title,
    blog.value.content,
    (message) => showToast(message, 'error'),
    route.params.id as string
  )
}

// 阶段 4：显式确认发布（approve 才执行；reject 取消）
const handleConfirmPublish = (action: 'approve' | 'reject') => {
  confirmPublishJob(action, (message) => showToast(message, 'error'))
}

// 生命周期
onMounted(() => {
  const id = route.params.id as string
  if (id) {
    loadBlog(id)
  }
})

// 监听内容变化，渲染 Mermaid
watch(() => blog.value?.content, () => {
  setTimeout(renderMermaid, 100)
})

// --- 引用悬浮卡片 ---
const tooltipVisible = ref(false)
const tooltipCitation = ref<Citation | null>(null)
const tooltipIndex = ref(0)
const tooltipPosition = ref({ top: 0, left: 0 })

let hoverShowTimer: ReturnType<typeof setTimeout> | null = null
let hoverHideTimer: ReturnType<typeof setTimeout> | null = null

const showCitationTooltip = (citation: Citation, index: number, rect: DOMRect) => {
  if (hoverHideTimer) { clearTimeout(hoverHideTimer); hoverHideTimer = null }
  hoverShowTimer = setTimeout(() => {
    tooltipVisible.value = true
    tooltipCitation.value = citation
    tooltipIndex.value = index
    tooltipPosition.value = { top: rect.bottom + 8, left: rect.left }
  }, 200)
}

const hideCitationTooltip = () => {
  if (hoverShowTimer) { clearTimeout(hoverShowTimer); hoverShowTimer = null }
  hoverHideTimer = setTimeout(() => {
    tooltipVisible.value = false
  }, 100)
}

const keepTooltipVisible = () => {
  if (hoverHideTimer) { clearTimeout(hoverHideTimer); hoverHideTimer = null }
}

const requestHideTooltip = () => {
  hideCitationTooltip()
}

const setupCitationHover = () => {
  const contentEl = document.querySelector('.blog-content')
  const citations = blog.value?.citations
  if (!contentEl || !citations?.length) return

  const matches = scanCitationLinks(contentEl as HTMLElement, citations)
  matches.forEach(({ element, citation, index }) => {
    element.addEventListener('mouseenter', () => {
      const rect = element.getBoundingClientRect()
      showCitationTooltip(citation, index, rect)
    })
    element.addEventListener('mouseleave', () => {
      hideCitationTooltip()
    })
    element.addEventListener('click', (e) => {
      const targetId = `ref-${index}`
      const refEl = document.getElementById(targetId)
      if (refEl) {
        e.preventDefault()
        refEl.scrollIntoView({ behavior: 'smooth', block: 'start' })
      }
    })
  })
}

watch(renderedContent, () => {
  nextTick(() => setupCitationHover())
})
</script>

<style scoped>
.blog-detail-container {
  /* 本地变量映射到 DSH token（向后兼容子组件的 var 用法） */
  --bg: var(--color-bg-card);
  --surface: var(--color-muted);
  --surface-hover: var(--color-bg-hover);
  --border: var(--color-border);
  --text: var(--color-text-primary);
  --text-secondary: var(--color-text-secondary);
  --text-muted: var(--color-text-tertiary);
  --primary: var(--color-primary);
  --primary-light: var(--color-primary-light);
  --keyword: var(--color-syntax-keyword);
  --string: var(--color-syntax-string);
  --number: var(--color-syntax-number);
  --comment: var(--color-syntax-comment);
  --function: var(--color-syntax-function);
  --variable: var(--color-text-primary);
  --star: #f59e0b;
  --fork: var(--color-primary);
  --calendar: #16a34a;
  --heading: var(--color-text-primary);
  --shadow-sm: var(--shadow-sm);
  --shadow-md: var(--shadow-md);
  --shadow-lg: var(--shadow-lg);
  --glass-bg: var(--color-bg-card);
  --transition: 150ms ease;

  min-height: 100vh;
  font-family: var(--font-sans);
  background: var(--color-bg-base);
  color: var(--text);
}

.blog-detail-container.dark-mode {
  --bg: var(--color-bg-card);
  --surface: var(--color-muted);
  --surface-hover: var(--color-bg-hover);
  --border: var(--color-border);
  --text: var(--color-text-primary);
  --text-secondary: var(--color-text-secondary);
  --text-muted: var(--color-text-tertiary);
  --glass-bg: var(--color-bg-card);
  background: var(--color-bg-base);
}

/* 主内容区 */
.main-content {
  display: flex;
  gap: 28px;
  max-width: 1360px;
  margin: 0 auto;
  padding: 20px 32px 32px;
}

.content-area {
  flex: 1;
  min-width: 0;
}

/* 侧边栏 */
.sidebar {
  width: 320px;
  flex-shrink: 0;
}

.sidebar-sticky {
  position: sticky;
  top: 76px;
  display: flex;
  flex-direction: column;
  gap: 12px;
  max-height: calc(100vh - 96px);
  overflow-y: auto;
}

/* Toast */
.toast {
  position: fixed;
  bottom: 24px;
  right: 24px;
  padding: 12px 18px;
  background: var(--color-bg-card);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  font-size: 13px;
  font-weight: 500;
  color: var(--text);
  z-index: 1001;
  box-shadow: var(--shadow-lg);
  animation: toastIn 0.3s cubic-bezier(0.4, 0, 0.2, 1);
  display: flex;
  align-items: center;
  gap: 10px;
}

@keyframes toastIn {
  from { opacity: 0; transform: translateY(16px); }
  to { opacity: 1; transform: translateY(0); }
}

.toast.success {
  background: var(--color-success-light);
  border-color: rgba(34, 197, 94, 0.3);
  color: #15803d;
}

.toast.error {
  background: var(--color-error-light);
  border-color: rgba(236, 19, 19, 0.3);
  color: #b91c1c;
}

.toast-icon {
  flex-shrink: 0;
}

/* 响应式 */
@media (max-width: 1024px) {
  .main-content {
    flex-direction: column;
  }

  .sidebar {
    width: 100%;
  }

  .sidebar-sticky {
    position: static;
    max-height: none;
  }
}

@media (max-width: 768px) {
  .main-content {
    padding: 12px 16px 24px;
  }
}
</style>
