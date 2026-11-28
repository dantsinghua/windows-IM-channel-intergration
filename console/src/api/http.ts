/**
 * Agent HTTP 客户端(01 §2.5「HTTP 客户端约定」/ §5.2)。
 *
 * - 统一信封 `{ok, code, data, error, trace_id}`(00 §10)
 * - 每请求带 `X-Trace-Id`(ULID,00 §6)与 `X-QT-Api-Min`(版本协商,02 §3.8)
 * - **令牌由主进程在 `webRequest` 网络层注入**,渲染进程从不接触 Authorization(§2.3)
 * - 401 → 让主进程重取令牌后重放一次;429 → 读 `Retry-After` 退避重试一次;
 *   **507 单独识别为 `DISK_FULL`,不当 500 自动重试**(R-02)
 * - 🔴 幂等键落**请求 body 的 `idempotency_key`**(02 §3.4 #2/#28/#43;全 `docs/` 不存在
 *   `X-Idempotency-Key` 这个头)
 * - 🔴 **业务结果 ≠ 传输错误**(02 §3.4 #28 R6-52):`requestCommand()` 只按 HTTP 状态判失败,
 *   `200 + ok:false + 业务结果码` 原样回完整 `CommandResult` 给页面渲染
 */
import { ulid } from './ulid'
import type { Envelope } from './types'
import {
  type RequestOptions, type Attempted, API_MIN_VERSION, hooks, drainingPaths, recordTrace,
  ApiFailure, withIdempotencyKey, buildUrl, sleep, readEnvelope, statusToCode, isPlainObject,
} from './http/protocol'

export { API_MIN_VERSION, agentOrigin, AGENT_BASE, ApiFailure, configureHttp, recentTraces, lastTraceId, statusToCode } from './http/protocol'
export type { RequestOptions, HttpHooks, TraceEntry } from './http/protocol'

function traceResponse(method: string, path: string, status: number, code: string, traceId: string): void {
  recordTrace({ at: new Date().toISOString(), method, path, status, code, traceId })
}

async function fetchAgent(url: string, init: RequestInit, json = false): Promise<Response> {
  let replay: number | boolean | undefined
  for (let attempt = 0; ; attempt++) {
    const res = await fetch(url, init)
    const version = res.headers.get('X-QT-Api-Version')
    if (json && version) hooks.onApiVersion?.(version)
    if (res.status === 401) {
      if (!replay && (replay = await hooks.onUnauthorized?.())) continue
      await hooks.onTokenLost?.(typeof replay === 'number' ? replay : undefined)
    }
    // 429:读 Retry-After(无则 2s)自动重试一次,再失败按 RATE_LIMITED 提示(§5.2)
    if (json && res.status === 429 && attempt === 0) {
      const ra = Number(res.headers.get('Retry-After') ?? '')
      await sleep(Number.isFinite(ra) && ra > 0 ? ra * 1000 : 2000)
      continue
    }

    return res
  }
}

/** 发一次请求(含 401 重取 / 429 退避),回 `{res, env}`,**不判 `ok`** */
async function perform(path: string, opts: RequestOptions): Promise<Attempted> {
  const traceId = ulid()
  const method = opts.method ?? 'GET'
  const headers: Record<string, string> = {
    'X-Trace-Id': traceId,
    'X-QT-Api-Min': API_MIN_VERSION,
    Accept: 'application/json',
  }
  const payload = withIdempotencyKey(opts.body, opts.idempotencyKey)
  let bodyInit: BodyInit | undefined
  if (payload !== undefined) {
    headers['Content-Type'] = 'application/json'
    bodyInit = JSON.stringify(payload)
  }

  const res = await fetchAgent(buildUrl(path, opts.query), { method, headers, body: bodyInit, signal: opts.signal }, true)
  const apiVersion = res.headers.get('X-QT-Api-Version')
  const env = await readEnvelope(res)
  const serverTrace = (env.trace_id as string) || traceId

  // 426:版本协商不通过 —— 给出「要 X、服务端是 Y」的明确提示(02 §3.8)
  if (res.status === 426) {
    hooks.onUpgradeRequired?.({
      needMin: API_MIN_VERSION,
      serverVersion: apiVersion,
      message: env.error?.message
        ?? `机器人采集终端需要 API ${API_MIN_VERSION},当前 Agent ${apiVersion ?? '未知'};请用安装包整体升级。`,
    })
  }

  /*
   * #82 排空:置位/解除全局横幅(提示语要写「正在为升级排空」,不是「后端故障」)。
   *
   * 🔴 解除条件只认「**曾经被 draining 拒过的那个 path** 又通了」——
   * 实测真后端的拦截面只有总线指令类(commands / broadcast / 账号动作),
   * 设置类写端点在排空期间**照样成功**;若写成「任何写操作成功就解除」,
   * 用户随手改一条设置就会把横幅抹掉,而 Agent 其实还在排空。
   */
  if (method !== 'GET') {
    if (res.status === 503 && env.error?.reason === 'draining') {
      drainingPaths.add(path)
      hooks.onDraining?.(true)
    } else if (res.ok && drainingPaths.delete(path) && drainingPaths.size === 0) {
      hooks.onDraining?.(false)
    }
  }

  traceResponse(method, path, res.status, env.code || (res.ok ? 'OK' : statusToCode(res.status)), serverTrace)

  return { res, env, traceId, serverTrace }
}

function checkedEnvelope<T>({ res, env, serverTrace }: Attempted, allowBusinessFailure: boolean): Envelope<T> {
  if (!res.ok || (!allowBusinessFailure && env.ok === false)) {
    const detail = env.error ?? {
      message: `请求失败(HTTP ${res.status})`, retryable: false, needs_human: false,
    }
    throw new ApiFailure(env.code || statusToCode(res.status), res.status, serverTrace, detail, env)
  }
  env.trace_id = serverTrace
  return env as Envelope<T>
}

/** 底层请求:返回完整信封(调用方决定怎么取 data);`ok:false` 与 HTTP 错误都抛 */
export async function requestEnvelope<T>(path: string, opts: RequestOptions = {}): Promise<Envelope<T>> {
  return checkedEnvelope<T>(await perform(path, opts), false)
}

/** 常用形态:返回 `data`(单对象端点若顶层平铺则原样回信封,02 §3.4「单对象端点的信封」) */
export async function request<T>(path: string, opts: RequestOptions = {}): Promise<T> {
  const env = await requestEnvelope<T>(path, opts)
  if (env.data !== undefined) return env.data as T
  // 顶层平铺 + ok 的端点(#7/#9/#10/#19/#69/#72)
  const { ok: _ok, code: _code, error: _error, trace_id: _t, ...rest } = env
  return rest as unknown as T
}

/**
 * 🔴 一次性明文凭据的取法(N-1;#91 新建 API 客户端 / #92 轮换 / #67 HMAC 密钥)。
 *
 * 这类响应**只下发一次**,客户端这一跳丢了就再也拿不到(02 #91「**一次性**返回 `token` 或 `secret`」)。
 * 所以绝不套用 `request()` —— 它「有 `data` 就返回 `data`」,对
 * 「既包 `data` 又在顶层放业务键」的混合形状会**静默丢键**(与 E-04 同型,本轮 N-1 的前端次责)。
 * 一律先拿完整信封,再自己挑键。
 *
 * 🔴 **最终形状已定(总控 2026-09-21 裁决)= R6-55 的顶层平铺**:
 * `{ok, app_id, token, trace_id, …行字段}`,**没有 `data` 包裹**
 * (`ApiClient` 不在 00 §7 的对象清单里 ⇒ 该顶层平铺)。**顶层是主路径。**
 *
 * 下面的「`data` 内」那一路**仅作防御,保留** —— 不是待删的过渡代码:
 * 万一哪天某个端点换成包 `data`,这里不会再静默丢掉一把只下发一次的明文。
 */
export function pickOnceSecret(env: Envelope<unknown>, key: string): string | null {
  // 主路径:顶层平铺(#91/#92 的最终形状)
  const top = env[key]
  if (typeof top === 'string' && top) return top
  // 防御路径(保留,不删):万一换成包 `data`,明文也不会丢
  const data = isPlainObject(env.data) ? env.data : null
  const inData = data ? data[key] : undefined
  if (typeof inData === 'string' && inData) return inData
  return null
}

/**
 * 🔴 指令类端点(#28 / #29 / #36)专用通道 —— 02 §3.4 #28 R6-52。
 *
 * 「HTTP 状态说的是这次调用有没有被受理执行,结果码说的是执行成了没有」:
 * - **只有** HTTP 层错误(鉴权/参数/目标/并发/容量/磁盘/内部)抛 `ApiFailure`;
 * - `200`/`202` 一律把**整个信封**原样回给页面 —— `ok:false` 的
 *   `SEND_FAILED` / `SEND_CALLED_BUT_UNCONFIRMED` / `GATE_BLOCKED` / `LOGIN_REQUIRED` /
 *   `CAPTCHA_REQUIRED` / `UNSUPPORTED` / `NOT_APPLICABLE` / `TIMEOUT` 是**正常业务结果**,
 *   页面按 `code`/`cost_ms`/`source`/`state_before`/`state_after`/`data` 渲染。
 *
 * 绝不套用 `request()`:`CommandResult` 顶层自带业务 `data` 键,
 * 「有 data 就返回 data」会把 `CommandResult` 拆成它的 `data`(E-04)。
 */
export async function requestCommand<T>(path: string, opts: RequestOptions = {}): Promise<T> {
  return checkedEnvelope(await perform(path, opts), true) as T
}

/** 列表端点:统一 `{data, next_cursor}`(C-42) */
export async function requestList<T>(
  path: string,
  opts: RequestOptions = {},
): Promise<{ items: T[]; nextCursor: string | null }> {
  const env = await requestEnvelope<T[]>(path, opts)
  return { items: (env.data as T[]) ?? [], nextCursor: (env.next_cursor as string | null) ?? null }
}

/**
 * 二进制端点的完整结果(#33 截图 / #50 媒体 / #55 媒体 / #52 导出产物)。
 *
 * 🔴 非 JSON 响应**不带 `trace_id` 字段**(02 §3.4 通用段例外②:一个字节都不碰),
 * 复盘要用的三样都在响应头里(backend-api-2 §6):
 * `X-QT-Media-Id` / `X-QT-Sha256` / `X-QT-Trace-Id`。
 *
 * `#50` 懒下载还没完时后端回 **`202 {state:'pending'}`**(JSON,不是图) ——
 * 这时 `blob` 为 `null`、`pending` 为 `true`,调用方该轮询本端点或等 `message` 事件的 `media[].state`。
 */
export interface BinaryResult {
  blob: Blob | null
  mediaId: string | null
  sha256: string | null
  traceId: string
  contentType: string
  /** 202:懒下载未完成(#50) */
  pending: boolean
}

/** 二进制端点(截图、媒体、导出流);连同 `X-QT-Media-Id`/`X-QT-Sha256` 一起回 */
export async function requestBinary(path: string, opts: RequestOptions = {}): Promise<BinaryResult> {
  const localTrace = ulid()
  const res = await fetchAgent(buildUrl(path, opts.query), {
    method: opts.method ?? 'GET',
    headers: { 'X-Trace-Id': localTrace, 'X-QT-Api-Min': API_MIN_VERSION },
    signal: opts.signal,
  })
  const traceId = res.headers.get('X-QT-Trace-Id') || localTrace
  if (!res.ok) {
    // 错误分支后端回的是 JSON 信封(00 §10),把 code/message 原样交给页面
    const env = await readEnvelope(res)
    const code = env.code || statusToCode(res.status)
    const errorTrace = env.trace_id || traceId
    traceResponse(opts.method ?? 'GET', path, res.status, code, errorTrace)
    const detail = env.error ?? {
      message: `取二进制失败(HTTP ${res.status})`, retryable: res.status >= 500, needs_human: false,
    }
    throw new ApiFailure(code, res.status, errorTrace, detail, env)
  }
  const contentType = res.headers.get('Content-Type') ?? ''
  // #50 的 `202 {state:'pending'}`:懒下载还没完,不是图
  const pending = res.status === 202 || contentType.includes('application/json')
  traceResponse(opts.method ?? 'GET', path, res.status, pending ? 'PENDING' : 'OK', traceId)
  return {
    blob: pending ? null : await res.blob(),
    mediaId: res.headers.get('X-QT-Media-Id'),
    sha256: res.headers.get('X-QT-Sha256'),
    traceId,
    contentType,
    pending,
  }
}

/** 只要图本身的场合(拿不到就是异常);要 `media_id`/`sha256` 请用 `requestBinary` */
export async function requestBlob(path: string, opts: RequestOptions = {}): Promise<Blob> {
  const r = await requestBinary(path, opts)
  if (!r.blob) {
    throw new ApiFailure('NOT_READY', 202, r.traceId, {
      message: '媒体仍在下载中,请稍后重试', reason: 'media_pending', retryable: true, needs_human: false,
    })
  }
  return r.blob
}

/** 新幂等键:默认自动 ULID(01 §2.7.5) */
export function newIdempotencyKey(): string {
  return ulid()
}
