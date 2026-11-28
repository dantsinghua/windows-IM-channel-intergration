import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { reactive } from 'vue'
import { Switch } from 'ant-design-vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import AcctDetailPage from '@/pages/acct/AcctDetailPage.vue'
import { useAccountsStore } from '@/stores/accounts'
import { useResourcesStore } from '@/stores/resources'

const routing = vi.hoisted(() => ({ route: { params: { id: 'wx01' } } }))
vi.mock('vue-router', async (original) => ({
  ...await original<typeof import('vue-router')>(),
  useRoute: () => routing.route,
  useRouter: () => ({ push: vi.fn() }),
}))

const fetchMock = vi.fn<typeof fetch>()
const url = (id: string) => `/api/v1/accounts/${id}/wechat-uplink`
const card = '[data-testid="wechat-uplink"]'
const toggle = '[role="switch"]'
let page: VueWrapper

function confirmed(account_id: string, enabled: unknown): Response {
  return new Response(JSON.stringify({ ok: true, account_id, enabled }))
}

function show() {
  page = mount(AcctDetailPage, {
    global: {
      components: { ASwitch: Switch },
      stubs: {
        'a-button': { template: '<button><slot /></button>' },
        'a-popconfirm': true, 'a-modal': true, 'a-input': true, 'a-checkbox': true,
        'a-skeleton': true, 'a-result': true, StateDot: true, PromptCard: true,
        AccountScreen: true, AccountSessionResetStatus: true,
      },
    },
  })
}

beforeEach(() => {
  routing.route = reactive({ params: { id: 'wx01' } })
  setActivePinia(createPinia())
  for (const [id, channel] of [['wx01', 'wechat'], ['wx02', 'wechat'], ['qq01', 'qq'], ['qd01', 'qidian']] as const) {
    useAccountsStore().upsert({
      id, channel, host: channel === 'wechat' ? 'windows' : 'wsl', label: id, state: 'running',
      state_code: '', state_reason: '', error_since_ms: null, enabled: true, auto_recover: false,
      deleted_ms: null, runtime: {}, capabilities: [], quota_mb: 512,
    })
  }
  vi.spyOn(useResourcesStore(), 'loadMetrics').mockResolvedValue()
  fetchMock.mockReset().mockRejectedValue(new Error('Unexpected synthetic HTTP call'))
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  page?.unmount()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('微信账号详情的消息上行开关', () => {
  it('读取中、读取失败和非布尔返回均不能产生可操作的开关', async () => {
    let fail!: (error: Error) => void
    fetchMock.mockImplementationOnce(() => new Promise((_resolve, reject) => { fail = reject }))
      .mockResolvedValueOnce(confirmed('wx01', 'false'))
    show()
    await flushPromises()
    expect(page.get(card).text()).toContain('正在读取')
    expect(page.find(toggle).exists()).toBe(false)
    fail(new Error('synthetic disconnect'))
    await flushPromises()
    expect(page.get(card).text()).toContain('状态未知')
    expect(page.get('[role="alert"]').text()).toContain('读取')
    await page.get(card).get('button').trigger('click')
    await flushPromises()
    expect(page.find(toggle).exists()).toBe(false)
    expect(page.get(card).text()).toContain('状态未知')
    expect(fetchMock.mock.calls.map(([, init]) => init?.method)).toEqual(['GET', 'GET'])
  })

  it('关闭时只向当前微信账号提交一次布尔 PUT，确认后显示关闭', async () => {
    fetchMock.mockResolvedValueOnce(confirmed('wx01', true)).mockResolvedValueOnce(confirmed('wx01', false))
    show()
    await flushPromises()
    expect(page.get(toggle).attributes('aria-checked')).toBe('true')
    await page.get(toggle).trigger('click')
    await flushPromises()
    expect(page.get(toggle).attributes('aria-checked')).toBe('false')
    expect(fetchMock.mock.calls.map(([path, init]) => [path, init?.method])).toEqual([
      [url('wx01'), 'GET'], [url('wx01'), 'PUT'],
    ])
    expect(JSON.parse(String(fetchMock.mock.calls[1]![1]?.body))).toEqual({ enabled: false })
    expect(useAccountsStore().byId.wx01?.state).toBe('running')
  })

  it('保存回包丢失时保留上次确认值并锁定，重新读取后才显示已关闭', async () => {
    fetchMock.mockResolvedValueOnce(confirmed('wx01', true)).mockRejectedValueOnce(new Error('lost after commit'))
      .mockResolvedValueOnce(confirmed('wx01', false))
    show()
    await flushPromises()
    await page.get(toggle).trigger('click')
    await flushPromises()
    expect(page.get('[role="alert"]').text()).toMatch(/待核实|重新读取/)
    expect(page.get(toggle).attributes('aria-checked')).toBe('true')
    expect((page.get(toggle).element as HTMLButtonElement).disabled).toBe(true)
    await page.get(card).findAll('button').find(button => button.text().includes('重新读取'))!.trigger('click')
    await flushPromises()
    expect(page.get(toggle).attributes('aria-checked')).toBe('false')
    expect(page.find('[role="alert"]').exists()).toBe(false)
    expect(fetchMock.mock.calls.map(([, init]) => init?.method)).toEqual(['GET', 'PUT', 'GET'])
  })

  it('切换微信账号后只显示新账号状态，迟到的旧账号请求不能覆盖', async () => {
    let finish!: (response: Response) => void
    fetchMock.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
      .mockResolvedValueOnce(confirmed('wx02', false))
    show()
    await flushPromises()
    routing.route.params.id = 'wx02'
    await flushPromises()
    expect(page.get(toggle).attributes('aria-checked')).toBe('false')
    finish(confirmed('wx01', true))
    await flushPromises()
    expect(page.get(toggle).attributes('aria-checked')).toBe('false')
    expect(fetchMock.mock.calls.map(([path]) => path)).toEqual([url('wx01'), url('wx02')])
    for (const id of ['qq01', 'qd01']) {
      routing.route.params.id = id
      await flushPromises()
      expect(page.find(card).exists()).toBe(false)
    }
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })
})
