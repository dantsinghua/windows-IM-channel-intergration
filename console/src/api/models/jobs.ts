import type { ResultCode, Channel } from '@/i18n/zh-CN/codes'
import type { ApiError } from '../types'

/* ── 指令与结果(00 §7.2/§7.3) ── */

export interface CommandResult {
  ok: boolean
  code: ResultCode | string
  data?: Record<string, unknown> & {
    shots?: { before?: string; after?: string }
    needs_review?: boolean
    message_id?: string
    confirmed_by?: string
    confirm_ms?: number
  }
  cost_ms: number
  trace_id: string
  source?: string
  state_before?: string
  state_after?: string
  error?: ApiError
}

/**
 * #28/#29 的 `202` 受理体(R6-53):同步等待超 `[api] http_sync_max_wait_ms` 或 `async:true`。
 * 结果随后走 `command_done` 事件与 #31。
 */
export interface CommandAccepted {
  ok: true
  accepted: true
  pending?: boolean
  trace_id: string
}

/** #28/#29 的两种正常回包 */
export type CommandOutcome = CommandResult | CommandAccepted

export function isCommandAccepted(o: CommandOutcome): o is CommandAccepted {
  return (o as CommandAccepted).accepted === true && (o as CommandResult).code === undefined
}

export interface CapabilityDef {
  op: string
  kind: 'read' | 'write' | 'admin'
  channels: Record<Channel, 'supported' | 'unsupported' | 'not_applicable'>
  args_schema: JsonSchema
  result_schema?: JsonSchema
  danger: boolean
  confirmable: boolean
}

export interface JsonSchema {
  type?: string
  title?: string
  description?: string
  properties?: Record<string, JsonSchema>
  required?: string[]
  enum?: (string | number)[]
  default?: unknown
  items?: JsonSchema
  minimum?: number
  maximum?: number
}

/* ── 异步作业(§11.21 [JOB]) ── */

export type JobState = 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'expired'

export interface Job {
  job_id: string
  kind: string
  state: JobState
  progress: number
  result?: Record<string, unknown> & { freed_mb?: number; download_url?: string }
  error?: { code: string; message: string }
  /** 02 #107 定死 `*_at`(ISO 8601 带时区偏移,00 §6「API/事件时间一律 ISO」) */
  created_at?: string
  updated_at?: string
  expires_at?: string
  /**
   * @deprecated 一次性兼容:后端当前下发 epoch 毫秒 `*_ms`(S-05,后端侧会改成 `*_at`)。
   * **后端改完即删这三键与 `normalizeJob()`。**
   */
  created_ms?: number
  updated_ms?: number
  expires_ms?: number
  actor?: string | null
  attempt_count?: number
  params?: Record<string, unknown>
  account_id?: string | null
}

function msToIso(ms: number | undefined): string | undefined {
  return typeof ms === 'number' && Number.isFinite(ms) ? new Date(ms).toISOString() : undefined
}

/** S-05 的一次性兼容:`created_ms/updated_ms/expires_ms` → ISO `*_at`(后端改完删除) */
export function normalizeJob(j: Job): Job {
  return {
    ...j,
    created_at: j.created_at ?? msToIso(j.created_ms),
    updated_at: j.updated_at ?? msToIso(j.updated_ms),
    expires_at: j.expires_at ?? msToIso(j.expires_ms),
  }
}

/* ── 工作流 ── */

export interface WorkflowDef {
  id: string
  name: string
  version: number
  steps: number
  enabled: boolean
  schedule_cron?: string | null
  last_run_at?: string | null
  yaml?: string
  inputs?: { key: string; label: string; required?: boolean }[]
}

export interface WorkflowStep {
  step_id: string
  name: string
  op: string
  args_digest?: string
  code?: string
  state_before?: string
  state_after?: string
  cost_ms?: number
  status: string
  shot?: string | null
  needs_human?: boolean
}

export interface WorkflowRun {
  run_id: string
  workflow: string
  status: string
  account_ids: string[]
  started_at?: string
  finished_at?: string | null
  steps: WorkflowStep[]
}
