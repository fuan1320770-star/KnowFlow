// WorkflowWorkbench view tests: template hint with steps, quality check panel, draft panel and revise flow.
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import WorkflowWorkbench from '@/views/WorkflowWorkbench.vue'

const jsonResponse = (data: any, ok = true, status = ok ? 200 : 500) => ({ ok, status, json: async () => data })

const templates = [
  {
    id: 'knowledge_qa',
    name: 'Knowledge Q&A',
    display_name: '知识问答',
    description: '基于授权资料直接回答业务问题，输出结论与可追溯的依据。',
    steps: ['intake', 'retrieve', 'answer', 'human_review'],
    generation_step: 'answer',
    review_required: true,
  },
  {
    id: 'solution_proposal',
    name: 'Solution Proposal',
    display_name: '方案提案',
    description: '把客户或业务请求整理成一份待审核的方案提案。',
    steps: ['intake', 'retrieve', 'draft', 'quality_check', 'human_review'],
    generation_step: 'draft',
    review_required: true,
  },
  {
    id: 'document_review',
    name: 'Document Review',
    display_name: '文档审查',
    description: '对审查对象做合规与质量审查，记录发现的问题、风险与修改建议。',
    steps: ['intake', 'retrieve', 'analyze', 'quality_check', 'human_review'],
    generation_step: 'analyze',
    review_required: true,
  },
]

const solutionRun = {
  id: 'wf_abc123',
  template_id: 'solution_proposal',
  template_name: 'Solution Proposal',
  name: 'Q3 CRM 方案',
  status: 'pending_review',
  current_step: 'human_review',
  progress: 80,
  steps: [
    { name: 'intake', status: 'completed' },
    { name: 'retrieve', status: 'completed' },
    { name: 'draft', status: 'completed' },
    { name: 'quality_check', status: 'completed' },
    { name: 'human_review', status: 'pending' },
  ],
  input: {
    topic: 'Q3 CRM 方案',
    draft: '## 背景与需求\n客户需要 CRM [d1:c1]',
    quality_check: {
      template_id: 'solution_proposal',
      status: 'needs_revision',
      skipped: false,
      checks: [
        { name: 'required_sections', passed: false, detail: '缺少必需章节：方案设计' },
        { name: 'citations', passed: true, detail: '引用标记 1 处' },
        { name: 'length', passed: true, detail: '正文 80 字符（至少 60）' },
      ],
      issues: ['required_sections：缺少必需章节：方案设计'],
      issue_count: 1,
    },
  },
}

const qaRun = {
  id: 'wf_qa999',
  template_id: 'knowledge_qa',
  template_name: 'Knowledge Q&A',
  name: '报销流程问答',
  status: 'completed',
  current_step: 'completed',
  progress: 100,
  steps: [
    { name: 'intake', status: 'completed' },
    { name: 'retrieve', status: 'completed' },
    { name: 'answer', status: 'completed' },
    { name: 'human_review', status: 'completed' },
  ],
  input: { topic: '差旅报销流程', draft: '## 结论\n7 日内提交 [d1:c1]' },
}

function makeFetch(overrides: Record<string, any> = {}) {
  let runs = [solutionRun, qaRun]
  const fetchMock = vi.fn(async (url: string, init?: any) => {
    const u = String(url)
    for (const [key, value] of Object.entries(overrides)) {
      if (u.includes(key)) return typeof value === 'function' ? value(url, init) : value
    }
    if (u.endsWith('/api/workflows/templates')) return jsonResponse({ success: true, templates })
    if (u.endsWith('/api/workflows/runs') && init?.method === 'POST') {
      const body = JSON.parse(String(init.body))
      const created = { ...solutionRun, id: 'wf_new', status: 'queued', progress: 0, input: { topic: body.input.topic }, steps: solutionRun.steps.map(s => ({ ...s, status: 'pending' })) }
      runs = [created, ...runs]
      return jsonResponse({ success: true, run: created }, true, 201)
    }
    if (u.endsWith('/api/workflows/runs')) return jsonResponse({ success: true, runs })
    if (u.includes('/approval')) {
      const body = JSON.parse(String(init.body))
      const idx = runs.findIndex(r => u.includes(r.id))
      runs[idx] = { ...runs[idx], status: body.action === 'reject' ? 'rejected' : body.action === 'revise' ? 'running' : 'completed', current_step: body.action === 'revise' ? 'draft' : 'human_review' }
      return jsonResponse({ success: true, run: runs[idx] }, true, actionStatus[body.action] || 200)
    }
    return jsonResponse({ success: true })
  })
  return { fetchMock, getRuns: () => runs }
}

const actionStatus: Record<string, number> = {}

describe('WorkflowWorkbench 按模板执行展示', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
  })

  it('renders template hint with description and localized step chain, and run cards with steps and quality check', async () => {
    const { fetchMock } = makeFetch()
    vi.stubGlobal('fetch', fetchMock)
    const wrapper = mount(WorkflowWorkbench, { global: { stubs: { AppNavbar: true, RouterLink: { template: '<a><slot /></a>' } } } })
    await flushPromises()
    // 默认选中方案提案
    const select = wrapper.find('select[aria-label="流程模板"]')
    expect((select.element as HTMLSelectElement).value).toBe('solution_proposal')
    const options = wrapper.findAll('select[aria-label="流程模板"] option').map(o => o.text())
    expect(options).toEqual(['知识问答（Knowledge Q&A）', '方案提案（Solution Proposal）', '文档审查（Document Review）'])
    const hint = wrapper.find('.template-hint').text()
    expect(hint).toContain('把客户或业务请求整理成一份待审核的方案提案')
    expect(wrapper.findAll('.hint-steps b').map(b => b.text())).toEqual(['受理', '检索', '起草', '质量检查', '人工审核'])

    const cards = wrapper.findAll('.run-card')
    expect(cards).toHaveLength(2)
    const first = cards[0]
    expect(first.find('.run-top p').text()).toContain('Solution Proposal · solution_proposal · wf_abc123')
    expect(first.findAll('.steps span').map(s => s.text())).toEqual(['受理', '检索', '起草', '质量检查', '人工审核'])
    const qualityStep = first.findAll('.steps span').find(s => s.text() === '质量检查')!
    expect(qualityStep.classes()).toContain('completed')
    // 质量检查面板
    const panel = first.find('.quality-panel')
    expect(panel.exists()).toBe(true)
    expect(panel.classes()).toContain('needs_revision')
    expect(panel.find('.quality-status').text()).toBe('需要修订')
    expect(panel.findAll('.quality-checks li').map(li => li.classes().includes('failed') ? 'fail' : 'pass')).toEqual(['fail', 'pass', 'pass'])
    expect(panel.find('.quality-checks li').text()).toContain('缺少必需章节：方案设计')
    expect(panel.find('.quality-issues').text()).toContain('required_sections：缺少必需章节：方案设计')
    // 草稿默认收起，点击查看
    expect(first.find('.draft-content').exists()).toBe(false)
    await first.find('.draft-toggle').trigger('click')
    expect(first.find('.draft-content').text()).toContain('## 背景与需求')
    // 知识问答运行没有质量检查面板
    expect(cards[1].find('.quality-panel').exists()).toBe(false)
    expect(cards[1].find('.status').text()).toBe('已完成')
  })

  it('switching template updates the hint; starting a workflow posts template_id and shows quality check hidden', async () => {
    const { fetchMock, getRuns } = makeFetch()
    vi.stubGlobal('fetch', fetchMock)
    const wrapper = mount(WorkflowWorkbench, { global: { stubs: { AppNavbar: true, RouterLink: { template: '<a><slot /></a>' } } } })
    await flushPromises()
    await wrapper.find('select[aria-label="流程模板"]').setValue('document_review')
    expect(wrapper.find('.template-hint').text()).toContain('对审查对象做合规与质量审查')
    expect(wrapper.findAll('.hint-steps b').map(b => b.text())).toEqual(['受理', '检索', '审查分析', '质量检查', '人工审核'])
    await wrapper.find('textarea').setValue('审查这份合同')
    await wrapper.find('button.primary').trigger('click')
    await flushPromises()
    const post = fetchMock.mock.calls.find(([url, init]) => String(url).endsWith('/api/workflows/runs') && init?.method === 'POST')!
    expect(JSON.parse(String(post[1].body))).toEqual({ template_id: 'document_review', name: '', input: { topic: '审查这份合同' } })
    expect(wrapper.find('.notice').text()).toContain('文档审查')
    expect(getRuns()[0].id).toBe('wf_new')
  })

  it('revise prompts for comment and sends it to the approval endpoint', async () => {
    const { fetchMock } = makeFetch()
    vi.stubGlobal('fetch', fetchMock)
    const promptMock = vi.fn(() => '请补充方案设计与风险')
    vi.stubGlobal('prompt', promptMock)
    const wrapper = mount(WorkflowWorkbench, { global: { stubs: { AppNavbar: true, RouterLink: { template: '<a><slot /></a>' } } } })
    await flushPromises()
    const buttons = wrapper.findAll('.run-card .actions button')
    const revise = buttons.find(b => b.text() === '返工')!
    await revise.trigger('click')
    await flushPromises()
    expect(promptMock).toHaveBeenCalled()
    const call = fetchMock.mock.calls.find(([url]) => String(url).includes('/approval'))!
    expect(String(call[0])).toContain('/api/workflows/runs/wf_abc123/approval')
    expect(JSON.parse(String(call[1].body))).toEqual({ action: 'revise', comment: '请补充方案设计与风险' })
  })
})
