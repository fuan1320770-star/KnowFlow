// Evaluate dashboard page tests: the knowledge-base Q&A panel lives here.
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import EvaluationDashboard from '../../src/views/EvaluationDashboard.vue'

const jsonResponse = (data: any, ok = true) => ({ ok, status: ok ? 200 : 500, json: async () => data })

describe('EvaluationDashboard 向知识库提问', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
  })

  it('mounts with identity inputs, retrieval options and question box', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (String(url).includes('/evaluations/latest')) return jsonResponse({ success: true, report: null })
      if (String(url).includes('/evaluations/history')) return jsonResponse({ success: true, reports: [] })
      return jsonResponse({})
    }))
    const wrapper = mount(EvaluationDashboard, { global: { stubs: { AppNavbar: true } } })
    await flushPromises()
    expect(wrapper.find('.ask-panel h2').text()).toBe('向知识库提问')
    expect(wrapper.findAll('.identity input')).toHaveLength(4)
    expect(wrapper.findAll('.retrieval-options input[type="checkbox"]')).toHaveLength(5)
    expect(wrapper.find('.ask-input').exists()).toBe(true)
    expect(wrapper.find('.ask-actions .primary').attributes('disabled')).toBeDefined()
  })

  it('posts query with identity headers and renders answer + citations', async () => {
    const fetchMock = vi.fn(async (url: string, init?: any) => {
      if (String(url).includes('/evaluations/latest')) return jsonResponse({ success: true, report: null })
      if (String(url).includes('/evaluations/history')) return jsonResponse({ success: true, reports: [] })
      if (String(url).includes('/api/knowledge-base/query')) return jsonResponse({
        success: true,
        answer: '安全云服务覆盖 7 类服务项。',
        citations: [
          { document_name: '安全资料.md', citation_chunk_id: 'chunk_1', content: '终端安全与网络边界防护。', citation_type: 'text', bm25_score: 1.2, vector_score: 0.7, rrf_score: 0.04, rerank_score: 0 },
          { document_name: '其他.md', citation_chunk_id: 'chunk_2', content: '漏洞管理。', citation_type: 'text', bm25_score: 0.5, vector_score: 0.3, rrf_score: 0.02, rerank_score: 0 },
        ],
      })
      return jsonResponse({})
    })
    vi.stubGlobal('fetch', fetchMock)
    const wrapper = mount(EvaluationDashboard, { global: { stubs: { AppNavbar: true } } })
    await flushPromises()

    const inputs = wrapper.findAll('.identity input')
    await inputs[0].setValue('tenant_a')
    await inputs[1].setValue('alice')
    await inputs[2].setValue('security')
    await inputs[3].setValue('team-x')
    await wrapper.find('.ask-input').setValue('安全云服务有哪些？')
    expect(wrapper.find('.ask-actions .primary').attributes('disabled')).toBeUndefined()
    await wrapper.find('.ask-actions .primary').trigger('click')
    await flushPromises()

    const queryCall = fetchMock.mock.calls.find(([url]) => String(url).includes('/api/knowledge-base/query'))!
    expect(queryCall).toBeTruthy()
    const init = queryCall[1]
    expect(init.method).toBe('POST')
    expect(init.headers['X-Tenant-Id']).toBe('tenant_a')
    expect(init.headers['X-User-Id']).toBe('alice')
    expect(init.headers['X-Role-Ids']).toBe('security')
    expect(init.headers['X-Group-Ids']).toBe('team-x')
    const body = JSON.parse(init.body)
    expect(body.query).toBe('安全云服务有哪些？')
    expect(body.options).toMatchObject({ rewrite: true, hyde: false, multimodal: false, rerank: false, generate_answer: false })

    expect(wrapper.find('.answer p').text()).toContain('安全云服务覆盖 7 类服务项')
    const citations = wrapper.findAll('.citations article')
    expect(citations).toHaveLength(2)
    expect(citations[0].text()).toContain('#1 安全资料.md')
    expect(citations[0].text()).toContain('BM25 1.200')
    expect(wrapper.find('.citations h3').text()).toContain('2')
  })
})
