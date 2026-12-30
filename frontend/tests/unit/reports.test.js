import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import ReportsView from '../../src/views/ReportsView.vue'
import BatchReportView from '../../src/views/BatchReportView.vue'

const reply = (body, status = 200) => ({ ok: status < 400, status, json: async () => body })
const job = (over = {}) => ({
  job_id: 'j1', name: 'panel.vcf', status: 'done', progress: 1, input_count: 159322,
  created_at: 1787000000, error_message: null, has_result: true, ...over,
})
const RESULT = { total: 5, high_priority_count: 1, unresolved_count: 0, unresolved_rsids: [], gene_summary: [],
  leaderboard: [{ rsid: 'rs429358', chrom: 'chr19', pos: 1, alt: 'C', priority: 80, maf: null }] }

let wrapper, router
async function open(view, url, answer) {
  const fetchMock = vi.fn(async (u) => answer(u))
  vi.stubGlobal('fetch', fetchMock)
  router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/my-reports', name: 'my-reports', component: ReportsView },
    { path: '/batch-report', name: 'batch-report', component: BatchReportView },
  ] })
  await router.push(url)
  wrapper = mount(view, { global: { plugins: [router, createPinia()] } })
  await flushPromises()
  return fetchMock
}

beforeEach(() => vi.useFakeTimers())
afterEach(() => {
  wrapper.unmount()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('ReportsView', () => {
  const list = (...jobs) => open(ReportsView, '/my-reports', () => reply({ jobs }))
  const links = () => wrapper.findAll('td a').map(a => a.attributes('href'))

  it('links to the report and its CSV', async () => {
    await list(job())
    expect(wrapper.text()).toContain('panel.vcf')
    expect(links()).toEqual(['/api/v2/batch/j1/export.csv', '/batch-report?job=j1'])
  })

  it('offers nothing to open for failed jobs and deleted results', async () => {
    await list(job({ status: 'error', has_result: false, error_message: 'it broke' }), job({ job_id: 'j2', has_result: false }))
    expect(links()).toEqual([])
    expect(wrapper.text()).toContain('it broke')
    expect(wrapper.text()).toContain('File deleted')
  })

  it('says so when there are no reports', async () => {
    await list()
    expect(wrapper.text()).toContain('No reports yet')
  })

  it('refreshes while a job runs, then stops', async () => {
    let calls = 0
    const mock = await open(ReportsView, '/my-reports', () =>
      reply({ jobs: [++calls === 1 ? job({ status: 'running', progress: 0.3, has_result: false }) : job()] }))
    expect(wrapper.text()).toContain('Running (30%)')
    await vi.advanceTimersByTimeAsync(3000)
    expect(wrapper.text()).toContain('Done')
    await vi.advanceTimersByTimeAsync(30000)
    expect(mock).toHaveBeenCalledTimes(2)
  })

  it('shows a load error', async () => {
    await open(ReportsView, '/my-reports', () => reply({}, 500))
    expect(wrapper.text()).toContain('Could not load your reports')
  })
})

describe('BatchReportView with ?job=', () => {
  const url = '/batch-report?job=j1'

  it('opens a finished report, asking only for the summary', async () => {
    const mock = await open(BatchReportView, url, (u) => reply(u.endsWith('/status') ? job() : RESULT))
    expect(mock.mock.calls.map(c => c[0])).toEqual(['/api/v2/batch/j1/status', '/api/v2/batch/j1/result?summary=1'])
    expect(wrapper.text()).toContain('rs429358')
  })

  it('goes back to the empty form when the job leaves the address', async () => {
    await open(BatchReportView, url, (u) => reply(u.endsWith('/status') ? job() : RESULT))
    await router.push('/batch-report')
    await flushPromises()
    expect(wrapper.text()).toContain('Drop a VCF file here')
  })

  it('follows a job that is still running', async () => {
    let calls = 0
    await open(BatchReportView, url, (u) => reply(
      u.endsWith('/status') ? job(++calls === 1 ? { status: 'running', stage: 'Joining', progress: 0.3 } : {}) : RESULT))
    expect(wrapper.text()).toContain('Joining (30%)')
    await vi.advanceTimersByTimeAsync(1500)
    expect(wrapper.text()).toContain('rs429358')
  })

  it('shows why a job failed and lets you start again', async () => {
    await open(BatchReportView, url, () => reply(job({ status: 'error', error_message: 'it broke' })))
    expect(wrapper.text()).toContain('it broke')
    await wrapper.findAll('button').find(b => b.text() === 'New Analysis').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({})
    expect(wrapper.text()).toContain('Drop a VCF file here')
  })

  it.each([
    ['someone else\'s job', () => reply({ error: 'Job not found' }, 404), 'belongs to another account'],
    ['a deleted result', (u) => u.endsWith('/status') ? reply(job()) : reply({ error: 'file has been deleted' }, 410), 'file has been deleted'],
  ])('explains %s', async (_, answer, message) => {
    await open(BatchReportView, url, answer)
    expect(wrapper.text()).toContain(message)
  })
})
