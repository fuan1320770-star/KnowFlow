<template>
  <div v-if="visible" class="account-modal" @click.self="$emit('close')">
    <div class="account-modal-content">
      <div class="account-modal-header">
        <h2>
          <UserRound :size="18" />
          发布账号绑定
        </h2>
        <button class="icon-btn" @click="$emit('close')">
          <X :size="16" />
        </button>
      </div>

      <div class="account-modal-body">
        <p class="account-desc">
          选择平台后点击“扫码绑定”，后端会打开浏览器窗口。登录成功后会保存本地登录态，后续发布不需要每次粘贴 Cookie。
          解除绑定只会删除 Vibe-Blog 保存的登录态，不会退出平台网站本身的账号。
        </p>

        <div class="form-item">
          <label>发布平台</label>
          <select v-model="platform" @change="loadStatus">
            <option value="csdn">CSDN</option>
            <option value="zhihu">知乎</option>
            <option value="juejin">掘金</option>
            <option value="xiaohongshu">小红书</option>
          </select>
        </div>

        <div class="status-card" :class="{ bound: currentStatus?.bound }">
          <div class="status-main">
            <span class="status-dot"></span>
            <div>
              <div class="status-title">
                {{ currentStatus?.platform_name || platformName }}：
                {{ currentStatus?.bound ? '已绑定' : '未绑定' }}
              </div>
              <div class="status-subtitle">
                <template v-if="currentStatus?.bound">
                  更新时间：{{ currentStatus.updated_at || '未知' }}
                </template>
                <template v-else>
                  绑定后，前端和飞书发布都会复用这个账号。
                </template>
              </div>
            </div>
          </div>
        </div>

        <div class="account-actions">
          <button class="bind-btn" :disabled="isBinding" @click="bindAccount">
            <Loader v-if="isBinding" :size="14" class="spin" />
            <QrCode v-else :size="14" />
            {{ isBinding ? '等待登录...' : (currentStatus?.bound ? '重新绑定' : '扫码绑定') }}
          </button>
          <button
            class="unbind-btn"
            :disabled="isBinding || !currentStatus?.bound"
            @click="unbindAccount"
          >
            解除绑定
          </button>
        </div>

        <div v-if="message" class="account-message" :class="{ success: messageType === 'success' }">
          {{ message }}
        </div>

        <div class="article-section">
          <div class="article-section-header">
            <div>
              <h3>已发布文章</h3>
              <p>展示通过 Vibe-Blog 发布到当前平台的文章记录。</p>
            </div>
            <button class="small-btn" @click="loadArticles">
              <RefreshCw :size="13" />
              刷新列表
            </button>
          </div>

          <div v-if="articlesLoading" class="empty-articles">正在读取文章列表...</div>
          <div v-else-if="articles.length === 0" class="empty-articles">
            当前平台还没有通过 Vibe-Blog 记录的发布文章。
          </div>
          <div v-else class="article-list">
            <div v-for="article in articles" :key="article.id" class="article-card">
              <div class="article-main">
                <div class="article-title">{{ article.title || '未命名文章' }}</div>
                <div class="article-meta">
                  {{ formatTime(article.published_at) }}
                  <span v-if="article.url"> · 已获取链接</span>
                </div>
              </div>
              <div class="metric-row">
                <span><Eye :size="12" /> {{ formatMetric(article.metrics?.views) }}</span>
                <span><Heart :size="12" /> {{ formatMetric(article.metrics?.likes) }}</span>
                <span><MessageCircle :size="12" /> {{ formatMetric(article.metrics?.comments) }}</span>
                <span><Bookmark :size="12" /> {{ formatMetric(article.metrics?.favorites) }}</span>
              </div>
              <div class="article-actions">
                <a
                  v-if="article.url"
                  class="small-btn link-btn"
                  :href="article.url"
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  <ExternalLink :size="13" />
                  查看原文
                </a>
                <button
                  class="small-btn"
                  :disabled="refreshingArticleId === article.id || !article.url"
                  @click="refreshMetrics(article.id)"
                >
                  <Loader v-if="refreshingArticleId === article.id" :size="13" class="spin" />
                  <RefreshCw v-else :size="13" />
                  刷新指标
                </button>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  Bookmark,
  ExternalLink,
  Eye,
  Heart,
  Loader,
  MessageCircle,
  QrCode,
  RefreshCw,
  UserRound,
  X
} from 'lucide-vue-next'

interface PublishAccountStatus {
  platform: string
  platform_name: string
  bound: boolean
  account_id: string
  updated_at: string
}

interface PublishedArticle {
  id: string
  platform: string
  platform_name: string
  title: string
  url: string
  metrics?: Record<string, any>
  published_at: string
  updated_at: string
}

const props = defineProps<{
  visible: boolean
}>()

defineEmits<{
  close: []
}>()

const platform = ref('csdn')
const statuses = ref<PublishAccountStatus[]>([])
const articles = ref<PublishedArticle[]>([])
const articlesLoading = ref(false)
const isBinding = ref(false)
const refreshingArticleId = ref('')
const message = ref('')
const messageType = ref<'success' | 'error' | 'info'>('info')

const platformNames: Record<string, string> = {
  csdn: 'CSDN',
  zhihu: '知乎',
  juejin: '掘金',
  xiaohongshu: '小红书'
}

const platformName = computed(() => platformNames[platform.value] || platform.value)
const currentStatus = computed(() => statuses.value.find(item => item.platform === platform.value) || null)

const setMessage = (text: string, type: 'success' | 'error' | 'info' = 'info') => {
  message.value = text
  messageType.value = type
}

const loadStatus = async () => {
  try {
    const response = await fetch('/api/publish/accounts')
    const data = await response.json()
    statuses.value = data.success ? (data.accounts || []) : []
  } catch (error: any) {
    setMessage('读取绑定状态失败：' + error.message, 'error')
  }
}

const loadArticles = async () => {
  articlesLoading.value = true
  try {
    const response = await fetch(`/api/publish/articles?platform=${encodeURIComponent(platform.value)}`)
    const data = await response.json()
    articles.value = data.success ? (data.articles || []) : []
  } catch (error: any) {
    setMessage('读取已发布文章失败：' + error.message, 'error')
  } finally {
    articlesLoading.value = false
  }
}

const bindAccount = async () => {
  if (isBinding.value) return
  isBinding.value = true
  setMessage('请在弹出的浏览器窗口中完成扫码/登录。窗口成功登录后会自动保存绑定状态。', 'info')
  try {
    const response = await fetch('/api/publish/accounts/bind', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        platform: platform.value,
        timeout_seconds: 180
      })
    })
    const data = await response.json()
    if (!data.success) {
      throw new Error(data.error || data.message || '绑定失败')
    }
    setMessage(data.message || `${platformName.value} 绑定成功`, 'success')
    await loadStatus()
    await loadArticles()
  } catch (error: any) {
    setMessage('绑定失败：' + error.message, 'error')
  } finally {
    isBinding.value = false
  }
}

const unbindAccount = async () => {
  try {
    const response = await fetch(`/api/publish/accounts/${encodeURIComponent(platform.value)}`, {
      method: 'DELETE'
    })
    const data = await response.json()
    if (!data.success) {
      throw new Error(data.error || '解除绑定失败')
    }
    setMessage(data.message || '已解除绑定', 'success')
    await loadStatus()
  } catch (error: any) {
    setMessage('解除绑定失败：' + error.message, 'error')
  }
}

const refreshMetrics = async (articleId: string) => {
  refreshingArticleId.value = articleId
  try {
    const response = await fetch(`/api/publish/articles/${encodeURIComponent(articleId)}/refresh-metrics`, {
      method: 'POST'
    })
    const data = await response.json()
    if (!data.success) {
      throw new Error(data.error || '刷新指标失败')
    }
    setMessage('指标刷新完成。如果平台页面未公开指标，部分数据可能为空。', 'success')
    await loadArticles()
  } catch (error: any) {
    setMessage('刷新指标失败：' + error.message, 'error')
  } finally {
    refreshingArticleId.value = ''
  }
}

const formatMetric = (value: any) => {
  if (value === undefined || value === null || value === '') return '—'
  const num = Number(value)
  if (!Number.isFinite(num)) return String(value)
  if (num >= 10000) return `${(num / 10000).toFixed(num >= 100000 ? 0 : 1)}万`
  return String(num)
}

const formatTime = (value: string) => {
  if (!value) return ''
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString('zh-CN', { hour12: false })
}

watch(() => props.visible, (visible) => {
  if (visible) {
    message.value = ''
    loadStatus()
    loadArticles()
  }
})

watch(platform, () => {
  message.value = ''
  loadArticles()
})
</script>

<style scoped>
.account-modal {
  position: fixed;
  inset: 0;
  z-index: var(--z-modal);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--space-lg);
  background: var(--color-bg-overlay);
}

.account-modal-content {
  width: 100%;
  max-width: 520px;
  max-height: min(90vh, 860px);
  overflow: hidden;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-xl);
  background: var(--color-bg-elevated);
  box-shadow: var(--shadow-2xl);
}

.account-modal-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: var(--space-lg);
  border-bottom: 1px solid var(--color-border);
}

.account-modal-header h2 {
  display: flex;
  align-items: center;
  gap: var(--space-sm);
  margin: 0;
  color: var(--color-text-primary);
  font-size: var(--font-size-xl);
}

.icon-btn {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  border: none;
  border-radius: var(--radius-md);
  background: transparent;
  color: var(--color-text-secondary);
  cursor: pointer;
}

.icon-btn:hover {
  background: var(--color-bg-input);
  color: var(--color-text-primary);
}

.account-modal-body {
  padding: var(--space-lg);
  max-height: calc(min(90vh, 860px) - 73px);
  overflow-y: auto;
}

.account-desc {
  margin: 0 0 var(--space-lg);
  color: var(--color-text-secondary);
  font-size: var(--font-size-sm);
  line-height: 1.7;
}

.form-item {
  margin-bottom: var(--space-lg);
}

.form-item label {
  display: block;
  margin-bottom: var(--space-sm);
  color: var(--color-text-secondary);
  font-size: var(--font-size-sm);
  font-weight: var(--font-weight-medium);
}

.form-item select {
  width: 100%;
  padding: var(--space-sm) var(--space-md);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  background: var(--color-bg-input);
  color: var(--color-text-primary);
  font-size: var(--font-size-base);
}

.status-card {
  padding: var(--space-md);
  margin-bottom: var(--space-lg);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  background: var(--color-bg-input);
}

.status-card.bound {
  border-color: rgba(34, 197, 94, 0.35);
  background: rgba(34, 197, 94, 0.08);
}

.status-main {
  display: flex;
  gap: var(--space-md);
  align-items: flex-start;
}

.status-dot {
  width: 10px;
  height: 10px;
  margin-top: 6px;
  border-radius: 50%;
  background: var(--color-text-muted);
}

.status-card.bound .status-dot {
  background: #22c55e;
}

.status-title {
  color: var(--color-text-primary);
  font-weight: var(--font-weight-semibold);
}

.status-subtitle {
  margin-top: 4px;
  color: var(--color-text-secondary);
  font-size: var(--font-size-sm);
}

.account-actions {
  display: flex;
  gap: var(--space-md);
}

.bind-btn,
.unbind-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: var(--space-xs);
  padding: var(--space-sm) var(--space-lg);
  border: none;
  border-radius: var(--radius-md);
  font-size: var(--font-size-sm);
  font-weight: var(--font-weight-semibold);
  cursor: pointer;
}

.bind-btn {
  flex: 1;
  color: #fff;
  background: var(--color-primary-gradient);
}

.unbind-btn {
  color: var(--color-text-secondary);
  background: var(--color-bg-input);
  border: 1px solid var(--color-border);
}

.bind-btn:disabled,
.unbind-btn:disabled {
  cursor: not-allowed;
  opacity: 0.6;
}

.account-message {
  margin-top: var(--space-md);
  padding: var(--space-sm) var(--space-md);
  border: 1px solid rgba(239, 68, 68, 0.25);
  border-radius: var(--radius-md);
  background: rgba(239, 68, 68, 0.08);
  color: var(--color-error);
  font-size: var(--font-size-sm);
}

.account-message.success {
  border-color: rgba(34, 197, 94, 0.25);
  background: rgba(34, 197, 94, 0.08);
  color: #16a34a;
}

.article-section {
  margin-top: var(--space-xl);
  padding-top: var(--space-lg);
  border-top: 1px solid var(--color-border);
}

.article-section-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-md);
  margin-bottom: var(--space-md);
}

.article-section-header h3 {
  margin: 0;
  color: var(--color-text-primary);
  font-size: var(--font-size-base);
}

.article-section-header p {
  margin: 4px 0 0;
  color: var(--color-text-secondary);
  font-size: var(--font-size-xs);
}

.empty-articles {
  padding: var(--space-lg);
  border: 1px dashed var(--color-border);
  border-radius: var(--radius-lg);
  color: var(--color-text-secondary);
  font-size: var(--font-size-sm);
  text-align: center;
}

.article-list {
  display: flex;
  flex-direction: column;
  gap: var(--space-md);
  max-height: 360px;
  overflow-y: auto;
  padding-right: 2px;
}

.article-card {
  padding: var(--space-md);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  background: var(--color-bg-input);
}

.article-main {
  min-width: 0;
}

.article-title {
  color: var(--color-text-primary);
  font-size: var(--font-size-sm);
  font-weight: var(--font-weight-semibold);
  line-height: 1.5;
  word-break: break-word;
}

.article-meta {
  margin-top: 4px;
  color: var(--color-text-muted);
  font-size: var(--font-size-xs);
}

.metric-row {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--space-sm);
  margin-top: var(--space-md);
}

.metric-row span {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  padding: 5px 6px;
  border-radius: var(--radius-sm);
  background: var(--color-bg-elevated);
  color: var(--color-text-secondary);
  font-size: var(--font-size-xs);
}

.article-actions {
  display: flex;
  gap: var(--space-sm);
  margin-top: var(--space-md);
}

.small-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  padding: 6px 10px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  background: var(--color-bg-input);
  color: var(--color-text-secondary);
  font-size: var(--font-size-xs);
  text-decoration: none;
  cursor: pointer;
}

.small-btn:hover:not(:disabled) {
  color: var(--color-text-primary);
  background: var(--color-bg-elevated);
}

.small-btn:disabled {
  cursor: not-allowed;
  opacity: 0.6;
}

.link-btn {
  color: var(--color-primary);
}

.spin {
  animation: spin 1s linear infinite;
}

@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}
</style>
