import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, disposePinia, setActivePinia, type Pinia } from 'pinia'
import { flushPromises, shallowMount, type VueWrapper } from '@vue/test-utils'
import { Blob as NodeBlob } from 'node:buffer'
import { type Message, type Job } from '@/api/types'
import { jobsApi, messagesApi } from '@/api/client'
import MsgPage from '@/pages/msg/MsgPage.vue'
import EnvPage from '@/pages/env/EnvPage.vue'
import JobProgress from '@/components/JobProgress.vue'
import ProbeTable from '@/components/ProbeTable.vue'
import { useAccountsStore } from '@/stores/accounts'
import { useEnvStore } from '@/stores/env'
import { useEventsStore } from '@/stores/events'
import { useJobsStore } from '@/stores/jobs'
import { useMessagesStore } from '@/stores/messages'

vi.mock('vue-router', () => ({ useRoute: () => ({ query: {} }), useRouter: () => ({ push: vi.fn() }) }))
vi.mock('ant-design-vue', () => ({ message: { error: vi.fn(), success: vi.fn(), info: vi.fn() }, Modal: { confirm: vi.fn() } }))

let pinia: Pinia
const mounted = new Set<VueWrapper>()
const button = { props: ['disabled'], template: '<button :disabled="disabled"><slot /></button>' }

beforeEach(() => {
  pinia = createPinia()
  setActivePinia(pinia)
  vi.spyOn(useAccountsStore(), 'load').mockResolvedValue()
  vi.spyOn(useAccountsStore(), 'loadFirst').mockResolvedValue()
  vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('Unexpected network request') }))
})

afterEach(() => {
  for (const wrapper of mounted) wrapper.unmount()
  mounted.clear()
  useEventsStore().stop()
  disposePinia(pinia)
  localStorage.clear()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

function mountMessages() {
  const wrapper = shallowMount(MsgPage, { global: { stubs: { 'a-button': button } } })
  mounted.add(wrapper)
  return wrapper
}

function setupExport() {
  const store = useMessagesStore()
  vi.spyOn(store, 'search').mockResolvedValue()
  vi.spyOn(store, 'loadSessions').mockResolvedValue()
  const start = vi.spyOn(messagesApi, 'export').mockResolvedValue({ job_id: 'export-one' })
  vi.spyOn(jobsApi, 'get').mockResolvedValue({ job_id: 'export-one', kind: 'export', state: 'running', progress: 0 })
  const save = vi.fn().mockResolvedValueOnce({ saved: false }).mockResolvedValue({ saved: true })
  vi.stubGlobal('qt', { files: { saveAs: save } })
  const job: Job = { job_id: 'export-one', kind: 'export', state: 'succeeded', progress: 100,
    result: { download_url: 'https://legacy.invalid/ignored' } }
  return { store, start, save, job }
}

describe('F-13 导出文件真实字节', () => {
  it('取同源作业文件，取消后离页再回来仍能保存原制品', async () => {
    const { store, start, save, job } = setupExport()
    const csv = 'sender,text\nfixture,synthetic\n'
    const get = vi.fn(async () => {
      const response = new Response(csv, { headers: { 'Content-Type': 'text/csv' } })
      // jsdom supplies a Blob without arrayBuffer; Electron uses the real API.
      Object.defineProperty(response, 'blob', { value: async () => new NodeBlob([csv]) })
      return response
    })
    vi.stubGlobal('fetch', get)
    function expectCsvSave() {
      const [name, mime, bytes] = save.mock.lastCall!
      expect(name).toMatch(/\.csv$/)
      expect(mime).toBe('text/csv')
      expect(bytes).toBeInstanceOf(Uint8Array)
      expect(Array.from(bytes)).toEqual(Array.from(new TextEncoder().encode(csv)))
    }
    store.filter.account_id = 'wx-a'
    store.filter.since = '2026-12-01T08:00:00Z'
    store.filter.until = '2026-12-01T09:00:00Z'
    store.selectedSessionId = 'wx-a:peer'

    const first = mountMessages()
    await first.get('[data-testid="qt-msg-export"]').trigger('click')
    await flushPromises()
    expect(start).toHaveBeenCalledWith({ fmt: 'csv', with_media: 'none', filter: {
      ...store.filter, session_id: 'wx-a:peer',
    } })
    useJobsStore().put(job)
    first.getComponent(JobProgress).vm.$emit('done', job)
    await flushPromises()
    expect(get).toHaveBeenCalledWith(expect.stringMatching(/\/api\/v1\/exports\/export-one\/file$/),
      expect.objectContaining({ method: 'GET' }))
    await vi.waitFor(() => expect(save).toHaveBeenCalledTimes(1))
    expectCsvSave()
    first.unmount()
    mounted.delete(first)

    const next = mountMessages()
    await flushPromises()
    const saveAgain = next.findAll('button').find(w => w.text() === '保存导出文件')
    expect(saveAgain).toBeDefined()
    await saveAgain!.trigger('click')
    await vi.waitFor(() => expect(save).toHaveBeenCalledTimes(2))
    expectCsvSave()
    expect(store.exportJobId).toBeNull()
  })

  it('其他作业的事件和未获授权的文件不会调用保存桥', async () => {
    const { store, save, job } = setupExport()
    const get = vi.fn(async () => new Response(JSON.stringify({ ok: false, code: 'FORBIDDEN' }),
      { status: 403, headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', get)
    const page = mountMessages()
    await page.get('[data-testid="qt-msg-export"]').trigger('click')
    await flushPromises()
    const progress = page.getComponent(JobProgress)
    progress.vm.$emit('done', { ...job, job_id: 'unrelated' })
    await flushPromises()
    expect(get).not.toHaveBeenCalled()
    useJobsStore().put(job)
    progress.vm.$emit('done', job)
    await flushPromises()
    expect(get).toHaveBeenCalledTimes(1)
    expect(save).not.toHaveBeenCalled()
    expect(store.exportJobId).toBe(job.job_id)
  })
})

it('F-14 环境页按服务端配置探测，单项重跑只发该行的目标', async () => {
  const env = useEnvStore()
  vi.spyOn(env, 'loadAll').mockResolvedValue()
  vi.spyOn(env, 'loadSelftest').mockResolvedValue()
  localStorage.setItem('qtrade.ossbox', JSON.stringify({ url: 'https://stale.invalid' }))
  const run = vi.fn()
    .mockImplementationOnce(() => [{ target: null, side: 'wsl', status: 'NO_TARGET', detail: '当前未配置' }])
    .mockImplementationOnce(() => [{ target: 'server-owned', side: 'wsl', status: 'OK', detail: '配置已切换' }])
    .mockImplementationOnce(() => [{ target: 'server-owned', side: 'wsl', status: 'OK', detail: '目标重跑已完成' }])
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
    expect(url).toMatch(/\/api\/v1\/system\/probe$/)
    expect(init.method).toBe('POST')
    return new Response(JSON.stringify({ ok: true, data: { run_id: 'fixture', results: run(JSON.parse(String(init.body))) } }),
      { headers: { 'Content-Type': 'application/json' } })
  }))
  const page = shallowMount(EnvPage, { global: { stubs: { 'a-button': button }, renderStubDefaultSlot: true } })
  mounted.add(page)
  for (const detail of ['当前未配置', '配置已切换']) {
    await page.get('[data-testid="qt-env-probe-run"]').trigger('click')
    await flushPromises()
    expect(page.getComponent(ProbeTable).props('rows')).toEqual([expect.objectContaining({ detail })])
  }
  expect(run.mock.calls.slice(0, 2)).toEqual([[{ trigger: 'manual' }], [{ trigger: 'manual' }]])
  const table = page.getComponent(ProbeTable)
  table.vm.$emit('rerun', table.props('rows')[0].target)
  await flushPromises()
  expect(run).toHaveBeenLastCalledWith({ trigger: 'manual', targets: ['server-owned'] })
})

it('F-19 离页暂停消息，保留跨账号事件，返回后只加载当前账号', async () => {
  class SyntheticSocket {
    static current: SyntheticSocket
    onopen: (() => void) | null = null
    onmessage: ((frame: { data: string }) => void) | null = null
    send = vi.fn()
    close() {}
    constructor() { SyntheticSocket.current = this }
  }
  vi.stubGlobal('WebSocket', SyntheticSocket)
  const events = useEventsStore()
  const store = useMessagesStore()
  const accountState = vi.fn()
  events.on('account_state', accountState)
  events.start()
  const wire = SyntheticSocket.current
  wire.onopen?.()
  const wanted = () => JSON.parse(wire.send.mock.lastCall![0]).subscribe
  const at = '2026-12-01T08:30:00Z'
  function msg(id: string, account_id: string): Message {
    return { id, account_id, channel: 'wechat', session: { id: account_id + ':peer', name: 'Fixture', kind: 'private' },
      dir: 'in', type: 'text', state: 'DELIVERED', text: id, text_len: id.length, media: [],
      sender: { id: 'peer', name: 'Fixture' }, self: false, ts: at, received_at: at, source: 'chatlog', revoked: false }
  }
  function frame(seq: number, event: 'message' | 'account_state', account_id: string, payload: unknown) {
    wire.onmessage?.({ data: JSON.stringify({ seq, event, account_id, ts: at, payload }) })
  }
  expect(wanted().events).not.toContain('message')
  expect(wanted().accounts).toEqual(['*'])
  store.filter.account_id = 'wx-a'
  const leave = store.bindEvents()
  expect(wanted().events).toContain('message')
  frame(1, 'message', 'wx-a', msg('first', 'wx-a'))
  expect(store.items.map(m => m.id)).toEqual(['first'])
  leave()
  expect(wanted().events).not.toContain('message')
  expect(wanted().accounts).toEqual(['*'])
  for (let i = 2; i < 520; i++) frame(i, 'message', 'wx-a', msg(`old-${i}`, 'wx-a'))
  expect(store.items).toEqual([])
  frame(520, 'account_state', 'wx-b', { state: 'running' })
  expect(accountState).toHaveBeenCalledWith(expect.objectContaining({ account_id: 'wx-b' }))
  store.filter.account_id = 'wx-b'
  store.bindEvents()
  const list = vi.spyOn(messagesApi, 'list').mockResolvedValue({ items: [msg('fresh', 'wx-b')], nextCursor: null })
  await store.search(true)
  frame(521, 'message', 'wx-a', msg('late', 'wx-a'))
  expect(list.mock.calls[0][0]).toMatchObject({ account_id: 'wx-b' })
  expect(store.items.map(m => m.id)).toEqual(['fresh'])
})
