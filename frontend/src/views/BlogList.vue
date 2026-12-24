<template>
  <div class="blog-list-page">
    <AppNavbar :app-config="{ title: '文章库' }" />
    <main class="bl-content">
      <header class="bl-header">
        <div>
          <h1>文章库</h1>
          <p class="bl-subtitle">浏览、搜索和筛选已生成的技术文章。</p>
        </div>
      </header>

      <!-- 搜索 + 计数 + 排序 -->
      <section class="bl-toolbar">
        <div class="bl-search">
          <Search :size="16" class="bl-search-icon" />
          <input
            v-model="searchQuery"
            type="text"
            :placeholder="`搜索 ${mockBlogs.length} 篇文章...`"
            aria-label="搜索文章"
          />
          <button v-if="searchQuery" class="bl-clear" @click="searchQuery = ''">清除</button>
        </div>
        <span class="bl-count">{{ filteredBlogs.length }} 篇文章</span>
        <div class="bl-sort">
          <button
            v-for="sort in sortOptions"
            :key="sort.value"
            :class="{ active: currentSort === sort.value }"
            @click="currentSort = sort.value"
          >
            {{ sort.label }}
          </button>
        </div>
      </section>

      <!-- 文章卡片 -->
      <div class="bl-grid">
        <article
          v-for="blog in filteredBlogs"
          :key="blog.id"
          class="bl-card"
        >
          <div class="bl-card-top">
            <span class="bl-file"><FileText :size="14" />{{ blog.filename }}</span>
            <span class="bl-stars" :aria-label="`${blog.stars} 星`">{{ '★'.repeat(blog.stars) }}</span>
          </div>
          <div class="bl-card-body">
            <h2>{{ blog.title }}</h2>
            <p class="bl-desc">{{ blog.description }}</p>
            <div class="bl-tags">
              <span v-for="tag in blog.tags" :key="tag">#{{ tag }}</span>
            </div>
            <div class="bl-card-footer">
              <div class="bl-author">
                <span class="bl-avatar">{{ blog.author[0] }}</span>
                <span>{{ blog.author }}</span>
              </div>
              <time class="bl-date">{{ blog.date }}</time>
            </div>
          </div>
        </article>
      </div>

      <!-- 空状态 -->
      <div v-if="filteredBlogs.length === 0" class="bl-empty">
        <p class="bl-empty-title">没有找到匹配的文章</p>
        <p class="bl-empty-hint">尝试调整搜索关键词，或清除筛选条件。</p>
      </div>
    </main>
  </div>
</template>

<script setup lang="ts">
import { ref, computed } from 'vue'
import { FileText, Search } from 'lucide-vue-next'
import AppNavbar from '../components/home/AppNavbar.vue'

const searchQuery = ref('')
const currentSort = ref('stars')

const sortOptions = [
  { value: 'stars', label: '热门' },
  { value: 'recent', label: '最新' }
]

const mockBlogs = [
  {
    id: 1,
    title: 'ModernWebDev',
    description: '现代 Web 开发完整指南',
    author: 'Alice Chen',
    filename: 'modern-web.ts',
    stars: 5,
    tags: ['react', 'typescript', 'vite'],
    date: '2026-02-05'
  },
  {
    id: 2,
    title: 'Vue3Mastery',
    description: 'Vue 3 组合式 API 深度解析',
    author: 'Bob Zhang',
    filename: 'vue3-guide.vue',
    stars: 5,
    tags: ['vue', 'composition-api', 'pinia'],
    date: '2026-02-04'
  },
  {
    id: 3,
    title: 'AIIntegration',
    description: '将 AI 集成到你的应用中',
    author: 'Carol Liu',
    filename: 'ai-integration.md',
    stars: 4,
    tags: ['ai', 'openai', 'langchain'],
    date: '2026-02-03'
  },
  {
    id: 4,
    title: 'TailwindPro',
    description: 'Tailwind CSS 专业实践',
    author: 'David Wang',
    filename: 'tailwind-pro.css',
    stars: 4,
    tags: ['tailwind', 'css', 'design'],
    date: '2026-02-02'
  },
  {
    id: 5,
    title: 'TypeScriptPatterns',
    description: 'TypeScript 高级设计模式',
    author: 'Eve Li',
    filename: 'ts-patterns.ts',
    stars: 5,
    tags: ['typescript', 'patterns', 'advanced'],
    date: '2026-01-01'
  },
  {
    id: 6,
    title: 'PerformanceOpt',
    description: 'Web 应用性能优化实战',
    author: 'Frank Zhou',
    filename: 'performance.js',
    stars: 4,
    tags: ['performance', 'optimization', 'web-vitals'],
    date: '2026-01-31'
  }
]

const filteredBlogs = computed(() => {
  let blogs = mockBlogs

  if (searchQuery.value) {
    const query = searchQuery.value.toLowerCase()
    blogs = blogs.filter(blog =>
      blog.title.toLowerCase().includes(query) ||
      blog.description.toLowerCase().includes(query) ||
      blog.author.toLowerCase().includes(query) ||
      blog.tags.some(tag => tag.toLowerCase().includes(query))
    )
  }

  if (currentSort.value === 'stars') {
    blogs = [...blogs].sort((a, b) => b.stars - a.stars)
  } else if (currentSort.value === 'recent') {
    blogs = [...blogs].sort((a, b) => new Date(b.date).getTime() - new Date(a.date).getTime())
  }

  return blogs
})
</script>

<style scoped>
.blog-list-page {
  min-height: 100vh;
  background: var(--color-bg-base);
  color: var(--color-text-primary);
}
.bl-content {
  max-width: 1120px;
  margin: 0 auto;
  padding: 40px 32px 72px;
}
.bl-header h1 {
  margin: 0;
  font-size: 26px;
  font-weight: 600;
  letter-spacing: -0.01em;
}
.bl-subtitle {
  margin: 6px 0 0;
  color: var(--color-text-secondary);
  font-size: 14px;
}

.bl-toolbar {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  margin: 22px 0 20px;
}
.bl-search {
  position: relative;
  display: flex;
  align-items: center;
  flex: 1;
  min-width: 220px;
  max-width: 420px;
  height: 38px;
  padding: 0 10px 0 34px;
  border: 1px solid var(--color-border);
  border-radius: 10px;
  background: var(--color-bg-card);
  transition: border-color 0.15s ease;
}
.bl-search:focus-within { border-color: var(--color-border-focus); }
.bl-search-icon {
  position: absolute;
  left: 11px;
  color: var(--color-text-tertiary);
}
.bl-search input {
  flex: 1;
  border: none;
  outline: none;
  background: transparent;
  color: var(--color-text-primary);
  font-family: inherit;
  font-size: 14px;
}
.bl-search input::placeholder { color: var(--color-text-muted); }
.bl-clear {
  border: none;
  background: transparent;
  color: var(--color-text-tertiary);
  font-size: 12px;
  cursor: pointer;
  padding: 2px 4px;
}
.bl-clear:hover { color: var(--color-text-primary); }
.bl-count {
  font-size: 13px;
  color: var(--color-text-tertiary);
  white-space: nowrap;
}
.bl-sort {
  display: flex;
  gap: 2px;
  margin-left: auto;
  padding: 3px;
  border: 1px solid var(--color-border);
  border-radius: 10px;
  background: var(--color-muted);
}
.bl-sort button {
  border: none;
  background: transparent;
  padding: 5px 12px;
  border-radius: 7px;
  font-family: inherit;
  font-size: 13px;
  color: var(--color-text-secondary);
  cursor: pointer;
  transition: background-color 0.15s ease, color 0.15s ease;
}
.bl-sort button:hover { color: var(--color-text-primary); }
.bl-sort button.active {
  background: var(--color-bg-card);
  color: var(--color-text-primary);
  font-weight: 500;
  box-shadow: var(--shadow-xs);
}

.bl-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 16px;
}
.bl-card {
  display: flex;
  flex-direction: column;
  border: 1px solid var(--color-border);
  border-radius: 12px;
  background: var(--color-bg-card);
  overflow: hidden;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}
.bl-card:hover {
  border-color: var(--color-border-hover);
  box-shadow: var(--shadow-card-hover);
}
.bl-card-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 14px;
  border-bottom: 1px solid var(--color-border-light);
  font-size: 12px;
  color: var(--color-text-tertiary);
}
.bl-file {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.bl-stars {
  color: #f59e0b;
  font-size: 11px;
  letter-spacing: 1px;
  white-space: nowrap;
}
.bl-card-body {
  display: flex;
  flex-direction: column;
  flex: 1;
  padding: 16px 16px 14px;
}
.bl-card-body h2 {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  letter-spacing: -0.005em;
}
.bl-desc {
  margin: 6px 0 0;
  color: var(--color-text-secondary);
  font-size: 13px;
  line-height: 1.55;
  flex: 1;
}
.bl-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 14px;
}
.bl-tags span {
  padding: 2px 8px;
  border-radius: 6px;
  background: var(--color-secondary);
  color: var(--color-text-secondary);
  font-size: 12px;
}
.bl-card-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-top: 16px;
  padding-top: 12px;
  border-top: 1px solid var(--color-border-light);
}
.bl-author {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  color: var(--color-text-secondary);
}
.bl-avatar {
  display: grid;
  place-items: center;
  width: 24px;
  height: 24px;
  border-radius: 50%;
  background: var(--color-primary-light);
  color: var(--color-primary);
  font-size: 12px;
  font-weight: 600;
}
.bl-date {
  font-size: 12px;
  color: var(--color-text-tertiary);
  font-variant-numeric: tabular-nums;
}

.bl-empty {
  padding: 64px 0;
  text-align: center;
}
.bl-empty-title {
  margin: 0;
  font-size: 15px;
  font-weight: 500;
  color: var(--color-text-primary);
}
.bl-empty-hint {
  margin: 6px 0 0;
  font-size: 13px;
  color: var(--color-text-tertiary);
}

@media (max-width: 1100px) {
  .bl-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 720px) {
  .bl-content { padding: 24px 16px 48px; }
  .bl-grid { grid-template-columns: 1fr; }
  .bl-sort { margin-left: 0; }
}
</style>
