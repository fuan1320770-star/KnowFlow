<template>
  <div class="reader-container" >
    <AppNavbar :app-config="{ title: '书架' }" />
    <!-- 顶部工具栏 -->
    <nav class="reader-nav">
      <div class="reader-nav-left">
        <router-link to="/books" class="back-link" aria-label="返回书架">
          <ArrowLeft :size="16" />
        </router-link>
        <span class="reader-book-name">{{ bookData?.title || '阅读' }}</span>
      </div>
      <div class="reader-nav-right">
        <router-link to="/books" class="nav-cmd">书架</router-link>
        <router-link to="/" class="nav-cmd">开始写作</router-link>
      </div>
    </nav>
    
    <!-- 加载状态 -->
    <div v-if="isLoading" class="loading-state">
      <div class="spinner"></div>
      <div class="state-text">正在加载书籍…</div>
    </div>
    
    <!-- 错误状态 -->
    <div v-else-if="errorMsg" class="error-state">
      <div class="state-text error-text">加载失败：{{ errorMsg }}</div>
      <router-link to="/books" class="cmd-btn">返回书架</router-link>
    </div>
    
    <!-- 主内容 -->
    <div v-else class="reader-layout">
      <!-- 侧边栏 -->
      <aside class="sidebar">
        <div class="sidebar-header">
          <span class="book-name">目录</span>
        </div>
        <nav class="sidebar-nav">
          <div class="nav-item home" :class="{ active: !currentChapterId }" @click="goToHome">
            <span class="nav-icon">📁</span>
            <span class="nav-text">书籍首页</span>
          </div>
          <template v-for="(group, groupTitle) in chapterGroups" :key="groupTitle">
            <div class="nav-group-title">{{ groupTitle }}</div>
            <div 
              v-for="section in group" 
              :key="section.id"
              class="nav-item"
              :class="{ active: currentChapterId === section.id }"
              @click="loadChapter(section.id)"
            >
              <span class="nav-icon">{{ section.blog_id ? '📄' : '📝' }}</span>
              <span class="nav-text">{{ section.section_title }}</span>
              <span v-if="section.blog_id" class="nav-status built">✓</span>
              <span v-else class="nav-status pending">...</span>
            </div>
          </template>
        </nav>
      </aside>
      
      <!-- 内容区域 -->
      <main class="content-area">
        <!-- 书籍首页 -->
        <div v-if="!currentChapterId" class="book-home">
          <div class="terminal-panel">
            <div class="terminal-panel-header">
              <span class="panel-title">{{ bookData?.title }}</span>
            </div>
            <div class="terminal-panel-body">
              <div class="book-facts">
                <div class="fact"><span class="fact-key">书名</span><span class="fact-val">{{ bookData?.title }}</span></div>
                <div class="fact"><span class="fact-key">章节</span><span class="fact-val">{{ bookData?.chapters_count || 0 }}</span></div>
                <div class="fact"><span class="fact-key">字数</span><span class="fact-val">{{ bookData?.total_word_count || 0 }}</span></div>
                <div class="fact"><span class="fact-key">文章</span><span class="fact-val">{{ bookData?.blogs_count || 0 }}</span></div>
              </div>
              <p v-if="homepage?.slogan" class="book-slogan">{{ homepage.slogan }}</p>
              <p class="book-desc">{{ bookData?.description || '暂无简介' }}</p>
            </div>
          </div>
          
          <div v-if="homepage?.introduction" class="terminal-panel">
            <div class="terminal-panel-header"><span class="panel-title">简介</span></div>
            <div class="terminal-panel-body"><p>{{ homepage.introduction }}</p></div>
          </div>
          
          <div v-if="homepage?.highlights?.length" class="terminal-panel">
            <div class="terminal-panel-header"><span class="panel-title">亮点</span></div>
            <div class="terminal-panel-body">
              <div v-for="(h, i) in homepage.highlights" :key="i" class="highlight-item">
                <span class="highlight-icon">{{ h.icon }}</span>
                <span class="highlight-title">{{ h.title }}</span>
                <span class="highlight-desc">{{ h.description }}</span>
              </div>
            </div>
          </div>
          
          <div class="terminal-panel">
            <div class="terminal-panel-header"><span class="panel-title">章节大纲</span></div>
            <div class="terminal-panel-body outline-content" v-html="outlineHtml"></div>
          </div>
          
          <div v-if="homepage?.target_audience?.length" class="terminal-panel">
            <div class="terminal-panel-header"><span class="panel-title">目标读者</span></div>
            <div class="terminal-panel-body">
              <div v-for="(a, i) in homepage.target_audience" :key="i" class="list-item">- {{ a }}</div>
            </div>
          </div>
          
          <div v-if="homepage?.prerequisites?.length" class="terminal-panel">
            <div class="terminal-panel-header"><span class="panel-title">前置知识</span></div>
            <div class="terminal-panel-body">
              <div v-for="(p, i) in homepage.prerequisites" :key="i" class="list-item">- {{ p }}</div>
            </div>
          </div>
        </div>
        
        <!-- 章节内容 -->
        <div v-else class="chapter-content">
          <div v-if="chapterLoading" class="loading-state" style="height: 300px;">
            <div class="spinner"></div>
            <div class="state-text">正在加载章节…</div>
          </div>
          <div v-else-if="!chapterContent" class="pending-chapter">
            <div class="state-text">该章节内容待完善</div>
          </div>
          <div v-else class="markdown-body" v-html="renderedContent"></div>
        </div>
      </main>
    </div>

    <!-- 底部备案信息 -->
    <Footer />
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, watch, nextTick } from 'vue'
import { useRoute } from 'vue-router'
import { marked } from 'marked'
import { ArrowLeft } from 'lucide-vue-next'
import AppNavbar from '../components/home/AppNavbar.vue'
import Footer from '../components/Footer.vue'

const route = useRoute()

// ========== 状态 ==========
const isLoading = ref(true)
const errorMsg = ref('')
const bookId = ref('')

interface BookData {
  id: string
  title: string
  description?: string
  theme?: string
  cover_image?: string
  chapters_count?: number
  total_word_count?: number
  blogs_count?: number
  homepage_content?: string
  full_outline?: string
  chapters?: Array<{
    id: string
    chapter_title: string
    chapter_index: number
    section_title: string
    section_index: string
    blog_id?: string
  }>
}

const bookData = ref<BookData | null>(null)
const homepage = ref<any>(null)
const fullOutline = ref<any>(null)

// ========== 章节状态 ==========
const currentChapterId = ref<string | null>(null)
const chapterLoading = ref(false)
const chapterContent = ref('')

// ========== 主题图标 ==========
const themeIcons: Record<string, string> = {
  ai: '🤖',
  web: '🌐',
  data: '📊',
  devops: '⚙️',
  security: '🔐',
  general: '📖'
}

const getThemeIcon = (theme?: string) => themeIcons[theme || 'general'] || '📖'

const formatWordCount = (count: number) => {
  if (count >= 10000) return (count / 10000).toFixed(1) + ' 万字'
  return count + ' 字'
}

// ========== 章节分组 ==========
const chapterGroups = computed(() => {
  if (!bookData.value?.chapters) return {}
  
  const groups: Record<string, any[]> = {}
  for (const chapter of bookData.value.chapters) {
    const title = chapter.chapter_title || '未分类'
    if (!groups[title]) groups[title] = []
    groups[title].push(chapter)
  }
  return groups
})

// ========== 大纲 HTML ==========
const outlineHtml = computed(() => {
  if (fullOutline.value?.chapters) {
    return generateFullOutlineHtml(fullOutline.value)
  }
  return generateOutlineHtml()
})

const generateOutlineHtml = () => {
  if (!bookData.value?.chapters?.length) return '<p>暂无大纲</p>'
  
  const groups: Record<number, { title: string; sections: any[] }> = {}
  for (const chapter of bookData.value.chapters) {
    const idx = chapter.chapter_index
    if (!groups[idx]) {
      groups[idx] = { title: chapter.chapter_title, sections: [] }
    }
    groups[idx].sections.push(chapter)
  }
  
  let html = ''
  for (const [idx, group] of Object.entries(groups)) {
    html += `<p><strong>第 ${idx} 章 ${group.title}</strong></p><ul>`
    for (const section of group.sections) {
      if (section.blog_id) {
        html += `<li><a href="javascript:void(0)" onclick="window.loadChapter('${section.id}')">${section.section_index} ${section.section_title}</a> 📄</li>`
      } else {
        html += `<li>${section.section_index} ${section.section_title} <em>(待完善)</em></li>`
      }
    }
    html += '</ul>'
  }
  return html
}

const generateFullOutlineHtml = (outline: any) => {
  if (!outline?.chapters?.length) return '<p>暂无大纲</p>'
  
  let html = ''
  for (const chapter of outline.chapters) {
    html += `<p><strong>第 ${chapter.index} 章 ${chapter.title}</strong></p><ul>`
    
    for (const section of chapter.sections || []) {
      if (section.type === 'series') {
        const statusIcon = section.status === 'built' ? '✅' : (section.status === 'partial' ? '🔄' : '📝')
        html += `<li>${statusIcon} <strong>${section.title}</strong> (${section.articles?.length || 0} 篇)<ul>`
        
        for (const article of section.articles || []) {
          const articleIcon = article.status === 'built' ? '✅' : '📝'
          if (article.status === 'built' && article.chapter_id) {
            html += `<li>${articleIcon} [${article.order}/${article.total}] <a href="javascript:void(0)" onclick="window.loadChapter('${article.chapter_id}')">${article.title}</a></li>`
          } else {
            html += `<li>${articleIcon} [${article.order}/${article.total}] ${article.title} <em>待建设</em></li>`
          }
        }
        html += '</ul></li>'
      } else {
        const statusIcon = section.status === 'built' ? '✅' : '📝'
        if (section.status === 'built' && section.chapter_id) {
          html += `<li>${statusIcon} <a href="javascript:void(0)" onclick="window.loadChapter('${section.chapter_id}')">${section.title}</a></li>`
        } else {
          html += `<li>${statusIcon} ${section.title} <em>待建设</em></li>`
        }
      }
    }
    html += '</ul>'
  }
  return html
}

// ========== 渲染内容 ==========
const renderedContent = computed(() => {
  if (!chapterContent.value) return ''
  
  // 转换图片路径
  let content = chapterContent.value
  content = content.replace(/\(\.\//g, '(/outputs/')
  content = content.replace(/\(images\//g, '(/outputs/images/')
  content = content.replace(/src="\.\/images\//g, 'src="/outputs/images/')
  
  // 使用 marked 渲染 Markdown
  return marked(content)
})

// ========== API 调用 ==========
const loadBook = async () => {
  if (!bookId.value) {
    errorMsg.value = '缺少书籍 ID 参数'
    isLoading.value = false
    return
  }
  
  try {
    const response = await fetch(`/api/books/${bookId.value}`)
    const result = await response.json()
    
    if (result.success) {
      bookData.value = result.book
      document.title = result.book.title + ' - vibe-blog'
      
      // 解析首页内容
      if (result.book.homepage_content) {
        try {
          homepage.value = typeof result.book.homepage_content === 'string'
            ? JSON.parse(result.book.homepage_content)
            : result.book.homepage_content
        } catch (e) { console.warn('解析首页内容失败:', e) }
      }
      
      // 解析完整大纲
      if (result.book.full_outline) {
        try {
          fullOutline.value = typeof result.book.full_outline === 'string'
            ? JSON.parse(result.book.full_outline)
            : result.book.full_outline
        } catch (e) { console.warn('解析完整大纲失败:', e) }
      }
    } else {
      errorMsg.value = result.error || '无法获取书籍信息'
    }
  } catch (e: any) {
    errorMsg.value = e.message
  } finally {
    isLoading.value = false
  }
}

const loadChapter = async (chapterId: string) => {
  currentChapterId.value = chapterId
  chapterLoading.value = true
  chapterContent.value = ''
  
  try {
    const response = await fetch(`/api/books/${bookId.value}/chapters/${chapterId}`)
    const result = await response.json()
    
    if (result.success && result.has_content && result.markdown_content) {
      chapterContent.value = result.markdown_content
      
      // 渲染后高亮代码
      await nextTick()
      highlightCode()
      renderMermaid()
    }
  } catch (e: any) {
    console.error('加载章节失败:', e)
  } finally {
    chapterLoading.value = false
  }
}

const goToHome = () => {
  currentChapterId.value = null
  chapterContent.value = ''
}

// ========== 代码高亮和 Mermaid ==========
const highlightCode = () => {
  if ((window as any).hljs) {
    document.querySelectorAll('pre code').forEach((block) => {
      (window as any).hljs.highlightElement(block)
    })
  }
}

const renderMermaid = () => {
  if ((window as any).mermaid) {
    document.querySelectorAll('pre code.language-mermaid, pre code.lang-mermaid').forEach((block) => {
      const pre = block.parentElement
      if (pre) {
        const div = document.createElement('div')
        div.className = 'mermaid'
        let code = block.textContent || ''
        code = code.replace(/(\bsubgraph\s+\w+)\[""\]/g, '$1[" "]')
        code = code.replace(/(\w+)\[""\]/g, '$1[" "]')
        div.textContent = code
        pre.parentNode?.replaceChild(div, pre)
      }
    })
    ;(window as any).mermaid.run({ nodes: document.querySelectorAll('.mermaid') })
  }
}

// ========== 初始化 ==========
onMounted(() => {
  bookId.value = route.params.id as string
  loadBook()
  
  // 暴露全局函数供大纲链接使用
  ;(window as any).loadChapter = loadChapter
})

watch(() => route.params.id, (newId) => {
  if (newId && newId !== bookId.value) {
    bookId.value = newId as string
    currentChapterId.value = null
    chapterContent.value = ''
    isLoading.value = true
    loadBook()
  }
})
</script>

<style scoped>
.reader-container {
  /* 本地变量映射到 DSH token */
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
  --code-variable: var(--color-syntax-variable);
  --code-operator: var(--color-syntax-operator);
  --glass-bg: var(--color-bg-card);

  min-height: 100vh;
  font-family: var(--font-sans);
  background: var(--color-bg-base);
  color: var(--color-text-primary);
}

/* 顶部工具栏 */
.reader-nav {
  display: flex;
  justify-content: space-between;
  align-items: center;
  height: 56px;
  padding: 0 24px;
  background: var(--color-bg-card);
  border-bottom: 1px solid var(--color-border);
  position: sticky;
  top: 0;
  z-index: 100;
}
.reader-nav-left, .reader-nav-right { display: flex; align-items: center; gap: 8px; min-width: 0; }
.back-link {
  display: grid;
  place-items: center;
  width: 32px;
  height: 32px;
  border-radius: var(--radius-md);
  color: var(--color-text-secondary);
  transition: background-color 0.15s ease, color 0.15s ease;
  flex-shrink: 0;
}
.back-link:hover { background: var(--color-bg-hover); color: var(--color-text-primary); }
.reader-book-name { font-size: 14px; font-weight: 500; color: var(--color-text-primary); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.nav-cmd { font-size: 13px; color: var(--color-text-secondary); text-decoration: none; padding: 6px 12px; border-radius: var(--radius-md); transition: background-color 0.15s ease, color 0.15s ease; }
.nav-cmd:hover { background: var(--color-bg-hover); color: var(--color-text-primary); }

/* 加载和错误状态 */
.loading-state, .error-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  height: calc(100vh - 120px);
  gap: 14px;
  color: var(--color-text-tertiary);
}
.state-text { font-size: 13px; }
.error-text { color: var(--color-error); }
.spinner { width: 28px; height: 28px; border: 3px solid var(--color-secondary); border-top-color: var(--color-primary); border-radius: 50%; animation: spin 1s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
.cmd-btn {
  padding: 8px 16px;
  background: var(--color-bg-card);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  font-size: 13px;
  font-weight: 500;
  color: var(--color-text-primary);
  text-decoration: none;
}
.cmd-btn:hover { background: var(--color-bg-hover); }

/* 布局 */
.reader-layout { display: flex; min-height: calc(100vh - 56px); align-items: flex-start; }

/* 目录侧栏（布局内 sticky，不与 DSH 全局侧栏冲突） */
.sidebar {
  width: 280px;
  flex-shrink: 0;
  background: var(--color-bg-card);
  border-right: 1px solid var(--color-border);
  position: sticky;
  top: 56px;
  height: calc(100vh - 56px);
  overflow-y: auto;
}
.sidebar-header {
  padding: 14px 18px;
  border-bottom: 1px solid var(--color-border-light);
  display: flex;
  align-items: center;
  gap: 12px;
}
.book-name { font-size: 13px; font-weight: 600; color: var(--color-text-primary); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.sidebar-nav { padding: 8px 8px 16px; }
.nav-item {
  padding: 8px 10px;
  cursor: pointer;
  font-size: 13px;
  color: var(--color-text-secondary);
  display: flex;
  align-items: center;
  gap: 8px;
  border-radius: var(--radius-md);
  transition: background-color 0.15s ease, color 0.15s ease;
  margin: 1px 0;
}
.nav-item:hover { background: var(--color-bg-hover); color: var(--color-text-primary); }
.nav-item.active {
  background: var(--color-primary-light);
  color: var(--color-primary);
  font-weight: 500;
}
.nav-item.home { font-weight: 500; }
.nav-icon { font-size: 14px; flex-shrink: 0; }
.nav-text { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.nav-status { font-size: 11px; padding: 1px 6px; border-radius: var(--radius-sm); flex-shrink: 0; }
.nav-status.built { color: #15803d; background: var(--color-success-light); }
.nav-status.pending { color: var(--color-text-tertiary); background: var(--color-secondary); }
.nav-group-title {
  padding: 14px 10px 6px;
  font-size: 12px;
  color: var(--color-text-tertiary);
  font-weight: 500;
}

/* 内容区域 */
.content-area {
  flex: 1;
  min-width: 0;
  padding: 24px 32px 48px;
  max-width: 900px;
}

/* 面板 */
.terminal-panel {
  background: var(--color-bg-card);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  margin-bottom: 16px;
  overflow: hidden;
}
.terminal-panel-header {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 12px 20px;
  border-bottom: 1px solid var(--color-border-light);
}
.panel-title { font-size: 14px; color: var(--color-text-primary); font-weight: 600; }
.terminal-panel-body { padding: 18px 20px; font-size: 14px; line-height: 1.7; color: var(--color-text-secondary); }
.terminal-panel-body p { white-space: pre-wrap; }

/* 书籍信息 */
.book-facts { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px 24px; }
.fact { display: flex; align-items: baseline; gap: 12px; font-size: 14px; }
.fact-key { color: var(--color-text-tertiary); min-width: 40px; font-size: 13px; }
.fact-val { color: var(--color-text-primary); font-weight: 500; }
.book-slogan { font-size: 15px; color: var(--color-text-secondary); margin: 18px 0 8px; }
.book-desc { font-size: 14px; color: var(--color-text-tertiary); line-height: 1.65; }

/* 亮点 */
.highlight-item { display: flex; align-items: flex-start; gap: 12px; padding: 10px 0; border-bottom: 1px solid var(--color-border-light); }
.highlight-item:last-child { border-bottom: none; }
.highlight-icon { font-size: 16px; }
.highlight-title { color: var(--color-text-primary); font-weight: 500; min-width: 100px; }
.highlight-desc { color: var(--color-text-secondary); flex: 1; }

/* 列表项 */
.list-item { padding: 4px 0; color: var(--color-text-secondary); font-size: 14px; }

/* 大纲 */
.outline-content { font-size: 14px; }
.outline-content :deep(p) { margin: 0 0 8px 0; color: var(--color-text-primary); }
.outline-content :deep(strong) { color: var(--color-text-primary); font-weight: 600; }
.outline-content :deep(ul) { margin: 0 0 14px 0; padding-left: 20px; }
.outline-content :deep(li) { margin-bottom: 5px; color: var(--color-text-secondary); }
.outline-content :deep(a) { color: var(--color-primary); text-decoration: none; }
.outline-content :deep(a:hover) { text-decoration: underline; }
.outline-content :deep(em) { color: var(--color-text-tertiary); font-style: normal; }

/* 章节内容 */
.chapter-content {
  background: var(--color-bg-card);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  padding: 32px 40px 40px;
  min-height: 400px;
}
.pending-chapter { padding: 80px; text-align: center; }

/* Markdown 渲染 */
.markdown-body { font-size: 16px; line-height: 1.8; color: var(--color-text-primary); }
.markdown-body :deep(h1) { font-size: 26px; margin: 0 0 24px; font-weight: 600; letter-spacing: -0.01em; color: var(--color-text-primary); }
.markdown-body :deep(h2) { font-size: 20px; margin: 32px 0 14px; color: var(--color-text-primary); font-weight: 600; border-bottom: 1px solid var(--color-border); padding-bottom: 8px; }
.markdown-body :deep(h3) { font-size: 17px; margin: 24px 0 12px; color: var(--color-text-primary); font-weight: 600; }
.markdown-body :deep(p) { margin: 0 0 16px; }
.markdown-body :deep(ul), .markdown-body :deep(ol) { margin: 0 0 16px; padding-left: 26px; }
.markdown-body :deep(li) { margin-bottom: 8px; }
.markdown-body :deep(pre) {
  background: var(--color-muted);
  border: 1px solid var(--color-border-light);
  border-radius: var(--radius-lg);
  padding: 16px;
  overflow-x: auto;
  margin: 20px 0;
  font-size: 13px;
  line-height: 1.6;
}
.markdown-body :deep(code) { font-family: var(--font-mono); font-size: 0.88em; }
.markdown-body :deep(pre code) { color: var(--color-text-primary); }
.markdown-body :deep(:not(pre) > code) {
  background: var(--color-secondary);
  padding: 2px 6px;
  border-radius: 5px;
  color: var(--color-text-primary);
}
.markdown-body :deep(img) { max-width: 100%; border-radius: var(--radius-lg); margin: 20px 0; }
.markdown-body :deep(blockquote) {
  border-left: 3px solid var(--color-primary);
  margin: 20px 0;
  padding: 12px 18px;
  background: var(--color-muted);
  border-radius: 0 var(--radius-md) var(--radius-md) 0;
  color: var(--color-text-secondary);
}
.markdown-body :deep(a) { color: var(--color-primary); text-decoration: none; }
.markdown-body :deep(a:hover) { text-decoration: underline; }
.markdown-body :deep(table) { width: 100%; border-collapse: collapse; margin: 20px 0; font-size: 14px; }
.markdown-body :deep(th), .markdown-body :deep(td) { border: 1px solid var(--color-border); padding: 10px 14px; text-align: left; }
.markdown-body :deep(th) { background: var(--color-muted); font-weight: 500; font-size: 13px; color: var(--color-text-secondary); }
.markdown-body :deep(tr:hover td) { background: var(--color-muted); }
.markdown-body :deep(.mermaid) { text-align: center; margin: 24px 0; }

/* 响应式 */
@media (max-width: 960px) {
  .reader-layout { flex-direction: column; }
  .sidebar { width: 100%; position: static; height: auto; border-right: none; border-bottom: 1px solid var(--color-border); }
  .content-area { padding: 16px; }
  .chapter-content { padding: 20px 16px 28px; }
  .reader-nav { padding: 0 12px; }
  .nav-cmd { display: none; }
  .book-facts { grid-template-columns: 1fr; }
}
</style>
