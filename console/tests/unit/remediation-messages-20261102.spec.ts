import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, disposePinia, setActivePinia, type Pinia } from 'pinia'
import { flushPromises } from '@vue/test-utils'
import type { CommandResult, Message, SessionRow } from '@/api/types'
import { useMessagesStore } from '@/stores/messages'
import { useEventsStore } from '@/stores/events'

// 独立预期：整改计划 M3/M5，CONFIG_CHANGE_GUARD。只替换 HTTP 边界。
// 可捕获的变异：丢世代围栏、重复 cursor GET、按消息而非账号+trace 单飞、
// 共用详情许可、无取消/超时、漏满载补查、把回执当原生送达事实。
type Pending = {
  url: URL; signal?: AbortSignal | null; done: boolean; aborted: boolean
  reply: (data: unknown, cursor?: string | null) => void
  fail: () => void
}
let pinia: Pinia
let requests: Pending[]
let closing: boolean
const tasks: Promise<unknown>[] = []
const ok = (data: unknown, cursor: string | null = null) => new Response(JSON.stringify({
  ok: true, data, next_cursor: cursor, trace_id: 'synthetic-http-trace',
}), { status: 200, headers: { 'Content-Type': 'application/json' } })

function hold<T>(p: Promise<T>): Promise<T | undefined> {
  const caught = p.catch(() => undefined)
  tasks.push(caught)
  return caught
}
function paths(path: string): Pending[] { return requests.filter(r => r.url.pathname === `/api/v1${path}`) }
function commands(): Pending[] { return requests.filter(r => r.url.pathname.includes('/commands/')) }
function details(): Pending[] { return requests.filter(r => /^\/api\/v1\/messages\/[^/]+$/.test(r.url.pathname)) }
function session(id: string, account = 'A'): SessionRow {
  return { id, account_id: account, channel: 'wechat', name: id, kind: 'group', last_msg_at: '2026-11-02T00:00:00Z', unread: 0 }
}
function row(id: string, extra: Partial<Message> = {}): Message {
  return { id, account_id: 'A', channel: 'wechat', session: { id: 'group', name: 'Synthetic', kind: 'group' },
    dir: 'out', type: 'text', state: 'UNCONFIRMED', text: id, text_len: id.length,
    media: [], sender: { id: 'self', name: 'Synthetic' }, self: true,
    ts: '2026-11-02T00:00:00Z', received_at: '2026-11-02T00:00:00Z', source: 'chatlog', revoked: false,
    trace_id: `trace-${id}`, confirmed_by: null, reply: null, ...extra }
}
function receipt(trace = 'trace-one'): CommandResult {
  return { ok: true, code: 'OK', trace_id: trace, cost_ms: 1, data: {} }
}

function commandEnvelope(url: URL, data: unknown): unknown {
  if (!url.pathname.includes('/commands/')) return data
  const [, , , , account_id, , trace_id] = url.pathname.split('/')
  return { command: { trace_id, account_id, op: 'send_text', args: { session: 'group', text: 'Synthetic' },
    idempotency_key: `synthetic-${trace_id}`, confirm: true, timeout_ms: 30_000,
    origin: { transport: 'http', actor: 'token:console', ip: '127.0.0.1' }, submitted_at: '2026-11-02T00:00:00Z',
  }, ...(data as Record<string, unknown>) }
}

beforeEach(() => {
  pinia = createPinia(); setActivePinia(pinia)
  requests = []; tasks.length = 0; closing = false
  vi.stubGlobal('fetch', (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), 'http://synthetic.invalid')
    if (closing) return Promise.reject(new Error('Synthetic cleanup'))
    if (init?.method !== 'GET') throw new Error(`Unexpected write: ${init?.method} ${url.pathname}`)
    return new Promise<Response>((resolve, reject) => {
      const r: Pending = { url, signal: init?.signal, done: false, aborted: false,
        reply(data, cursor) { if (!r.done) { r.done = true; resolve(ok(commandEnvelope(url, data), cursor)) } },
        fail() { if (!r.done) { r.done = true; reject(new Error('Synthetic HTTP failure')) } },
      }
      requests.push(r)
      const abort = () => { if (!r.done) { r.aborted = true; r.done = true; reject(r.signal?.reason ?? new DOMException('Aborted', 'AbortError')) } }
      if (r.signal?.aborted) abort()
      else r.signal?.addEventListener('abort', abort, { once: true })
    })
  })
})
afterEach(async () => {
  closing = true
  for (const r of requests) r.fail()
  await flushPromises()
  disposePinia(pinia)
  vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals()
})

describe('M3 会话首屏和分页的世代归属', () => {
  it('A→B→A：第一轮 A 迟到不能覆盖第二轮 A 首屏或游标', async () => {
    const s = useMessagesStore()
    for (const account of ['A', 'B', 'A']) { s.filter.account_id = account; hold(s.loadSessions()); await flushPromises() }
    const [oldA, b, newA] = paths('/sessions')
    newA.reply([session('fresh-A')], 'fresh-cursor'); await flushPromises()
    b.reply([session('stale-B', 'B')], 'B-cursor'); oldA.reply([session('stale-A')], 'old-cursor')
    await flushPromises()
    expect(s.sessions.map(r => r.id)).toEqual(['fresh-A'])
    expect(s.sessionsCursor).toBe('fresh-cursor')
  })

  it('旧分页晚于新首屏返回时不得追加旧账号行或倒退 cursor', async () => {
    const s = useMessagesStore(); s.filter.account_id = 'A'
    hold(s.loadSessions()); await flushPromises(); paths('/sessions')[0].reply([session('old')], 'old-page'); await flushPromises()
    hold(s.loadSessions(true)); await flushPromises()
    s.filter.account_id = 'B'; hold(s.loadSessions()); await flushPromises()
    paths('/sessions')[2].reply([session('fresh-B', 'B')], 'B-page'); await flushPromises()
    paths('/sessions')[1].reply([session('late-old')], 'poison-cursor'); await flushPromises()
    expect(s.sessions.map(r => r.id)).toEqual(['fresh-B']); expect(s.sessionsCursor).toBe('B-page')
  })

  it('同 cursor 重复更多只发一个 GET，重叠 session.id 只显示一次', async () => {
    const s = useMessagesStore(); s.filter.account_id = 'A'
    hold(s.loadSessions()); await flushPromises(); paths('/sessions')[0].reply([session('one')], 'opaque-page'); await flushPromises()
    hold(s.loadSessions(true)); hold(s.loadSessions(true)); await flushPromises()
    const page = paths('/sessions').filter(r => r.url.searchParams.get('cursor') === 'opaque-page')
    expect.soft(page, '同游标在途请求必须单飞').toHaveLength(1)
    for (const r of page) r.reply([session('one'), session('two')], null)
    await flushPromises()
    expect(s.sessions.map(r => r.id)).toEqual(['one', 'two']); expect(s.sessionsCursor).toBeNull()
  })

  it('新首屏 pending 时点更多不得使用旧世代 cursor', async () => {
    const s = useMessagesStore(); s.filter.account_id = 'A'
    hold(s.loadSessions()); await flushPromises(); paths('/sessions')[0].reply([session('old')], 'old-page'); await flushPromises()
    s.filter.account_id = 'B'; hold(s.loadSessions()); hold(s.loadSessions(true)); await flushPromises()
    expect(paths('/sessions').filter(r => r.url.searchParams.get('account_id') === 'B' && r.url.searchParams.has('cursor'))).toHaveLength(0)
  })

  it('同账号刷新首屏也建立新世代，旧分页错误不能成为新查询错误', async () => {
    const s = useMessagesStore(); s.filter.account_id = 'A'
    hold(s.loadSessions()); await flushPromises(); paths('/sessions')[0].reply([session('old')], 'page'); await flushPromises()
    const stale = s.loadSessions(true).then(() => 'ignored', () => 'leaked-error'); tasks.push(stale)
    await flushPromises(); hold(s.loadSessions()); await flushPromises()
    paths('/sessions')[2].reply([session('fresh')], 'fresh-page'); await flushPromises()
    paths('/sessions')[1].fail(); await flushPromises()
    expect(await stale, '已经失效的错误不得冒泡到当前页面').toBe('ignored')
    expect(s.sessions.map(r => r.id)).toEqual(['fresh']); expect(s.error).toBeNull()
  })
})

describe('M3 消息查询旧 error/finally 对照', () => {
  it.each(['success', 'failure'] as const)('A→B→A：旧 %s/finally 不结束新 loading、不改 error/cursor', async outcome => {
    const s = useMessagesStore()
    for (const account of ['A', 'B', 'A']) { s.filter.account_id = account; hold(s.search()); await flushPromises() }
    const [old, b, fresh] = paths('/messages')
    if (outcome === 'failure') old.fail(); else old.reply([row('stale')], 'bad-cursor')
    b.fail(); await flushPromises()
    expect(s.loading).toBe(true); expect(s.error).toBeNull(); expect(s.nextCursor).toBeNull()
    fresh.reply([row('fresh', { trace_id: null })], 'fresh-cursor'); await flushPromises()
    expect(s.items.map(r => r.id)).toEqual(['fresh']); expect(s.loading).toBe(false); expect(s.nextCursor).toBe('fresh-cursor')
  })
})

// 候选公开调用合同：signal 是订阅者的取消信号，force 是用户显式重查。
// 类型拓宽仅允许先写 RED；没有替换 store 方法或在 fake 中实现调度。
function load(m: Message, options?: { signal?: AbortSignal; force?: boolean }) {
  const s = useMessagesStore()
  return hold((s.loadResult as (m: Message, options?: { signal?: AbortSignal; force?: boolean }) => Promise<void>)(m, options))
}
function done(m: Message, seq = 100) {
  useMessagesStore().applyCommandDone({ event: 'command_done', account_id: m.account_id,
    trace_id: m.trace_id ?? undefined, seq, ts: m.ts, payload: { trace_id: m.trace_id! } })
}

describe('M5 回执独立容量、单飞与原生事实', () => {
  it('257 个慢回执只占两路，四路详情仍能独立更新', async () => {
    const s = useMessagesStore()
    const rows = Array.from({ length: 257 }, (_, i) => row(`slow-${i}`))
    s.items = rows
    for (const m of rows) load(m)
    await flushPromises()
    expect.soft(commands().filter(r => !r.done), '257 个慢回执必须压在两路').toHaveLength(2)
    for (const m of rows.slice(0, 5)) hold(s.refreshMessage(m))
    await flushPromises()
    expect(details().filter(r => !r.done), '回执满载仍提供四个详情名额').toHaveLength(4)
    const first = details()[0]
    first.reply(row('slow-0', { text: 'Fresh authoritative detail', trace_id: null }))
    await flushPromises()
    expect(s.items[0].text).toBe('Fresh authoritative detail')
    expect(details()).toHaveLength(5)
    expect(details().filter(r => !r.done)).toHaveLength(4)
  })

  it('相同账号+trace 的不同消息共享 GET，结果分别供每个订阅者读取', async () => {
    const s = useMessagesStore()
    const a = row('one', { trace_id: 'shared' }); const b = row('two', { trace_id: 'shared' })
    s.items = [a, b]; load(a); load(b); await flushPromises()
    expect.soft(commands()).toHaveLength(1)
    for (const r of commands()) r.reply({ result: receipt('shared') })
    await flushPromises()
    expect(s.messageResults.one?.code).toBe('OK'); expect(s.messageResults.two?.code).toBe('OK')
  })

  it('同 trace 跨账号不共享结果', async () => {
    const s = useMessagesStore()
    const a = row('one', { trace_id: 'shared', account_id: 'A' })
    const b = row('two', { trace_id: 'shared', account_id: 'B' })
    s.items = [a, b]; load(a); load(b); await flushPromises()
    const ra = paths('/accounts/A/commands/shared')[0]; const rb = paths('/accounts/B/commands/shared')[0]
    expect(ra).toBeDefined(); expect(rb).toBeDefined()
    ra.reply({ result: { ...receipt('shared'), code: 'A_RESULT' } })
    rb.reply({ result: { ...receipt('shared'), code: 'B_RESULT' } }); await flushPromises()
    expect(s.messageResults.one?.code).toBe('A_RESULT'); expect(s.messageResults.two?.code).toBe('B_RESULT')
  })

  it('OK 回执不能把未原生确认的消息升级为 DELIVERED', async () => {
    const s = useMessagesStore(); const m = row('one'); s.items = [m]; load(m); await flushPromises()
    commands()[0].reply({ result: receipt() }); await flushPromises()
    expect(s.messageResults.one?.code).toBe('OK')
    expect(s.items[0].state).toBe('UNCONFIRMED'); expect(s.items[0].confirmed_by).toBeNull()
    expect(s.items[0].ext_msg_id).toBeUndefined()
  })

  it.each(['null', 'failure'] as const)('%s 每世代只尝试一次，重复读取不会无限重排', async outcome => {
    const s = useMessagesStore(); const m = row('one'); s.items = [m]
    load(m); await flushPromises()
    if (outcome === 'null') commands()[0].reply({ result: null }); else commands()[0].fail()
    await flushPromises()
    for (let i = 0; i < 6; i++) load(m)
    await flushPromises()
    expect(commands()).toHaveLength(1); expect(s.messageResults.one).toBeUndefined()
    expect(s.items[0].state).toBe('UNCONFIRMED')
  })

  it('显式 force 重查能使 null 缓存失效一次并读到结果', async () => {
    const s = useMessagesStore(); const m = row('one'); s.items = [m]
    load(m); await flushPromises(); commands()[0].reply({ result: null }); await flushPromises()
    load(m, { force: true }); await flushPromises()
    expect(commands()).toHaveLength(2)
    commands()[1].reply({ result: receipt() }); await flushPromises()
    expect(s.messageResults.one?.code).toBe('OK')
  })

  it('pending 中 command_done 只置失效，旧请求结算后补查而不并发同 trace', async () => {
    const s = useMessagesStore(); const m = row('one'); s.items = [m]
    load(m); await flushPromises(); const original = commands()[0]
    done(m); await flushPromises()
    for (const r of details()) r.reply(m)
    await flushPromises()
    expect.soft(commands().filter(r => !r.done), '同 trace 最多一个在途请求').toHaveLength(1)
    original.reply({ result: null }); await flushPromises()
    expect(commands(), 'command_done 发生在 pending 时不能吞掉补查').toHaveLength(2)
    commands()[1].reply({ result: receipt() }); await flushPromises()
    expect(s.messageResults.one?.code).toBe('OK')
    expect(s.items[0].state).toBe('UNCONFIRMED')
  })

  it.each(['null', 'failure'] as const)('已结束的 %s 经 command_done 可补查且同一事件不反复排队', async outcome => {
    const s = useMessagesStore(); const m = row('one'); s.items = [m]
    load(m); await flushPromises()
    if (outcome === 'null') commands()[0].reply({ result: null }); else commands()[0].fail()
    await flushPromises(); done(m); done(m); await flushPromises()
    for (const r of details()) r.reply(m)
    await flushPromises()
    expect(commands()).toHaveLength(2)
    commands()[1].reply({ result: receipt() }); await flushPromises()
    expect(s.messageResults.one?.code).toBe('OK')
  })

  it('重连使已查 null 失效，保留历史页并重新取到回执', async () => {
    const s = useMessagesStore(); const m = row('one'); s.items = [m]; s.nextCursor = 'older-page'
    s.bindEvents(); load(m); await flushPromises(); commands()[0].reply({ result: null }); await flushPromises()
    useEventsStore().status = 'open'; await flushPromises()
    for (const r of details()) r.reply(m)
    await flushPromises()
    expect(commands()).toHaveLength(2)
    commands()[1].reply({ result: receipt() }); await flushPromises()
    expect(s.messageResults.one?.code).toBe('OK'); expect(s.nextCursor).toBe('older-page')
  })
})

describe('M5 订阅者取消、许可超时与满载补查', () => {
  it('同 trace 两个订阅者取消一个不终止另一订阅，取消者不接收结果', async () => {
    const s = useMessagesStore(); const a = row('one', { trace_id: 'shared' }); const b = row('two', { trace_id: 'shared' })
    s.items = [a, b]; const controller = new AbortController()
    load(a, { signal: controller.signal }); load(b); await flushPromises()
    expect.soft(commands()).toHaveLength(1)
    controller.abort(); await flushPromises()
    expect(commands().filter(r => !r.done)).toHaveLength(1)
    for (const r of commands()) r.reply({ result: receipt('shared') })
    await flushPromises()
    expect(s.messageResults.one).toBeUndefined(); expect(s.messageResults.two?.code).toBe('OK')
  })

  it('所有订阅退出真正 abort HTTP 并释放许可给排队回执', async () => {
    const s = useMessagesStore(); const rows = ['one', 'two', 'three'].map(id => row(id)); s.items = rows
    const a = new AbortController(); const b = new AbortController()
    load(rows[0], { signal: a.signal }); load(rows[1], { signal: b.signal }); load(rows[2]); await flushPromises()
    expect.soft(commands()).toHaveLength(2)
    a.abort(); b.abort(); await flushPromises()
    expect(commands().slice(0, 2).every(r => r.aborted), '必须取消真实传输，不是仅释放计数').toBe(true)
    const next = paths('/accounts/A/commands/trace-three')[0]
    expect(next).toBeDefined(); next.reply({ result: receipt('trace-three') }); await flushPromises()
    expect(s.messageResults.three?.code).toBe('OK')
    expect(s.messageResults.one).toBeUndefined(); expect(s.messageResults.two).toBeUndefined()
  })

  it('取消尚未获得许可的订阅不会发出 GET', async () => {
    const s = useMessagesStore(); const rows = ['one', 'two', 'queued'].map(id => row(id)); s.items = rows
    const controller = new AbortController(); load(rows[0]); load(rows[1]); load(rows[2], { signal: controller.signal })
    await flushPromises(); controller.abort()
    for (const r of commands()) r.reply({ result: null })
    await flushPromises()
    expect(paths('/accounts/A/commands/trace-queued')).toHaveLength(0)
  })

  it('同一 trace 最后一个订阅退出才取消共享传输', async () => {
    const s = useMessagesStore()
    const rows = [row('one', { trace_id: 'shared' }), row('two', { trace_id: 'shared' })]; s.items = rows
    const a = new AbortController(); const b = new AbortController()
    load(rows[0], { signal: a.signal }); load(rows[1], { signal: b.signal }); await flushPromises()
    expect.soft(commands()).toHaveLength(1)
    a.abort(); await flushPromises()
    expect.soft(commands().some(r => r.aborted), '还有一个订阅者时不能 abort').toBe(false)
    b.abort(); await flushPromises()
    expect(commands().every(r => r.aborted), '最后一个退出必须取消底层传输').toBe(true)
    expect(s.messageResults).toEqual({})
  })

  it('回执获名额后15秒真实取消；等待队列不提前耗尽自己的15秒', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const s = useMessagesStore(); const rows = ['one', 'two', 'queued'].map(id => row(id)); s.items = rows
    for (const m of rows) load(m)
    await flushPromises()
    expect.soft(commands()).toHaveLength(2)
    await vi.advanceTimersByTimeAsync(14_999); await flushPromises()
    expect(commands().filter(r => r.aborted)).toHaveLength(0)
    await vi.advanceTimersByTimeAsync(1); await flushPromises()
    expect.soft(commands().slice(0, 2).every(r => r.aborted), '15秒必须终止底层 HTTP').toBe(true)
    const queued = paths('/accounts/A/commands/trace-queued')[0]
    expect(queued).toBeDefined(); expect(queued.aborted).toBe(false)
    await vi.advanceTimersByTimeAsync(14_999); expect(queued.aborted).toBe(false)
    await vi.advanceTimersByTimeAsync(1); await flushPromises(); expect(queued.aborted).toBe(true)
    expect(commands()).toHaveLength(3)
  })

  it('超过两路在途和256等待键后，从现有 items 有界补查，520条各一次且最终静止', async () => {
    const s = useMessagesStore(); const rows = Array.from({ length: 520 }, (_, i) => row(`bulk-${i}`)); s.items = rows
    for (const m of rows) load(m)
    await flushPromises()
    let peak = 0
    for (let round = 0; round < 270; round++) {
      const batch = commands().filter(r => !r.done); peak = Math.max(peak, batch.length)
      if (!batch.length) break
      for (const r of batch) r.reply({ result: receipt(r.url.pathname.split('/').at(-1)!) })
      await flushPromises()
    }
    expect.soft(peak, '满载和补查全过程最多两路').toBeLessThanOrEqual(2)
    expect(commands()).toHaveLength(520)
    expect(new Set(commands().map(r => r.url.pathname)).size).toBe(520)
    expect(Object.keys(s.messageResults)).toHaveLength(520)
    expect(commands().filter(r => !r.done)).toHaveLength(0)
    await flushPromises(); expect(commands()).toHaveLength(520)
  })

  it('满载后新选中的详情回执优先取得下个名额', async () => {
    const s = useMessagesStore(); const rows = Array.from({ length: 259 }, (_, i) => row(`priority-${i}`)); s.items = rows
    for (const m of rows) load(m)
    await flushPromises(); s.selectedId = rows[258].id; load(rows[258]); await flushPromises()
    commands()[0].reply({ result: null }); await flushPromises()
    const active = commands().filter(r => !r.done)
    expect.soft(active).toHaveLength(2)
    expect(active.some(r => r.url.pathname.endsWith('/trace-priority-258'))).toBe(true)
    expect(commands().filter(r => r.url.pathname.endsWith('/trace-priority-258'))).toHaveLength(1)
  })

  it.each(['null', 'failure'] as const)('满载后补查返回 %s，520键仍各查一次并停止，不反复扫描重排', async outcome => {
    const s = useMessagesStore(); const rows = Array.from({ length: 520 }, (_, i) => row(`empty-${i}`)); s.items = rows
    for (const m of rows) load(m)
    await flushPromises()
    let peak = 0
    for (let round = 0; round < 270; round++) {
      const batch = commands().filter(r => !r.done); peak = Math.max(peak, batch.length)
      if (!batch.length) break
      for (const r of batch) { if (outcome === 'null') r.reply({ result: null }); else r.fail() }
      await flushPromises()
    }
    expect.soft(peak).toBeLessThanOrEqual(2)
    expect(commands()).toHaveLength(520)
    expect(new Set(commands().map(r => r.url.pathname)).size).toBe(520)
    expect(commands().filter(r => !r.done)).toHaveLength(0)
    expect(s.messageResults).toEqual({})
  })
})
