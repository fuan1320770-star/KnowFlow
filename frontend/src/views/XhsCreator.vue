<template>
  <div class="xhs-container">
    <AppNavbar :app-config="{ title: '小红书' }" />

    <!-- 页面标题 -->
    <div class="container">
      <div class="page-title">
        <h1>小红书创作助手</h1>
        <p class="code-comment">输入主题，一键生成小红书风格的信息图系列。</p>
      </div>

      <!-- 输入卡片 -->
      <XhsInputCard
        v-model:topic="topic"
        v-model:page-count="pageCount"
        v-model:visual-style="visualStyle"
        v-model:generate-video="generateVideo"
        :is-loading="generator.isLoading.value"
        :error-msg="generator.errorMsg.value"
        @generate="handleGenerate"
      />

      <!-- 进度面板 -->
      <XhsProgressPanel
        :show="showProgress"
        :progress-percent="progress.progressPercent.value"
        :progress-title="progress.progressTitle.value"
        :current-stage-text="progress.currentStageText.value"
        :time-estimate="progress.timeEstimate.value"
        :image-sub-progress="progress.imageSubProgress.value"
        :stages="progress.stages"
        :stage-statuses="progress.stageStatuses"
        :stage-details="progress.stageDetails"
        :get-stage-class="progress.getStageClass"
        :get-stage-status="progress.getStageStatus"
        @cancel="handleCancel"
      />

      <!-- 结果区域 -->
      <div v-if="showResult" class="result-container">
        <!-- 图片槽位 -->
        <XhsImageSlots
          :show="showResult"
          :image-slots="images.imageSlots.value"
          @copy-prompt="images.copyPrompt"
          @update-tooltip="handleUpdateTooltip"
        />

        <!-- 文案展示 -->
        <XhsResultDisplay
          :show="showResult"
          :result="generator.currentResult.value"
          @copy-copywriting="handleCopyCopywriting"
          @download-images="handleDownloadImages"
          @open-publish="publish.openModal"
        />

        <!-- 视频生成器 -->
        <XhsVideoGenerator
          :show="showResult"
          v-model:video-model="video.videoModel.value"
          v-model:video-style="video.videoStyle.value"
          v-model:video-duration="video.videoDuration.value"
          :is-generating="video.isGenerating.value"
          :show-progress="video.showProgress.value"
          :progress-percent="video.progressPercent.value"
          :progress-text="video.progressText.value"
          :video-url="video.videoUrl.value"
          @generate="handleGenerateVideo"
          @download="video.download"
          @copy-url="video.copyUrl"
        />
      </div>
    </div>

    <!-- 发布弹窗 -->
    <XhsPublishModal
      :show="publish.showModal.value"
      v-model:cookie="publish.cookieInput.value"
      @close="publish.closeModal"
      @publish="handlePublish"
    />

  </div>
</template>

<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { useRoute } from 'vue-router'
import * as api from '../services/api'
import AppNavbar from '../components/home/AppNavbar.vue'

// Composables
import { useXhsGenerator } from '../composables/xhs/useXhsGenerator'
import { useXhsProgress } from '../composables/xhs/useXhsProgress'
import { useXhsImages } from '../composables/xhs/useXhsImages'
import { useXhsVideo } from '../composables/xhs/useXhsVideo'
import { useXhsPublish } from '../composables/xhs/useXhsPublish'

// Components
import XhsInputCard from '../components/xhs-creator/XhsInputCard.vue'
import XhsProgressPanel from '../components/xhs-creator/XhsProgressPanel.vue'
import XhsImageSlots from '../components/xhs-creator/XhsImageSlots.vue'
import XhsResultDisplay from '../components/xhs-creator/XhsResultDisplay.vue'
import XhsVideoGenerator from '../components/xhs-creator/XhsVideoGenerator.vue'
import XhsPublishModal from '../components/xhs-creator/XhsPublishModal.vue'

const route = useRoute()

// 输入状态
const topic = ref('')
const pageCount = ref('4')
const visualStyle = ref('hand_drawn')
const generateVideo = ref('false')

// UI 状态
const showProgress = ref(false)
const showResult = ref(false)

// 使用 composables
const generator = useXhsGenerator()
const progress = useXhsProgress()
const images = useXhsImages()
const video = useXhsVideo()
const publish = useXhsPublish()

// 大纲和分镜数据
const outlineData = ref<any>(null)
const storyboardPrompts = ref<any[]>([])

/**
 * 开始生成
 */
const handleGenerate = async () => {
  if (!topic.value.trim()) return

  showProgress.value = true
  showResult.value = false
  progress.reset()
  images.initPlaceholders(parseInt(pageCount.value))
  showResult.value = true

  const result = await generator.generate(
    {
      topic: topic.value,
      count: parseInt(pageCount.value),
      style: visualStyle.value,
      generate_video: generateVideo.value === 'true'
    },
    {
      onProgress: (data) => {
        progress.updateProgress(data.progress, data.message)
        progress.updateStageIndicators(data.stage, data.sub_progress)
      },
      onSearch: (data) => {
        progress.updateStageDetail(
          'search',
          `${data.results_count} 条结果\n来源: ${data.sources?.join(', ') || '通用'}`
        )
      },
      onOutline: (data) => {
        progress.updateStageDetail('outline', `${data.summary || ''}\n点击查看完整大纲`)
        outlineData.value = data
      },
      onContent: (data) => {
        progress.updateStageDetail(
          'content',
          `标题: ${data.titles?.[0] || ''}\n标签: ${data.tags?.slice(0, 3).join(', ') || ''}`
        )
      },
      onStoryboard: (data) => {
        progress.updateStageDetail('storyboard', `共 ${data.total} 个分镜\n悬浮图片查看视觉指令`)
        storyboardPrompts.value = data.prompts || []
        if (data.prompts) {
          images.setImagePrompts(data.prompts)
        }
      },
      onImageProgress: (data) => {
        if (data.status === 'generating') {
          images.updateImageStatus(data.index, `第 ${data.index + 1} 页 生成中...`)
        } else if (data.status === 'failed') {
          images.updateImageStatus(data.index, `第 ${data.index + 1} 页 失败`)
        }
      },
      onImage: (data) => {
        images.setImageUrl(data.index, data.url)
      },
      onVideo: (data) => {
        progress.updateStageDetail('video', '动画封面已生成')
      },
      onComplete: (data) => {
        progress.markComplete()
        images.ensureAllImagesLoaded(data.image_urls || [])

        setTimeout(() => {
          showProgress.value = false
        }, 3000)
      },
      onError: (message) => {
        progress.markError(message)
        setTimeout(() => {
          showProgress.value = false
        }, 5000)
      },
      onCancelled: () => {
        progress.markCancelled()
        setTimeout(() => {
          showProgress.value = false
        }, 3000)
      }
    }
  )
}

/**
 * 取消生成
 */
const handleCancel = async () => {
  await generator.cancel()
}

/**
 * 复制文案
 */
const handleCopyCopywriting = () => {
  publish.copyCopywriting(generator.currentResult.value)
}

/**
 * 下载图片
 */
const handleDownloadImages = () => {
  const urls = generator.currentResult.value?.image_urls
  if (urls) {
    images.downloadAll(urls)
  }
}

/**
 * 生成讲解视频
 */
const handleGenerateVideo = async () => {
  const urls = generator.currentResult.value?.image_urls
  if (!urls) return

  // 获取每张图片对应的文案
  const scripts: string[] = []
  if (outlineData.value?.pages) {
    outlineData.value.pages.forEach((p: any) => scripts.push(p.content || ''))
  } else if (generator.currentResult.value?.pages) {
    generator.currentResult.value.pages.forEach((p) => scripts.push(p.content || ''))
  }
  while (scripts.length < urls.length) scripts.push('')

  await video.generate(urls, scripts)
}

/**
 * 发布到小红书
 */
const handlePublish = async () => {
  const result = await publish.publish(generator.currentResult.value)

  if (result.success) {
    alert('🎉 发布成功！' + (result.url ? '\n笔记链接: ' + result.url : ''))
    publish.closeModal()
  } else {
    alert('❌ 发布失败: ' + result.error)
  }
}

/**
 * 更新图片 tooltip
 */
const handleUpdateTooltip = (index: number, show: boolean) => {
  if (images.imageSlots.value[index]) {
    images.imageSlots.value[index].showTooltip = show
  }
}

/**
 * 加载历史记录
 */
const loadXhsHistory = async (historyId: string) => {
  try {
    const data = await api.getHistoryRecord(historyId)

    if (data.success && data.record) {
      const record = data.record as any
      topic.value = record.topic || ''

      let imageUrls: string[] = []
      try {
        imageUrls = JSON.parse(record.xhs_image_urls || '[]')
      } catch (e) {}

      let tags: string[] = []
      try {
        tags = JSON.parse(record.xhs_hashtags || '[]')
      } catch (e) {}

      // 更新结果（通过直接修改 ref）
      ;(generator.currentResult as any).value = {
        id: record.id,
        topic: record.topic,
        image_urls: imageUrls,
        video_url: record.cover_video || '',
        titles: [record.topic],
        copywriting: record.xhs_copy_text || '',
        tags
      }

      images.loadFromHistory(imageUrls)
      showResult.value = true
    }
  } catch (error) {
    console.error('加载小红书历史详情失败:', error)
    alert('加载历史记录失败')
  }
}

// 初始化
onMounted(() => {
  const urlTopic = route.query.topic as string
  const sourceId = route.query.source_id as string
  const historyId = route.query.history_id as string

  if (urlTopic) topic.value = urlTopic
  if (sourceId) (window as any).xhsSourceId = sourceId
  if (historyId) loadXhsHistory(historyId)
})
</script>

<style scoped>
.xhs-container {
  --code-bg: var(--color-bg-card);
  --code-surface: var(--color-muted);
  --code-surface-hover: var(--color-bg-hover);
  --code-border: var(--color-border);
  --code-text: var(--color-text-primary);
  --code-text-secondary: var(--color-text-secondary);
  --code-text-muted: var(--color-text-tertiary);
  --code-keyword: var(--color-syntax-keyword);
  --code-string: var(--color-syntax-string);
  --code-number: var(--color-syntax-number);
  --code-comment: var(--color-syntax-comment);
  --code-function: var(--color-syntax-function);
  --code-variable: var(--color-text-primary);
  --code-operator: var(--color-syntax-operator);
  --glass-bg: var(--color-bg-card);
  --transition-fast: 0.15s ease;
  --transition-normal: 0.2s ease;
  min-height: 100vh;
  font-family: var(--font-sans);
  background: var(--color-bg-base);
  color: var(--code-text);
}

/* 容器 */
.container {
  max-width: 920px;
  margin: 0 auto;
  padding: 40px 32px 72px;
}

/* 页面标题 */
.page-title {
  margin-bottom: 24px;
}
.page-title h1 {
  font-size: 28px;
  font-weight: 600;
  letter-spacing: -0.01em;
  color: var(--color-text-primary);
}
.code-comment {
  color: var(--color-text-secondary);
  font-size: 14px;
  margin-top: 6px;
}

/* 结果容器 */
.result-container {
  margin-top: 24px;
}

@media (max-width: 768px) {
  .container { padding: 24px 16px 48px; }
}
</style>
