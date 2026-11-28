import { post } from './post'
import type { Channel } from '@/i18n/zh-CN/codes'
import { requestEnvelope, requestCommand, request, requestList, requestBinary, newIdempotencyKey } from '../http'
import type { CapabilityDef, CommandOutcome, CommandResult, DeviceProfileTemplate, Job, WorkflowDef, WorkflowRun, ResourcePool, MetricsSnapshot } from '../types'

/* ───────────────── 指令 / 能力 ───────────────── */
interface CommandInput {
  op: string
  args: Record<string, unknown>
  idempotency_key?: string
  confirm?: boolean
}

export const commandsApi = {
  /** #21 全局能力目录 */
  capabilities: (channel?: Channel) =>
    requestEnvelope<CapabilityDef[]>('/capabilities', { query: channel ? { channel } : undefined })
      .then((env) => ({
        items: (env.data as CapabilityDef[]) ?? [],
        version: (env.capabilities_version as string) ?? '',
      })),
  /**
   * #28 单账号指令。
   * 🔴 走 `requestCommand`(不是 `request`):`200 + ok:false + 业务结果码` 是**正常业务结果**,
   * 要把完整 `CommandResult` 交给页面;同步等待超 `http_sync_max_wait_ms` / `async:true` 时
   * 回 `202 {ok:true, trace_id, accepted:true, pending?}`(R6-52/R6-53),用 `accepted` 判别。
   */
  run: (accountId: string, body: CommandInput & {
    timeout_ms?: number
    async?: boolean
  }) => requestCommand<CommandOutcome>(`/accounts/${accountId}/commands`, {
    method: 'POST', body, idempotencyKey: body.idempotency_key,
  }),
  /** #29 直发(等价 #28 且 `confirm` 恒 true) */
  send: (accountId: string, body: {
    session: string
    text?: string
    image_ref?: string
    file_ref?: string
    idempotency_key: string
    timeout_ms?: number
  }) => requestCommand<CommandOutcome>(`/accounts/${accountId}/send`, {
    method: 'POST', body, idempotencyKey: body.idempotency_key,
  }),
  /** #31 按 trace_id 回查一条指令与结果 */
  get: (accountId: string, traceId: string, options: { signal?: AbortSignal } = {}) =>
    request<{ command: Record<string, unknown>; result: CommandResult }>(
      `/accounts/${accountId}/commands/${traceId}`, { signal: options.signal },
    ),
  /** #36 广播:必须显式勾选账号,没有「全部」 */
  broadcast: (body: CommandInput & {
    account_ids: string[]
    idempotency_key: string
  }) => requestCommand<{ broadcast_id: string; results: Record<string, CommandResult> }>(
    '/broadcast/commands', { method: 'POST', body, idempotencyKey: body.idempotency_key },
  ),
  /**
   * #37 广播汇总回查。🔴 `results`/`counts` **只含当前令牌有权的账号**(受限令牌看到的 `total`
   * 会比发起时小,这是有意的,backend-api-2 §6)—— 界面别把它当「有账号丢了」。
   */
  broadcastGet: (broadcastId: string) =>
    request<{
      broadcast_id: string
      op: string
      actor?: string
      submitted_at?: string
      counts: { total: number; ok: number; failed: number }
      results: Record<string, CommandResult>
    }>(`/broadcast/${broadcastId}`),
  /** #24 机型档案库(字段名统一 `profile_key`,带 `release/weight`) */
  deviceProfiles: () => requestList<DeviceProfileTemplate>('/device-profiles/templates'),
}

/* ───────────────── 导出产物(#52) ───────────────── */
export const exportsApi = {
  /**
   * #52 导出作业状态。`download_url` 是**相对路径**(`/api/v1/exports/<job_id>/file`),
   * `status !== 'succeeded'` 时它是 `null`;`expires_at` 后端当前恒 `null`(交接 §7-6,待补写点)。
   * 只许取本人作业:非 admin 取别人的 `403 job_not_owned`。
   */
  status: (jobId: string) =>
    request<{
      job_id: string
      kind: string
      status: string
      rows: number | null
      bytes: number | null
      download_url: string | null
      expires_at: string | null
    }>(`/exports/${jobId}`),
  /** #52 取产物本体(二进制;后端对 `file_path` 做了 realpath 越界防护,越界 `403 path_escape`) */
  file: (jobId: string) => requestBinary(`/exports/${jobId}/file`),
}

/* ───────────────── 异步作业(§11.21 [JOB]) ───────────────── */
export const jobsApi = {
  get: (jobId: string) => request<Job>(`/jobs/${jobId}`),
  cancel: (jobId: string) => post<{ ok: boolean }>(`/jobs/${jobId}/cancel`),
}

/* ───────────────── 工作流 ───────────────── */
export const workflowsApi = {
  list: () => requestList<WorkflowDef>('/workflows'),
  get: (id: string) => request<WorkflowDef>(`/workflows/${id}`),
  /** #43 `{args, idempotency_key?}` → `202 {run_id}`;幂等键进 **body**(E-02) */
  run: (id: string, body: { args: Record<string, unknown>; account_ids: string[] }) =>
    request<{ run_id: string }>(`/workflows/${id}/run`, { method: 'POST', body, idempotencyKey: newIdempotencyKey() }),
  getRun: (runId: string) => request<WorkflowRun>(`/workflows/runs/${runId}`),
  cancelRun: (runId: string) => post<{ ok: boolean }>(`/workflows/runs/${runId}/cancel`),
}

/* ───────────────── 资源 / 监控 ───────────────── */
export const resourcesApi = {
  get: () => request<ResourcePool>('/resources'),
  /** 本期只取快照;`&since=-24h&resolution=` 时间序列是 M6(R6-17) */
  metrics: (q?: { scope?: string; subject?: string }) =>
    request<MetricsSnapshot>('/system/metrics', { query: { ...(q ?? {}), snapshot: 1 } }),
  calibrate: (apply: boolean) =>
    post<{ job_id?: string; suggestions?: Record<string, number> }>('/resources/calibrate', { apply }),
  /** #109 即时全量**本地**清理;202 {job_id},绝不删远端邮件 */
  cleanupRun: () => post<{ job_id: string }>('/system/cleanup/run'),
  /**
   * #70 新增向导预检。
   * 🔴 总控裁决③:`can_add` 是 **bool**(「这个通道现在还能不能再加一个」);
   * #69 `ResourcePool.can_add` 才是**数量**,同名不同义,不要互相赋值。
   */
  precheck: (channel: Channel) =>
    post<{ can_add: boolean; reason?: string; alternatives?: unknown[] }>('/resources/precheck', { channel }),
}
