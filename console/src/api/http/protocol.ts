import type { ApiError, Envelope } from '../types'

/**
 * 控制台所需的最低 API 次版本(02 §3.8)。
 * 🔴 取值唯一出处 = `docs/07` `[api] api_version="1.0"`(= 02 §3.9 配置总表同一行)。
 * 凭空往高写会让**每个**请求被 middleware 判 `426 UPGRADE_REQUIRED`(E-01)。
 */
export const API_MIN_VERSION = '1.0'

/**
 * Agent 源:浏览器形态(Vite dev / 真机 Edge 预览)用同源相对路径 `/api/v1`,由 dev 代理转发;
 * Electron 形态由 preload 暴露 `qt.endpoint.agent`(正式包来自认证管道,开发包可用回环配置;主进程只对该源注入令牌、
 * CSP 也只放行该源),渲染进程据此拼**绝对**地址。2026-10-10 真实链路实测:Electron 里若仍用相对路径,请求会落到
 * 页面来源(Vite 5313 或 file://),被 CSP `connect-src` 整体拒绝,桌面壳一条 API 都发不出去。
 * 17610 被主进程 webRequest 阻断(R-07/§11.19),这里永远不会拼它。
 */
export function agentOrigin(): string {
  if (typeof window === 'undefined') return ''
  const o = window.qt?.endpoint?.agent
  return typeof o === 'string' && /^https?:\/\/[^/]+$/.test(o) ? o : ''
}
export const AGENT_BASE = `${agentOrigin()}/api/v1`

export class ApiFailure extends Error {
  constructor(
    readonly code: string,
    readonly status: number,
    readonly traceId: string,
    readonly detail: ApiError,
    /**
     * 原始信封。`409 IDEMPOTENT_REPLAY` 时 #28 的响应体仍是完整 `CommandResult`(02 §3.4 #28 / B-06),
     * 页面可从这里取首次结果显示,不必再发一次。
     */
    readonly envelope: Envelope<unknown> | null = null,
  ) {
    super(detail.message || code)
    this.name = 'ApiFailure'
  }

  /** 错误提示末尾显示 trace_id 前 8 位,方便对日志(01 §2.5) */
  get traceShort(): string {
    return this.traceId.slice(0, 8)
  }

  get reason(): string | null {
    return this.detail.reason ?? null
  }
}

export interface RequestOptions {
  method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'
  query?: Record<string, unknown>
  body?: unknown
  /** 写类指令的幂等键;**并进 body 的 `idempotency_key`**(不传则不带) */
  idempotencyKey?: string
  signal?: AbortSignal
  /** 期望二进制(截图/媒体/导出流) */
  raw?: boolean
}

export interface HttpHooks {
  /** 401:让主进程经命名管道重取令牌;返回 true 表示可以重放一次 */
  onUnauthorized?: () => Promise<boolean | number>
  /** 仍然 401 时切门禁 */
  onTokenLost?: (revision?: number) => void | Promise<void>
  /** 收到响应头里的 api 版本 */
  onApiVersion?: (v: string) => void
  /** 426:版本协商不通过(02 §3.8)——要给出明确 UI 提示,不能只弹一句「请求失败」 */
  onUpgradeRequired?: (info: { needMin: string; serverVersion: string | null; message: string }) => void
  /**
   * #82 drain 之后**所有写操作**都会 `503` `reason=draining`(backend-api-2 §6)。
   * `true` = 刚撞上排空;`false` = 写操作又成功了(Agent 重启后自动恢复)。
   * 🔴 后端**没有 undrain 端点**,所以这个状态只能靠「写操作又通了」来解除,不能本地拦请求。
   */
  onDraining?: (draining: boolean) => void
}

export let hooks: HttpHooks = {}

export function configureHttp(h: HttpHooks): void {
  hooks = { ...hooks, ...h }
}

/** 最近一次请求的 trace_id(成功响应带 `trace_id` 时用服务端的,否则回落本地 ULID) */
export interface TraceEntry {
  at: string
  method: string
  path: string
  status: number
  code: string
  traceId: string
}

const TRACE_MAX = 50
const traces: TraceEntry[] = []

/** 撞上过 `503 draining` 的写端点路径(见 `perform()` 里的说明) */
export const drainingPaths = new Set<string>()

export function recordTrace(e: TraceEntry): void {
  traces.unshift(e)
  if (traces.length > TRACE_MAX) traces.length = TRACE_MAX
}

/** 「复制 trace」与本地日志用(总控裁决⑤:成功响应带 `trace_id`,客户端保留) */
export function recentTraces(): readonly TraceEntry[] {
  return traces
}

export function lastTraceId(): string {
  return traces[0]?.traceId ?? ''
}

export function buildUrl(path: string, query?: Record<string, unknown>): string {
  const url = path.startsWith('http') ? path : `${AGENT_BASE}${path}`
  if (!query) return url
  const qs = new URLSearchParams()
  for (const [k, v] of Object.entries(query)) {
    if (v === undefined || v === null || v === '') continue
    if (Array.isArray(v)) v.forEach((x) => qs.append(k, String(x)))
    else qs.append(k, String(v))
  }
  const s = qs.toString()
  return s ? `${url}${url.includes('?') ? '&' : '?'}${s}` : url
}

export function sleep(ms: number): Promise<void> {
  return new Promise((r) => setTimeout(r, ms))
}

export function isPlainObject(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null && !Array.isArray(v)
}

/**
 * 幂等键并进 body(02 §3.4 #2/#28/#43)。
 * body 里已经写了 `idempotency_key` 就不覆盖(#28/#36 是调用方自己给的那把键)。
 */
export function withIdempotencyKey(body: unknown, key?: string): unknown {
  if (!key) return body
  if (body === undefined) return { idempotency_key: key }
  if (!isPlainObject(body)) return body
  return body.idempotency_key === undefined ? { ...body, idempotency_key: key } : body
}

const httpCodes = new Map<number, string>([
  [400, 'INVALID_ARGS'], [401, 'UNAUTHORIZED'], [403, 'FORBIDDEN'], [404, 'TARGET_NOT_FOUND'],
  [409, 'RESOURCE_EXHAUSTED'], [413, 'INVALID_ARGS'], [426, 'UPGRADE_REQUIRED'], [429, 'RATE_LIMITED'],
  // R-02:507 单独识别为 DISK_FULL,绝不当 500/INTERNAL 自动重试
  [507, 'DISK_FULL'], [503, 'NOT_READY'],
])

/** HTTP 状态 → 结果码(00 §10 / 02 §3.4) */
export function statusToCode(status: number): string {
  return httpCodes.get(status) ?? 'INTERNAL'
}

export async function readEnvelope(res: Response): Promise<Envelope<unknown>> {
  const text = await res.text()
  if (!text) return { ok: res.ok }
  try {
    const parsed = JSON.parse(text) as Record<string, unknown>
    // 后端全局异常处理器缺位时 FastAPI 回 `{"detail":"Not Found"}`(不是 00 §10 信封)——
    // 归一成信封,页面才能拿到人话而不是「请求失败」四个字。
    if (!res.ok && typeof parsed.detail === 'string' && parsed.ok === undefined) {
      return { ok: false, error: { message: parsed.detail, retryable: false, needs_human: false } }
    }
    return parsed as Envelope<unknown>
  } catch {
    return { ok: false, error: { message: text.slice(0, 500), retryable: false, needs_human: false } }
  }
}

export interface Attempted {
  res: Response
  env: Envelope<unknown>
  traceId: string
  serverTrace: string
}
