/* ── 邮件 ── */

export interface MailRouteStatus {
  route_id: string
  channel: string | null
  account_id: string | null
  scope: string
  /** #56 逐字:`route:{id,channel,account_id,outbound_template_id,inbound_template_id}` */
  route?: {
    id: string
    channel: string | null
    account_id: string | null
    outbound_template_id?: string | null
    inbound_template_id?: string | null
  }
  inbound: {
    protocol_configured: 'imap' | 'pop3'
    protocol_active: 'imap' | 'pop3'
    fallback: { since_at: string; reason: string } | null
    folders: { name: string; uidvalidity: number; last_uid: number }[]
    last_success_at: string | null
    last_error?: string | null
    idle_supported: boolean
    consecutive_failures: number
    quota: { used_mb: number; limit_mb: number; source: 'server' | 'estimate' }
  }
  outbound: {
    queued: number
    retrying: number
    dead: number
    last_sent_at: string | null
    consecutive_failures: number
    rate_per_min: number
  }
  cleanup: { last_run_at: string | null; last_status: string; archived_mb: number; next_run_at: string | null }
}

export interface MailStatus {
  enabled: boolean
  routes: MailRouteStatus[]
}

/**
 * #56 不带 `route_id` 时应回 `{enabled, routes:[…]}`;后端当前把它做成了列表端点
 * (`{ok:true, data:[…]}`)。两形都接住,免得 P-MAIL 因为多一层数组白屏。
 */
export function normalizeMailStatus(raw: unknown): MailStatus {
  if (Array.isArray(raw)) return { enabled: raw.length > 0, routes: raw as MailRouteStatus[] }
  const o = (raw ?? {}) as Partial<MailStatus> & { route?: MailRouteStatus }
  if (Array.isArray(o.routes)) return { enabled: o.enabled !== false, routes: o.routes }
  if (o.route) return { enabled: o.enabled !== false, routes: [o.route] }
  return { enabled: o.enabled === true, routes: [] }
}

/**
 * `#58 GET /mail/inbox` 的行。🔴 键集以 backend-api-4 §1 P-1 的出参视图为准
 * (时间一律 ISO `*_at`、`id` 为字符串、**列表不含 `body_text`**,详情 `#59` 才给)。
 * 这里只列页面真正用到的键;后端那张表还有 `mailbox`/`uid`/`attach_json` 等库列,用到再补。
 */
export interface MailInboxRow {
  id: string
  received_at: string
  /** 派生列:`default` / `qidian|qq|wechat` / `<account_id>` —— **scope 名,不是中文显示名** */
  route: string | null
  route_id?: number | string | null
  from_addr: string
  subject: string
  status: string
  reason?: string | null
  trace_id?: string | null
  req_id?: string | null
  /**
   * ⚠️ **后端没有这个键**(`mail_inbox` 无此列,02 也没写它的算法;回执其实是 `mail_outbox` 里
   * `ref_inbox_id=… AND kind='receipt'` 的行)。定义与出处**待裁决**,在那之前一律当它不存在:
   * 页面显示处必须做空值兜底,不许依赖它。
   */
  receipt_status?: string | null
  /** 派生列:`archived_path`/`archived_ms` 任一非空即真(01 §2.7.8「是否已归档」) */
  archived?: boolean
  date_at?: string | null
  confirm_expires_at?: string | null
  archived_at?: string | null
  deleted_at?: string | null
  sig_ok?: boolean | null
  to_addrs?: string | null
  attach_cnt?: number | null
}

/** `#59 GET /mail/inbox/{id}` = `#58` 的行 **+ `body_text`**,其余一字不差(backend-api-4 §1 P-1) */
export interface MailInboxDetail extends MailInboxRow {
  /** 正文只在详情下发;列表端点一律不带(02 #58 逐字) */
  body_text?: string | null
  template_alias?: string
  parsed?: {
    op: string
    args: Record<string, string>
    args_digest?: string
    target?: string
    req_id?: string
    nonce?: string
    sig_ok?: boolean
  }
  result?: { code: string; cost_ms: number }
}

/**
 * `#61 GET /mail/outbox` 的行(13 键)。键集出处 = 01 §2.7.8 发件队列逐字
 * `kind/to/subject/status/attempts/next_attempt_at/last_error/ref`,
 * 加 `id`/`route_id`/`route`/`created_at`/`sent_at`(backend-api-4 §1 P-1)。
 * 🔴 不下发正文(`body_text`/`body_html`)与 `smtp_response`/`dedup_key` 等库列。
 */
export interface MailOutboxRow {
  id: string
  kind: string
  to: string
  subject: string
  status: string
  attempts: number
  /** ISO;`next_attempt_ms=0`(DDL 默认 = 没有下次)后端回 `null`,不回 1970 */
  next_attempt_at?: string | null
  /** C-42 的排序列 */
  created_at?: string | null
  sent_at?: string | null
  /** 派生列,同 `#58`:scope 名,不是中文显示名 */
  route?: string | null
  route_id?: number | string | null
  last_error?: string | null
  /** 派生:`ref_trace_id` → `ref_message_id` → `str(ref_inbox_id)`,都空则 `null` */
  ref?: string | null
}

export interface MailCleanupRow {
  id: string
  at: string
  deleted: number
  archived: number
  status: string
  error?: string | null
}

/**
 * 待确认危险指令(02 #68b)。
 * 🔴 出参逐字八键 —— **没有** `confirm_via` / `confirm_nonce`(v1 无此列,R6-7/R6-25)。
 */
export interface PendingConfirm {
  id: string
  op: string
  from_addr: string
  account_id: string | null
  args_digest: string
  created_at: string
  expires_at: string
  /** 服务端算,前端不自己减(时钟不一致会把已过期的显示成还能批) */
  remaining_ttl_s: number
}
