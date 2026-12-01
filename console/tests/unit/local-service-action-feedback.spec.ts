import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, shallowMount } from '@vue/test-utils'
import { systemApi } from '@/api/client'
import EnvPage from '@/pages/env/EnvPage.vue'
import { useAccountsStore } from '@/stores/accounts'
import { useEnvStore } from '@/stores/env'
import { useSessionStore } from '@/stores/session'
import { useSettingsStore } from '@/stores/settings'
import { createWinAgentRecovery, type RecoveryStatus, type ShellSnapshot } from '../../electron/main/winagent-recovery'

vi.mock('vue-router', () => ({ useRoute: () => ({ query: {} }), useRouter: () => ({ push: vi.fn() }) }))
vi.mock('ant-design-vue', () => ({ message: { success: vi.fn(), error: vi.fn(), info: vi.fn() }, Modal: { confirm: vi.fn() } }))

const online: RecoveryStatus = { service: 'online', session: 'online', api: 'online', code: 'OK' }
let wrapper: ReturnType<typeof shallowMount> | undefined

beforeEach(() => {
  setActivePinia(createPinia())
  vi.spyOn(useEnvStore(), 'loadAll').mockResolvedValue(undefined)
  vi.spyOn(useEnvStore(), 'loadSelftest').mockResolvedValue(undefined)
  vi.spyOn(useSettingsStore(), 'loadAll').mockResolvedValue(undefined)
  vi.spyOn(useAccountsStore(), 'loadFirst').mockResolvedValue(undefined)
  vi.spyOn(systemApi, 'health').mockResolvedValue({
    ok: true, agent: true, dockerd: true, winagent: { online: true, version: 'synthetic', user_agent: true },
  })
  vi.stubGlobal('fetch', vi.fn(() => { throw new Error('Unexpected HTTP request') }))
})

afterEach(() => { wrapper?.unmount(); vi.restoreAllMocks(); vi.unstubAllGlobals() })

function mountPage(status: () => Promise<RecoveryStatus>, start: () => Promise<unknown> = vi.fn()) {
  vi.stubGlobal('qt', {
    localService: { status, start },
    auth: { state: vi.fn().mockResolvedValue('ok'), refresh: vi.fn().mockResolvedValue(true) },
  })
  wrapper = shallowMount(EnvPage, {
    global: {
      renderStubDefaultSlot: true,
      stubs: {
        'a-button': { props: ['disabled', 'loading'], template: '<button :disabled="disabled"><slot /></button>' },
        'a-alert': true,
        'a-empty': true,
      },
    },
  })
  return wrapper.get('#winagent')
}

it('shows progress and an outcome for a manual check while automatic observations stay quiet', async () => {
  const status = vi.fn().mockResolvedValue(online)
  const card = mountPage(status)
  await useSessionStore().pingAgent()
  await flushPromises()
  expect(card.find('[role="status"]').exists()).toBe(false)

  let finish!: (value: RecoveryStatus) => void
  status.mockReturnValueOnce(new Promise<RecoveryStatus>((resolve) => { finish = resolve }))
  const button = card.get('[data-testid="qt-local-service-refresh"]')
  await button.trigger('click')
  expect(card.get('[role="status"]').text()).toMatch(/正在.*检查|正在.*查询/)
  expect(button.attributes('disabled')).toBeDefined()
  finish(online)
  await flushPromises()
  expect(card.get('[role="status"]').text()).toMatch(/检查完成|已完成.*检查/)
  expect(card.text()).toContain('采集 API · 在线')

  status.mockRejectedValueOnce(new Error('synthetic IPC failure'))
  await button.trigger('click')
  await flushPromises()
  expect(card.get('[role="status"]').text()).toMatch(/(?:检查|查询).*失败|无法.*确认/)
  expect(button.attributes('disabled')).toBeUndefined()
})

it('keeps the already-online result visible and directs WeChat read recovery to the account page', async () => {
  const snapshot: ShellSnapshot = { service: 'online', session: 'online', code: 'OK', identityVerified: true }
  const recovery = createWinAgentRecovery({
    platform: 'win32',
    run: async action => action === 'start' ? { ...snapshot, code: 'ALREADY_RUNNING' } : snapshot,
    probeWinAgent: async () => true,
    probeAgent: async () => true,
    refresh: async () => undefined,
    delay: async () => undefined,
  })
  const card = mountPage(recovery.status, recovery.start)
  const session = useSessionStore()
  await session.pingAgent()
  await flushPromises()

  await card.get('[data-testid="qt-env-start-winagent"]').trigger('click')
  await flushPromises()
  await session.pingAgent()
  await flushPromises()

  expect(card.get('[role="status"]').text()).toMatch(/已在线|已在运行/)
  expect(card.text()).toMatch(/微信.{0,35}账号详情|账号详情.{0,35}微信/)
})
