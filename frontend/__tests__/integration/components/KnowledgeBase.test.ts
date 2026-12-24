// KnowledgeBase view tests: catalog tree, document detail, AI overview and citations.
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import KnowledgeBase from '../../../src/views/KnowledgeBase.vue'

const jsonResponse = (data: any, ok = true, status = ok ? 200 : 500) => ({ ok, status, json: async () => data })

const catalogDocs = [
  { id: 'doc_1', filename: '安全云服务项.md', status: 'ready', file_type: 'md', file_size: 1100, category: '安全资料', version: 1, visibility: 'tenant', created_at: '2026-12-24 08:00:00', chunks_count: 6 },
  { id: 'doc_2', filename: '待解析.pdf', status: 'parsing', file_type: 'pdf', file_size: 2048, category: '', version: 1, visibility: 'tenant', created_at: '2026-12-24 08:10:00', chunks_count: 0 },
]

const detailPayload = {
  success: true,
  document: { ...catalogDocs[0] },
  markdown: '# 安全云服务项\n\n本文档梳理 7 类安全服务项。\n\n## 问题与来源\n\n资料来源为白皮书。',
  chunks_count: 6,
  overview: {
    generated_by: 'auto',
    headline: '一句话总览',
    sections: [{ title: '问题与来源', points: ['资料来源为白皮书。'] }],
  },
  citations: [
    { index: 1, chunk_id: 'chunk_1', paragraph: 5, title: '问题与来源', excerpt: '资料来源为白皮书。', similarity: 0.95 },
  ],
  versions: [{ id: 'ver_1', version: 1, filename: '安全云服务项.md', created_by: 'alice', created_at: '2026-12-24 08:00:00', markdown_length: 120 }],
}

function makeFetch(overrides: Record<string, any> = {}) {
  return vi.fn(async (url: string, init?: any) => {
    const u = String(url)
    for (const [key, value] of Object.entries(overrides)) {
      if (u.includes(key)) return typeof value === 'function' ? value(url, init) : value
    }
    if (u.includes('/storage/status')) return jsonResponse({ success: true, backend: 'local' })
    if (u.includes('/dashboard')) return jsonResponse({ success: true, metrics: { documents: 2, chunks: 6, ready_documents: 1, connectors: 0 } })
    if (u.includes('/documents/doc_1/text')) return jsonResponse({ success: true, markdown: detailPayload.markdown, chunks: [{ id: 'chunk_1', index: 0, title: '问题与来源', chunk_type: 'section', content: '资料来源为白皮书。' }] })
    if (u.includes('/documents/doc_1')) return jsonResponse(detailPayload)
    if (u.includes('/documents/doc_2')) return jsonResponse({ success: true, document: { ...catalogDocs[1] }, chunks_count: 0, overview: null, citations: [], versions: [] })
    if (u.endsWith('/api/knowledge-base/documents')) return jsonResponse({ success: true, documents: catalogDocs, count: 2 })
    return jsonResponse({ success: true })
  })
}

describe('KnowledgeBase 目录与文档详情', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
  })

  it('renders catalog tree grouped by category with counts and status hints', async () => {
    vi.stubGlobal('fetch', makeFetch())
    const wrapper = mount(KnowledgeBase, { global: { stubs: { AppNavbar: true } } })
    await flushPromises()
    expect(wrapper.find('.catalog-title').text()).toContain('知识库目录')
    expect(wrapper.find('.catalog-all em').text()).toBe('2')
    const folders = wrapper.findAll('.tree-folder')
    expect(folders.map(f => f.find('.tree-name').text())).toEqual(['安全资料', '未分类'])
    expect(folders[0].find('em').text()).toBe('1')
    // first three folders expanded by default: doc items visible
    expect(wrapper.findAll('.tree-doc')).toHaveLength(2)
    expect(wrapper.find('.status-dot.parsing').exists()).toBe(true)
    // query panel is no longer on the knowledge-base page
    expect(wrapper.text()).not.toContain('向知识库提问')
  })

  it('opens a document and shows header meta, AI overview and conclusion citations', async () => {
    vi.stubGlobal('fetch', makeFetch())
    const wrapper = mount(KnowledgeBase, { global: { stubs: { AppNavbar: true } } })
    await flushPromises()
    await wrapper.findAll('.tree-doc')[0].trigger('click')
    await flushPromises()
    expect(wrapper.find('.detail-title-text h1').text()).toBe('安全云服务项.md')
    const meta = wrapper.find('.detail-meta').text()
    expect(meta).toContain('6 个切片')
    expect(meta).toContain('v1')
    expect(meta).toContain('租户可见')
    expect(meta).toContain('安全资料')
    expect(wrapper.find('.ai-head').text()).toContain('AI 概览')
    expect(wrapper.find('.ai-head').text()).toContain('自动生成')
    expect(wrapper.find('.ai-head').text()).toContain('重新生成概览')
    expect(wrapper.find('.ai-headline').text()).toBe('一句话总览')
    expect(wrapper.findAll('.ai-sections h4').map(h => h.text())).toEqual(['问题与来源'])
    expect(wrapper.find('.sources-card h3').text()).toContain('共 1 条')
    const source = wrapper.find('.sources-list li').text()
    expect(source).toContain('#1')
    expect(source).toContain('第 5 段')
    expect(source).toContain('相似度 0.95')
    // action buttons present
    const actions = wrapper.findAll('.detail-actions button').map(b => b.text().trim())
    for (const label of ['预览', '文本', '下载', '在线编辑', '版本历史', '移动到分类']) {
      expect(actions).toContain(label)
    }
  })

  it('switches to text (chunks) and versions views', async () => {
    vi.stubGlobal('fetch', makeFetch())
    const wrapper = mount(KnowledgeBase, { global: { stubs: { AppNavbar: true } } })
    await flushPromises()
    await wrapper.findAll('.tree-doc')[0].trigger('click')
    await flushPromises()
    const btn = (label: string) => wrapper.findAll('.detail-actions button').find(b => b.text().trim() === label)!
    await btn('文本').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.chunk-card')).toHaveLength(1)
    expect(wrapper.find('.chunk-card').text()).toContain('资料来源为白皮书')
    await btn('版本历史').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.versions-table tbody tr')).toHaveLength(1)
    expect(wrapper.find('.versions-table').text()).toContain('v1')
  })

  it('uploads via identity headers and refreshes the catalog', async () => {
    const fetchMock = makeFetch({
      '/api/knowledge-base/documents': (url: string, init?: any) => {
        if (init?.method === 'POST') return jsonResponse({ success: true, document_id: 'doc_new', storage_backend: 'local', storage_uri: 'file:///x' }, true, 202)
        return jsonResponse({ success: true, documents: catalogDocs, count: 2 })
      },
    })
    vi.stubGlobal('fetch', fetchMock)
    const wrapper = mount(KnowledgeBase, { global: { stubs: { AppNavbar: true } } })
    await flushPromises()
    await wrapper.find('.catalog-head .link-btn').trigger('click')
    expect(wrapper.find('.upload-panel h2').text()).toBe('上传文档')
    const file = new File(['# hello'], 'new.md', { type: 'text/markdown' })
    const input = wrapper.find('input[type="file"]')
    Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
    await input.trigger('change')
    await wrapper.find('.form-grid input[list]').setValue('新分类')
    await wrapper.find('.panel-actions .primary').trigger('click')
    await flushPromises()
    const post = fetchMock.mock.calls.find(([url, init]) => String(url).endsWith('/api/knowledge-base/documents') && init?.method === 'POST')!
    expect(post).toBeTruthy()
    const body = post[1].body as FormData
    expect(body.get('visibility')).toBe('tenant')
    expect(body.get('category')).toBe('新分类')
    expect(post[1].headers['X-Tenant-Id']).toBe('default')
  })
})
