import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, disposePinia, setActivePinia, type Pinia } from 'pinia'
import { defineComponent, h } from 'vue'
import { createMemoryHistory, createRouter, RouterView, type Router } from 'vue-router'
import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import Antd, { message } from 'ant-design-vue'
import MsgPage from '@/pages/msg/MsgPage.vue'
import { useMessagesStore } from '@/stores/messages'
import type { Message } from '@/api/types'
import { msg as T } from '@/testids'

// 独立预期：整改计划 M4 / CONFIG_CHANGE_GUARD。
// 可捕获变异：只看 message.id、不看附件/世代/open；卸载漏失效；
// 旧响应先创建 URL 再判断归属；重复释放/漏释放；预览取消误伤保存。
// 全部 Vue 组件、Pinia、router、HTTP client 都真实运行，不 shallow/stub 产品。
type MediaRequest = {
  sha: string; signal?: AbortSignal | null; settled: boolean; aborted: boolean
  respond: (status?: number) => void
  reject: () => void
}
let pinia: Pinia
let router: Router
let wrapper: VueWrapper | undefined
let host: HTMLDivElement
let rows: Message[]
let pending: MediaRequest[]
let leases: string[]
let revoked: string[]
let honorAbort: boolean
let closing: boolean
const urlDescriptors = new Map<string, PropertyDescriptor | undefined>()
const shaA = 'a'.repeat(64), shaB = 'b'.repeat(64)
const sel = (id: string) => `[data-testid="${id}"]`
function row(id: string, media = [shaA, shaB], extra: Partial<Message> = {}): Message {
  return { id, account_id: 'wx-synthetic', channel: 'wechat', session: { id: 'group', name: 'Synthetic', kind: 'group' },
    dir: 'in', type: 'image', state: 'DELIVERED', text: `Synthetic ${id}`, text_len: 12,
    media: media.map(sha256 => ({ ref: `synthetic:${sha256}`, sha256, kind: 'image', state: 'ready', mime: 'image/png', size: 1 })),
    sender: { id: 'sender', name: 'Synthetic' }, self: false, ts: '2026-11-02T00:00:00Z', received_at: '2026-11-02T00:00:00Z',
    source: 'chatlog', revoked: false, trace_id: null, reply: null, ...extra }
}
const json = (data: unknown) => new Response(JSON.stringify({ ok: true, data, next_cursor: null, trace_id: 'synthetic-http' }),
  { status: 200, headers: { 'Content-Type': 'application/json' } })
const dom = () => new DOMWrapper(document.body)
const preview = () => document.body.querySelector('img.media-preview')?.getAttribute('src') ?? null
async function settle() { await flushPromises(); await flushPromises() }
async function open(id = 'one') { await wrapper!.get(sel(T.row(id))).trigger('click'); await settle() }
async function clickPreview(index = 0) { await dom().findAll(sel(T.mediaPreview))[index].trigger('click'); await settle() }
async function closeDrawer() { await dom().get('.ant-drawer-close').trigger('click'); await settle() }
async function page(data = [row('one'), row('two', [shaB])]) {
  rows = data
  router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/messages', component: MsgPage },
    { path: '/away', component: defineComponent({ render: () => h('p', 'Away') }) },
  ] })
  await router.push('/messages'); await router.isReady()
  wrapper = mount(defineComponent({ render: () => h(RouterView) }), { attachTo: host, global: { plugins: [pinia, router, Antd] } })
  await settle()
  expect(wrapper.find(sel(T.row(data[0].id))).exists(), 'HTTP信封必须被真实列表消费').toBe(true)
}

beforeEach(() => {
  pinia = createPinia(); setActivePinia(pinia)
  pending = []; leases = []; revoked = []; honorAbort = false; closing = false
  host = document.createElement('div'); document.body.appendChild(host)
  for (const key of ['createObjectURL', 'revokeObjectURL']) urlDescriptors.set(key, Object.getOwnPropertyDescriptor(URL, key))
  Object.defineProperty(URL, 'createObjectURL', { configurable: true, value: () => {
    const url = `blob:synthetic-${leases.length + 1}`; leases.push(url); return url
  } })
  Object.defineProperty(URL, 'revokeObjectURL', { configurable: true, value: (url: string) => { revoked.push(url) } })
  vi.stubGlobal('fetch', (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), 'http://synthetic.invalid')
    if (init?.method !== 'GET') throw new Error(`Unexpected write ${init?.method} ${url.pathname}`)
    if (url.pathname === '/api/v1/accounts' || url.pathname === '/api/v1/sessions') return Promise.resolve(json([]))
    if (url.pathname === '/api/v1/messages') return Promise.resolve(json(rows))
    if (url.pathname.includes('/commands/')) return Promise.resolve(json({ result: { ok: true, code: 'OK', trace_id: 'trace-one', cost_ms: 1, data: {} } }))
    if (!url.pathname.startsWith('/api/v1/media/')) throw new Error(`Unexpected HTTP ${url.pathname}`)
    if (closing) return Promise.reject(new Error('Synthetic cleanup'))
    return new Promise<Response>((resolve, reject) => {
      const sha = url.pathname.split('/').at(-1)!
      const r: MediaRequest = { sha, signal: init?.signal, settled: false, aborted: false,
        respond(status = 200) {
          if (r.settled) return
          r.settled = true
          if (status === 200) resolve(new Response(new Uint8Array([sha === shaA ? 1 : 2]), { status, headers: { 'Content-Type': 'image/png', 'X-QT-Sha256': sha } }))
          else resolve(new Response(JSON.stringify(status === 202 ? { state: 'pending' } : {
            ok: false, code: 'MEDIA_EXPIRED', error: { message: 'Synthetic expired media', retryable: false, needs_human: false },
          }), { status, headers: { 'Content-Type': 'application/json' } }))
        },
        reject() { if (!r.settled) { r.settled = true; reject(new Error('Synthetic media failure')) } },
      }
      pending.push(r)
      // 默认允许迟到响应：模拟 abort 已赶不及阻止的完成，强迫产品验证归属。
      const abort = () => { r.aborted = true; if (honorAbort && !r.settled) { r.settled = true; reject(r.signal?.reason ?? new DOMException('Aborted', 'AbortError')) } }
      if (r.signal?.aborted) abort(); else r.signal?.addEventListener('abort', abort, { once: true })
    })
  })
})
afterEach(async () => {
  closing = true; wrapper?.unmount(); wrapper = undefined
  for (const r of pending) r.reject()
  await settle(); message.destroy(); await settle()
  disposePinia(pinia); host.remove()
  for (const [key, descriptor] of urlDescriptors) {
    if (descriptor) Object.defineProperty(URL, key, descriptor)
    else Reflect.deleteProperty(URL, key)
  }
  vi.restoreAllMocks(); vi.unstubAllGlobals()
})

describe('M4 真实消息页媒体归属', () => {
  it('同消息多图乱序：后选 B 先完成，迟到 A 不能覆盖 B 或创建多余 URL', async () => {
    await page(); await open(); await clickPreview(0); await clickPreview(1)
    expect(pending.map(r => r.sha)).toEqual([shaA, shaB])
    pending[1].respond(); await settle(); expect(preview()).toBe('blob:synthetic-1')
    pending[0].respond(); await settle()
    expect(preview()).toBe('blob:synthetic-1'); expect(leases).toHaveLength(1); expect(revoked).toEqual([])
  })

  it('切换详情后旧图片不显示在新消息，旧完成不创建 URL', async () => {
    await page(); await open('one'); await clickPreview(); await open('two')
    pending[0].respond(); await settle()
    expect(useMessagesStore().selectedId).toBe('two'); expect(preview()).toBeNull(); expect(leases).toEqual([])
  })

  it('详情 one→two→one 不能接纳第一轮 one 的迟到图片', async () => {
    await page(); await open('one'); await clickPreview(); await open('two'); await open('one')
    pending[0].respond(); await settle()
    expect(preview()).toBeNull(); expect(leases).toEqual([])
  })

  it('关闭抽屉而不卸载页面后，迟到图片不创建 URL，重新打开仍为空', async () => {
    await page(); await open(); await clickPreview(); await closeDrawer()
    expect(wrapper!.findComponent(MsgPage).exists()).toBe(true)
    pending[0].respond(); await settle()
    expect(leases).toEqual([])
    await open(); expect(preview()).toBeNull()
  })

  it('路由卸载后迟到图片不创建孤儿 URL', async () => {
    await page(); await open(); await clickPreview(); await router.push('/away'); await settle()
    expect(wrapper!.findComponent(MsgPage).exists()).toBe(false)
    pending[0].respond(); await settle()
    expect(leases).toEqual([]); expect(preview()).toBeNull()
  })

  it.each([202, 410, 'network'] as const)('切换附件后旧 %s 响应不产生误导通知或覆盖当前预览', async status => {
    await page(); await open(); await clickPreview(0); await clickPreview(1)
    pending[1].respond(); await settle()
    if (status === 'network') pending[0].reject(); else pending[0].respond(status)
    await settle()
    expect(document.body.textContent).not.toContain('Synthetic expired media')
    expect(document.body.textContent).not.toContain('Synthetic media failure')
    expect(document.body.textContent).not.toContain('媒体正在下载')
    expect(preview()).toBe('blob:synthetic-1'); expect(leases).toHaveLength(1)
  })

  it.each([202, 410] as const)('当前附件 %s 保留真实提示且不伪造图片', async status => {
    await page(); await open(); await clickPreview(); pending[0].respond(status); await settle()
    expect(preview()).toBeNull(); expect(leases).toEqual([])
    expect(document.body.textContent).toContain(status === 202 ? '媒体正在下载' : 'Synthetic expired media')
  })

  it('当前图片替换、跨详情与路由卸载分别释放自有 URL，且每个只释放一次', async () => {
    await page(); await open(); await clickPreview(0); pending[0].respond(); await settle()
    await clickPreview(1); pending[1].respond(); await settle()
    expect(preview()).toBe('blob:synthetic-2'); expect(revoked).toEqual(['blob:synthetic-1'])
    await open('two'); expect(revoked).toEqual(['blob:synthetic-1', 'blob:synthetic-2'])
    await clickPreview(); pending[2].respond(); await settle()
    await router.push('/away'); await settle()
    expect(leases).toHaveLength(3); expect(revoked).toEqual(leases)
  })

  it('关闭抽屉即释放已显示 URL，不需等待页面卸载，也不重复释放', async () => {
    await page(); await open(); await clickPreview(); pending[0].respond(); await settle()
    await closeDrawer(); expect(revoked).toEqual(['blob:synthetic-1'])
    await router.push('/away'); await settle(); expect(revoked).toEqual(['blob:synthetic-1'])
  })

  it('预览取消不取消同附件的独立下载，浏览器保存路径仍完成提示', async () => {
    honorAbort = true
    await page(); await open(); await clickPreview()
    await dom().findAll(sel(T.mediaDownload))[0].trigger('click'); await settle()
    expect(pending.map(r => r.sha)).toEqual([shaA, shaA])
    await closeDrawer()
    expect.soft(pending[0].aborted, '关闭使预览订阅退出').toBe(true)
    expect(pending[1].aborted, '用户下载有独立生命周期').toBe(false)
    pending[1].respond(); await settle()
    expect(document.body.textContent).toContain('请在机器人采集终端保存附件')
    expect(leases).toEqual([])
  })

  it('OK 回执在真实页面仍显示待确认，不伪造原生确认依据', async () => {
    await page([row('one', [], { dir: 'out', state: 'UNCONFIRMED', self: true, trace_id: 'trace-one', confirmed_by: null })])
    await open()
    expect(useMessagesStore().messageResults.one?.code).toBe('OK')
    expect(dom().text()).toContain('结果待确认')
    expect(dom().text()).not.toContain('已由原生记录确认')
  })
})
