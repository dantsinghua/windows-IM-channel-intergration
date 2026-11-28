import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { shallowMount, flushPromises, type VueWrapper } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import OssboxConfig from '@/pages/mail/OssboxConfig.vue'
import * as http from '@/api/http'
import { normalizeInstitutionReporting } from '@/api/institution-reporting'

const pages: VueWrapper[] = []
let response: any
const buttons = { props: ['disabled'], template: '<button :disabled="disabled"><slot /></button>' }
const progress = () => ({ stage: 'receive_only', error: 'NATIVE_PUBLICATION_PENDING',
  failure_stage: 'native_publication', last_native_flush_at: 1795064000,
  last_poll_at: 1795064100, last_publication_at: 1795063900 })
const runtime = () => ({ contract: 'its-relay-path-v1', active: true, account_workers: 1,
  last_directory_at: 0, errors: {}, history: {}, native_presence: {},
  collector_progress: { 'wx-test': progress() } })

beforeEach(() => {
  setActivePinia(createPinia())
  vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('REAL_NETWORK_FORBIDDEN')))
  response = {
    group: 'ossbox', mode: 'its_relay', state: 'running', applied: true,
    relay: { base_url: 'https://synthetic.invalid', workbench_name: 'synthetic', workbench_id: 'wb',
      configured: true, key_configured: true, sm4_key_configured: true, saved: true },
    restart_required: false, institution_runtime: runtime(),
  }
  vi.spyOn(http, 'requestEnvelope').mockResolvedValue(response)
})
afterEach(() => { pages.splice(0).forEach(page => page.unmount()); vi.restoreAllMocks(); vi.unstubAllGlobals() })

it('retains validated collector progress including last poll and publication', () => {
  const result = normalizeInstitutionReporting(runtime()) as any
  expect(result.collector_progress?.['wx-test']).toMatchObject(progress())
})

it('uses a fixed progress code vocabulary instead of accepting token-shaped secrets', () => {
  const input = runtime()
  input.collector_progress['wx-test'] = { ...progress(), error: 'SECRET_TOKEN_ABC123',
    stage: 'SECRET_STAGE_ABC123', failure_stage: 'SECRET_FAILURE_ABC123' }
  const result = normalizeInstitutionReporting(input) as any
  expect(result.collector_progress?.['wx-test']).toBeDefined()
  expect(JSON.stringify(result)).not.toContain('SECRET_')
  expect(result.collector_progress['wx-test'].error).toBe('DETAIL_UNAVAILABLE')
})

it('does not preserve invalid timestamps or unknown diagnostic fields', () => {
  const input: any = runtime()
  input.collector_progress['wx-test'] = { ...progress(), last_poll_at: Infinity,
    last_native_flush_at: -1, last_publication_at: 'secret-value', raw_exception: 'raw-secret' }
  const result = normalizeInstitutionReporting(input) as any
  const p = result.collector_progress?.['wx-test']
  expect(p).toBeDefined()
  for (const key of ['last_poll_at', 'last_native_flush_at', 'last_publication_at']) {
    expect(p[key] === null || p[key] === 0).toBe(true)
  }
  expect(JSON.stringify(result)).not.toContain('secret')
})

it('shows degraded collector progress and last poll even when active has no top-level errors', async () => {
  const page = shallowMount(OssboxConfig, { global: { stubs: { 'a-button': buttons } } })
  pages.push(page)
  await flushPromises()
  const text = page.get('[data-testid="institution-reporting-status"]').text()
  expect(text).toContain('NATIVE_PUBLICATION_PENDING')
  expect(text).toMatch(/最后.*轮询/)
  expect(text).toContain(new Date(progress().last_poll_at * 1000).toLocaleString())
  expect(text).toMatch(/失败.*阶段|失败位置/)
  expect(text).toMatch(/降级|异常|待恢复|仅接收/)
})

it('does not render untrusted per-collector diagnostic data', async () => {
  response.institution_runtime.collector_progress['wx-test'] = {
    ...progress(), error: 'SECRET_TOKEN_ABC123', stage: 'SECRET_STAGE_ABC123',
    failure_stage: 'SECRET_FAILURE_ABC123', raw_exception: 'private-debug-text',
  }
  const page = shallowMount(OssboxConfig, { global: { stubs: { 'a-button': buttons } } })
  pages.push(page)
  await flushPromises()
  expect(page.text()).not.toContain('SECRET_')
  expect(page.text()).not.toContain('private-debug-text')
  expect(page.get('[data-testid="institution-reporting-status"]').text()).toContain('DETAIL_UNAVAILABLE')
})
