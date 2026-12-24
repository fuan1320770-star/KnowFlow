<template>
  <div class="books-container">
    <AppNavbar :app-config="{ title: '书架' }" />
    <main class="books-content">
      <header class="page-header">
        <div>
          <h1>我的书架</h1>
          <p class="page-subtitle">把已生成的文章自动整理成书，共 <span class="count-num">{{ books.length }}</span> 本。</p>
        </div>
        <button class="btn primary" :disabled="isScanning" @click="scanBooks">
          <RefreshCw :size="15" :class="{ spin: isScanning }" />
          {{ isScanning ? '扫描中...' : '重新扫描文章' }}
        </button>
      </header>

      <!-- 书籍网格 -->
      <div class="book-grid">
        <!-- 加载中 -->
        <div v-if="isLoading" class="state-block">
          <div class="spinner"></div>
          <p>正在加载书架…</p>
        </div>

        <!-- 空状态 -->
        <div v-else-if="books.length === 0" class="state-block">
          <Library :size="36" class="state-icon" />
          <p class="state-title">书架还是空的</p>
          <p class="state-hint">生成几篇文章后，点击重新扫描即可自动成书。</p>
          <button class="btn primary" @click="scanBooks">重新扫描文章</button>
        </div>

        <!-- 书籍卡片 -->
        <template v-else>
          <article
            v-for="book in books"
            :key="book.id"
            class="book-card"
            role="button"
            tabindex="0"
            @click.stop="openBook(book.id)"
            @keydown.enter="openBook(book.id)"
          >
            <div class="book-card-top">
              <span class="book-theme" :class="`theme-${book.theme || 'general'}`">{{ book.theme || 'general' }}</span>
              <span class="book-icon">{{ getThemeIcon(book.theme) }}</span>
            </div>
            <div class="book-card-body">
              <h2 class="book-title">{{ book.title }}</h2>
              <div class="book-meta">
                <span><strong>{{ book.chapters_count || 0 }}</strong> 章</span>
                <span><strong>{{ formatWordCount(book.total_word_count || 0) }}</strong> 字</span>
              </div>
            </div>
            <div class="book-card-footer">
              <span class="book-open">打开阅读</span>
              <ArrowRight :size="16" class="book-arrow" />
            </div>
          </article>
        </template>
      </div>
    </main>

    <!-- 扫描进度弹窗 -->
    <div v-if="showScanProgress" class="progress-modal">
      <div class="progress-panel">
        <div class="progress-panel-header">
          <span class="progress-title">正在扫描文章</span>
        </div>
        <div class="progress-panel-body">
          <p class="progress-status">{{ scanStatus }}</p>
          <div class="progress-bar">
            <div class="progress-fill" :style="{ width: scanProgress + '%' }"></div>
          </div>
          <div class="progress-percent">{{ scanProgress }}%</div>
        </div>
      </div>
    </div>

    <!-- Toast -->
    <div v-if="toast.show" class="toast" :class="toast.type">
      <span class="toast-icon">{{ toast.type === 'success' ? '✓' : toast.type === 'error' ? '✗' : 'ℹ' }}</span>
      {{ toast.message }}
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { ArrowRight, Library, RefreshCw } from 'lucide-vue-next'
import AppNavbar from '../components/home/AppNavbar.vue'

const router = useRouter()

// ========== 书籍数据 ==========
interface Book {
  id: string
  title: string
  theme?: string
  cover_image?: string
  chapters_count?: number
  total_word_count?: number
}

const books = ref<Book[]>([])
const isLoading = ref(true)
const isScanning = ref(false)

// ========== Toast 通知 ==========
const toast = ref({ show: false, message: '', type: 'info' })

// ========== 扫描进度 ==========
const showScanProgress = ref(false)
const scanProgress = ref(0)
const scanStatus = ref('analyzing blog content...')

// ========== 主题图标映射 ==========
const themeIcons: Record<string, string> = {
  ai: '🤖',
  web: '🌐',
  data: '📊',
  devops: '⚙️',
  security: '🔐',
  general: '📖'
}

const getThemeIcon = (theme?: string) => {
  return themeIcons[theme || 'general'] || '📖'
}

// ========== 工具函数 ==========
const formatWordCount = (count: number) => {
  if (count >= 10000) {
    return (count / 10000).toFixed(1) + '万'
  }
  return count.toString()
}

const showToast = (message: string, type = 'info') => {
  toast.value = { show: true, message, type }
  setTimeout(() => {
    toast.value.show = false
  }, 3000)
}

const handleImageError = (event: Event, book: Book) => {
  const img = event.target as HTMLImageElement
  const parent = img.parentElement
  if (parent) {
    parent.innerHTML = `
      <div class="book-cover-default theme-${book.theme || 'general'}">
        <span class="book-icon">${getThemeIcon(book.theme)}</span>
        <span class="book-title-inner">${book.title}</span>
      </div>
    `
  }
}

// ========== API 调用 ==========
const loadBooks = async () => {
  isLoading.value = true
  try {
    const response = await fetch('/api/books')
    const result = await response.json()
    
    if (result.success) {
      books.value = result.books || []
    } else {
      showToast('加载失败: ' + result.error, 'error')
    }
  } catch (e: any) {
    showToast('加载失败: ' + e.message, 'error')
  } finally {
    isLoading.value = false
  }
}

const scanBooks = async () => {
  if (isScanning.value) return
  
  isScanning.value = true
  showScanProgress.value = true
  scanProgress.value = 0
  
  const steps = [
    { progress: 20, status: 'analyzing blog content...' },
    { progress: 40, status: 'detecting book themes...' },
    { progress: 60, status: 'generating outlines...' }
  ]
  
  for (const step of steps) {
    await new Promise(resolve => setTimeout(resolve, 500))
    scanProgress.value = step.progress
    scanStatus.value = step.status
  }
  
  try {
    const response = await fetch('/api/books/regenerate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' }
    })
    
    const result = await response.json()
    
    scanProgress.value = 80
    scanStatus.value = 'generating covers...'
    await new Promise(resolve => setTimeout(resolve, 500))
    
    scanProgress.value = 100
    scanStatus.value = 'done!'
    await new Promise(resolve => setTimeout(resolve, 500))
    
    if (result.success) {
      showToast(`扫描完成: 创建 ${result.books_created || 0} 本新书, 更新 ${result.books_updated || 0} 本`, 'success')
      loadBooks()
    } else {
      showToast('扫描失败: ' + (result.error || '未知错误'), 'error')
    }
  } catch (e: any) {
    showToast('扫描失败: ' + e.message, 'error')
  } finally {
    showScanProgress.value = false
    isScanning.value = false
  }
}

const openBook = (bookId: string) => {
  console.log('🔵 Opening book clicked:', bookId)
  if (!bookId) {
    console.error('❌ Book ID is empty')
    showToast('书籍 ID 无效', 'error')
    return
  }
  console.log('✅ Navigating to:', `/book/${bookId}`)
  router.push(`/book/${bookId}`).catch((err: any) => {
    console.error('❌ Navigation error:', err)
    showToast('导航失败: ' + err.message, 'error')
  })
}

// ========== 初始化 ==========
onMounted(() => {
  loadBooks()
})
</script>

<style scoped>
.books-container {
  min-height: 100vh;
  font-family: var(--font-sans);
  background: var(--color-bg-base);
  color: var(--color-text-primary);
}
.books-content { max-width: 1200px; margin: 0 auto; padding: 40px 32px 72px; }

.page-header {
  display: flex;
  justify-content: space-between;
  align-items: flex-end;
  gap: 24px;
  padding-bottom: 22px;
  margin-bottom: 24px;
  border-bottom: 1px solid var(--color-border);
}
.page-header h1 { font-size: 28px; font-weight: 600; letter-spacing: -0.01em; }
.page-subtitle { margin-top: 6px; font-size: 14px; color: var(--color-text-secondary); }
.count-num { font-weight: 600; color: var(--color-text-primary); font-variant-numeric: tabular-nums; }

.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 7px;
  padding: 9px 16px;
  border-radius: var(--radius-md);
  border: 1px solid var(--color-border);
  background: var(--color-bg-card);
  color: var(--color-text-primary);
  font-family: inherit;
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 0.15s ease, border-color 0.15s ease;
}
.btn:hover:not(:disabled) { background: var(--color-bg-hover); }
.btn.primary {
  border-color: transparent;
  background: var(--color-primary);
  color: var(--color-primary-foreground);
}
.btn.primary:hover:not(:disabled) { background: var(--color-primary-hover); }
.btn:disabled { opacity: 0.55; cursor: default; }
.spin { animation: spin 1s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }

.book-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(270px, 1fr));
  gap: 16px;
}

.book-card {
  display: flex;
  flex-direction: column;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  background: var(--color-bg-card);
  overflow: hidden;
  cursor: pointer;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
  user-select: none;
  outline: none;
}
.book-card:hover, .book-card:focus-visible {
  border-color: var(--color-border-hover);
  box-shadow: var(--shadow-card-hover);
}
.book-card-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 12px 16px;
  border-bottom: 1px solid var(--color-border-light);
}
.book-icon { font-size: 18px; }
.book-theme {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: var(--radius-sm);
  font-weight: 500;
  background: var(--color-secondary);
  color: var(--color-text-secondary);
}
.theme-ai { background: var(--color-primary-light); color: var(--color-primary); }
.theme-web { background: #e0f2fe; color: #0369a1; }
.theme-data { background: #cffafe; color: #0e7490; }
.theme-devops { background: var(--color-success-light); color: #15803d; }
.theme-security { background: var(--color-warning-light); color: #b45309; }
.theme-general { background: var(--color-secondary); color: var(--color-text-secondary); }

.book-card-body { padding: 16px; flex: 1; }
.book-title {
  font-size: 15px;
  font-weight: 600;
  line-height: 1.45;
  color: var(--color-text-primary);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.book-meta {
  display: flex;
  gap: 14px;
  margin-top: 12px;
  font-size: 12px;
  color: var(--color-text-tertiary);
}
.book-meta strong { color: var(--color-text-primary); font-weight: 600; font-variant-numeric: tabular-nums; }

.book-card-footer {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 10px 16px;
  border-top: 1px solid var(--color-border-light);
  font-size: 13px;
  color: var(--color-primary);
  font-weight: 500;
}
.book-arrow { transition: transform 0.15s ease; }
.book-card:hover .book-arrow { transform: translateX(3px); }

/* 状态块 */
.state-block {
  grid-column: 1 / -1;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
  text-align: center;
  padding: 64px 20px;
  color: var(--color-text-tertiary);
  font-size: 14px;
}
.state-icon { color: var(--color-text-muted); }
.state-title { color: var(--color-text-primary); font-weight: 500; font-size: 15px; }
.state-hint { font-size: 13px; margin-bottom: 6px; }
.spinner {
  width: 26px; height: 26px;
  border: 3px solid var(--color-secondary);
  border-top-color: var(--color-primary);
  border-radius: 50%;
  animation: spin 1s linear infinite;
}

/* 进度弹窗 */
.progress-modal {
  position: fixed;
  inset: 0;
  background: rgba(0, 0, 0, 0.3);
  display: flex;
  align-items: center;
  justify-content: center;
  z-index: var(--z-modal);
  animation: fadeIn 0.2s ease;
}
@keyframes fadeIn { from { opacity: 0; } to { opacity: 1; } }
.progress-panel {
  background: var(--color-bg-card);
  border: 1px solid var(--color-border);
  border-radius: 16px;
  width: 420px;
  max-width: calc(100vw - 32px);
  overflow: hidden;
  box-shadow: var(--shadow-xl);
}
.progress-panel-header { padding: 14px 18px; border-bottom: 1px solid var(--color-border-light); }
.progress-title { font-size: 14px; font-weight: 600; color: var(--color-text-primary); }
.progress-panel-body { padding: 20px 18px 24px; }
.progress-status { font-size: 13px; color: var(--color-text-secondary); }
.progress-bar {
  width: 100%;
  height: 6px;
  background: var(--color-secondary);
  border-radius: var(--radius-full);
  overflow: hidden;
  margin: 14px 0;
}
.progress-fill {
  height: 100%;
  background: var(--color-primary);
  border-radius: inherit;
  transition: width 0.3s ease;
}
.progress-percent { text-align: center; font-size: 13px; color: var(--color-text-secondary); font-weight: 600; font-variant-numeric: tabular-nums; }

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
  color: var(--color-text-primary);
  z-index: 1001;
  box-shadow: var(--shadow-lg);
  animation: toastIn 0.3s cubic-bezier(0.4, 0, 0.2, 1);
}
@keyframes toastIn { from { opacity: 0; transform: translateY(16px); } to { opacity: 1; transform: translateY(0); } }
.toast.success { background: var(--color-success-light); border-color: rgba(34, 197, 94, 0.3); color: #15803d; }
.toast.error { background: var(--color-error-light); border-color: rgba(236, 19, 19, 0.3); color: #b91c1c; }
.toast-icon { margin-right: 8px; }

@media (max-width: 768px) {
  .books-content { padding: 24px 16px 48px; }
  .page-header { flex-direction: column; align-items: flex-start; gap: 14px; }
  .book-grid { grid-template-columns: 1fr; }
}
</style>
