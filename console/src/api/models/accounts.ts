import type { Channel, AccountState, Severity } from '@/i18n/zh-CN/codes'
import type { MetricsSnapshot } from './system'

/* ── Account(00 §7.1;02「Account 序列化」R6-4) ── */

export type SessionResetPhase = 'waiting_native' | 'barrier_ready' | 'complete' | 'blocked'

export interface AccountSessionResetStatusData {
  channel_status?: {
    native_state: 'online' | 'offline' | 'unknown'
    native_checked_at?: number | null
    heartbeat_published_at?: number | null
    heartbeat_fresh: boolean
    intake_ready: boolean
    errors: Record<string, string>
  }
  available: boolean
  account_id: string
  connection_state?: 'not_connected' | 'account_not_bound'
  workbench_id?: string
  account_uid?: string
  account_epoch?: number
  reset?: {
    reset_id: string
    phase: SessionResetPhase
    account_epoch: number
    snapshot_hash: string | null
    snapshot: {
      account_epoch: number
      snapshot_at?: number
      published_source_highwater?: number
      peers?: Record<string, {
        source_watermark: number
        receiver_fence_id: string
        receiver_fence_version: number
        min_control_version: number
      }>
      unresolved_history?: unknown[]
      old_native_tasks_running?: boolean | number
      pending_inbound_count?: number
      pending_echo_count?: number
    } | null
    code?: string | null
  } | null
}

export interface AccountRuntime {
  kind?: 'redroid' | 'napcat' | 'wechat_pc'
  container?: string
  adb_port?: number
  stream_port?: number
  ws_port?: number
  http_port?: number
  wechat_version?: string
  wxkey_dll?: string
  [k: string]: unknown
}

export interface Account {
  id: string
  channel: Channel
  host: 'wsl' | 'windows'
  label: string
  state: AccountState
  /** 库列为 NULL 时信封给空串(R6-53) */
  state_code: string
  state_reason: string
  /**
   * R6-4:INTEGER 毫秒,**仅 state=error 时非空**,离开 error 即 null。
   * 「已故障 N 分钟」与强制释放按钮灰态的唯一判据;控制台不读 account_runtime 库列。
   */
  error_since_ms: number | null
  enabled: boolean
  auto_recover: boolean
  deleted_ms: number | null
  runtime: AccountRuntime
  identity?: Record<string, unknown>
  login?: { mode: 'password' | 'qrcode' | 'manual'; credential_ref?: string | null; remember: boolean }
  capabilities: string[]
  quota_mb: number
  self_nick?: string
  self_uid?: string
  /** 微信专有(R-23);非微信恒 null */
  wxid?: string | null
  merged_into?: string | null
  created_at?: string
  updated_at?: string
  last_seen_at?: string | null
  /* 🔴 总控裁决④:**不带 `settings` 子对象** —— 账号级设置只经 #22 `PATCH /accounts/{id}/settings` 写,
     `auto_recover`/`quota_mb` 等已在本对象顶层;详情页不要指望这里有一份完整设置树。 */
}

/* ── 等人提示(#15 GET /accounts/{id}/prompt) ── */

export interface Prompt {
  kind: string | null
  text?: string
  /** 只渲染到 <img>,不落盘、不进环形缓冲、不进日志(§6-10) */
  qrcode_png_b64?: string
  expires_at?: string
  countdown_s?: number
}

/* ── 资源池(00 §7.6) ── */

export interface WechatSlots {
  used: number
  max: number
  /** 在线的 wxNN */
  holder: string
  /** 正在切给谁;**无 pending 时为空串**,判据用非空串、不用 != null(R-04/§11.18) */
  pending: string
  pending_expires_at: string | null
  /** R6-6:该 pending 那一次登录尝试的 ls_+ULID;无 pending 时 "" */
  pending_login_session_id: string
}

export interface ResourcePool {
  pools: {
    wsl: { total_mb: number; reserved_mb: number; used_mb: number; free_mb: number }
    windows: {
      total_mb: number
      reserved_mb: number
      wechat_mb: number
      wechat_slots: WechatSlots
      status?: string
      wechat_enabled?: boolean
    }
  }
  /** 采不到时后端给 `null`,不编造(#77 同规则) */
  realtime: { wsl_anon_mb: number | null; win_available_mb: number | null }
  quota_mb: Record<Channel, number>
  can_add: Record<Channel, number>
  accounts?: { id: string; anon_mb: number; current_mb: number; cpu_pct: number }[]
  accounts_by_channel?: Record<string, number>
  metrics_snapshot?: MetricsSnapshot
}

/* ── 消息(00 §7.4) ── */

export interface MessageMedia {
  ref: string
  sha256?: string
  mime?: string
  size?: number
  kind: 'image' | 'voice' | 'file' | 'video'
  state: 'pending' | 'ready' | 'skipped_oversize' | 'failed'
}

/**
 * 企点引用回复的引用对象(00 §7.4 `reply`,R6-116)。对象内各键恒在;
 * `state='unparsed'` 时其余全部 null。`text` 是客户端摘要,可能被截断。
 */
export interface MessageReply {
  state: 'ok' | 'unparsed'
  text: string | null
  sender: { id: string | null; name: string | null }
  ts: string | null
  source_msg_seq: string | null
  source_msg_uid: string | null
  source_ext_msg_id: string | null
  resolved_message_id: string | null
}

export interface Message {
  id: string
  ext_msg_id?: string
  account_id: string
  channel: Channel
  session: Pick<SessionRow, 'id' | 'name' | 'kind'>
  dir: 'in' | 'out'
  type: 'text' | 'image' | 'voice' | 'file' | 'video' | 'system' | 'unknown'
  state: 'SENDING' | 'DELIVERED' | 'UNCONFIRMED' | 'FAILED'
  text: string | null
  text_len: number
  fingerprint?: string
  media: MessageMedia[]
  sender: { id: string; name: string | null }
  self: boolean
  /** 出向追溯(02 #48) */
  confirmed_by?: string | null
  trace_id?: string | null
  ts: string
  received_at: string
  source: string
  revoked: boolean
  raw_ref?: string | null
  needs_review?: boolean
  /** 引用对象(R6-116):`GET /messages` 与 WS `message` 事件同形、落库;无引用为 null */
  reply?: MessageReply | null
  /**
   * 事件专属、**不落库**的三字段(00 §7.4,R6-49)。
   * 只在 WS `message` 事件前插的行上存在;`GET /messages` 不带 —— 重拉后消失是预期行为。
   */
  lag_s?: number
  late?: boolean
  origin?: 'rpa' | 'external'
  /**
   * #53 语音转文字的回写(backend-api-2 §1)。
   * `text_source='asr'` 时 `text` 才是转写出来的;否则转写只落在 `asr_text` 里,不覆盖原文。
   */
  asr_text?: string | null
  asr_state?: 'pending' | 'done' | 'failed' | null
  text_source?: string | null
}

export interface SessionRow {
  id: string
  account_id: string
  channel: Channel
  name: string
  kind: 'group' | 'private'
  /** 🔴 总控裁决②:会话最后消息时间字段名 = `last_msg_at`(ISO 8601 带时区偏移,00 §7) */
  last_msg_at?: string | null
  /**
   * @deprecated 一次性兼容:后端若仍下发 `last_ts` 则映射到 `last_msg_at`。
   * **后端改完即删本键与 `normalizeSession()` 里的那一行。**
   */
  last_ts?: string | null
  unread?: number
  native_id?: string | null
  msg_count?: number | null
  member_count?: number | null
  muted?: boolean
  capture_text?: boolean | null
  retention_days?: number | null
}

/** 裁决②的一次性兼容映射:`last_ts` → `last_msg_at`(后端改完删除) */
export function normalizeSession(row: SessionRow): SessionRow {
  if (row.last_msg_at === undefined && row.last_ts !== undefined) {
    return { ...row, last_msg_at: row.last_ts }
  }
  return row
}

/* ── 事件(00 §7.5) ── */

export type EventKind =
  | 'message' | 'account_state' | 'command_done' | 'workflow'
  | 'alert' | 'resource' | 'mail' | 'net' | 'job'

export interface AlertPayload {
  code: string
  severity: Severity
  state: 'firing' | 'resolved'
  subject: string
  title: string
  message: string
  hint_actions: string[]
  first_seen_at: string
  last_seen_at: string
  count: number
  evidence?: Record<string, unknown>
}

export interface QtEvent<P = unknown> {
  event: EventKind
  ts: string
  seq: number
  /** WS 订阅时的服务端 seq 分界；旧服务端可能缺失，不能据此猜测实时通知。 */
  replayed?: boolean
  trace_id?: string
  account_id?: string
  channel?: Channel
  payload: P
}

export interface AccountStatePayload extends Pick<Account,
  'state' | 'state_code' | 'state_reason' | 'error_since_ms'
  | 'enabled' | 'runtime' | 'capabilities' | 'self_uid' | 'self_nick'> {
  prompt?: Prompt
  /** 标识**一次登录尝试**;非登录态为 null(N-3) */
  login_session_id?: string | null
  /** 软删后的时间;有值表示该号已从列表移除 */
  deleted_at?: string | null
}
