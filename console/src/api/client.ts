/**
 * 控制台视角的 `/api/v1` 端点清单(01 §3;端点名以 02 §3.4 为准)。
 * 路径与入参逐字按 02 写,页面只调这里、不自己拼 URL。
 */
import { post } from './clients/post'
import type { Channel } from '@/i18n/zh-CN/codes'
import { requestList, request, newIdempotencyKey, requestBinary } from './http'
import type { Account, AccountSessionResetStatusData, Prompt, Message, SessionRow } from './types'

/* ───────────────── 账号 ───────────────── */
type WechatUplinkStatus = { account_id: string; enabled: boolean }

export const accountsApi = {
  /**
   * #1;微信档案列表 = `?channel=wechat&include_stopped=true`(C-01/C-40)。
   *
   * 🔴 **C-42 分页已铺到本端点**(backend-api-3 §1②):`?since&until&limit&cursor` → `{data, next_cursor}`,
   * `next_cursor` **仅在本页满 `limit` 时非空**;`cursor` 是 G-16 的 opaque 串,客户端**只能透传不能构造**。
   * 🔴 **默认排序 = `created_ms` 降序**(同上 §7-8;C-42 的游标要求排序列 = 游标里的 `ts_ms`)——
   * 因此**客户端不再自己排一遍**,页面只做「按通道分组」这种展示层分桶。
   */
  list: (q?: Pick<MessageQuery, 'since' | 'until' | 'limit' | 'cursor'> & {
    channel?: Channel; state?: string; enabled?: boolean; include_stopped?: boolean
  }) => requestList<Account>('/accounts', { query: q as Record<string, unknown> }),

  get: (id: string) => request<Account>(`/accounts/${id}`),

  getWechatUplink: (id: string, signal?: AbortSignal) =>
    request<WechatUplinkStatus>(`/accounts/${encodeURIComponent(id)}/wechat-uplink`, { signal }),
  setWechatUplink: (id: string, enabled: boolean, signal?: AbortSignal) =>
    request<WechatUplinkStatus>(`/accounts/${encodeURIComponent(id)}/wechat-uplink`, { method: 'PUT', body: { enabled }, signal }),

  sessionResetStatus: (id: string, options: { signal?: AbortSignal } = {}) =>
    request<AccountSessionResetStatusData>(`/accounts/${encodeURIComponent(id)}/session-reset`, { signal: options.signal }),
  /**
   * #2 `{channel,label,profile_key?,login:{mode,account?,secret?,remember?}}`。
   * 🔴 幂等键进 **body 的 `idempotency_key`**(02 §3.4 #2 入参列 / R6-54);不带 ⇒ `400 INVALID_ARGS`
   * `reason=idempotency_key_required`(E-02)。
   */
  create: (body: {
    channel: Channel
    label: string
    profile_key?: string
    login: { mode: 'password' | 'qrcode' | 'manual'; account?: string; secret?: string; remember?: boolean }
  }) => request<Account>('/accounts', { method: 'POST', body, idempotencyKey: newIdempotencyKey() }),

  patch: (id: string, body: Record<string, unknown>) =>
    request<Account>(`/accounts/${id}`, { method: 'PATCH', body }),

  start: (id: string) => post<{ state: string }>(`/accounts/${id}/start`),
  stop: (id: string) => post<{ state: string }>(`/accounts/${id}/stop`, { graceful: true }),
  restart: (id: string) => request<{ state: string }>(`/accounts/${id}/restart`, { method: 'POST', signal: AbortSignal.timeout(15_000) }),
  enable: (id: string) => post<{ state: string }>(`/accounts/${id}/enable`),
  disable: (id: string) => post<{ state: string }>(`/accounts/${id}/disable`, { graceful: true }),
  /** #7:**恒软删、无 `keep_data`**(R-11);`confirm` = 当前 label */
  softDelete: (id: string, confirmLabel: string) =>
    request<{ deleted: boolean; data_kept: boolean }>(`/accounts/${id}`, {
      method: 'DELETE',
      query: { confirm: confirmLabel },
    }),
  /**
   * #8 账号彻底删除(danger,admin 级)。
   * 🔴 `confirm` 要**逐字等于账号 id**(手输,不是勾选);须先 #7 软删,否则 `409 not_soft_deleted`。
   * 回 `202 {job_id}` —— 进度与结果一律走 `#107 GET /jobs/{job_id}`;
   * 一旦 `params.irreversible_since_ms` 出现就**进了不可逆阶段**,取消按钮要灰掉
   * (点了也是 `409 NOT_CANCELLABLE`,backend-api-2 §6)。
   */
  purge: (id: string) => post<{ job_id: string }>(`/accounts/${id}/purge`, { confirm: id }),
  /**
   * #16 登出。🔴 **按通道分界**(backend-api-2 §3,页面要分别提示,不许一律「登出失败」):
   * - 微信 = 经 WinAgent 真登出 → `202 {account_id, via}`;
   * - QQ   = `409 NOT_APPLICABLE` `reason=channel_no_logout`(登录态在 `qq_data` 卷里,通道无此概念);
   * - 企点 = `503 NOT_READY` `reason=logout_backend_missing`(有这个概念,但本期没有执行体)。
   */
  logout: (id: string) =>
    post<{ account_id: string; via?: string }>(`/accounts/${id}/logout`),
  /** #12 密码登录 / 触发登录流 */
  login: (id: string, body: { secret?: string; remember?: boolean; mode?: string; account?: string }) =>
    post<{ state: string; state_code?: string; login_session_id: string }>(`/accounts/${id}/login`, body),
  /**
   * #16b 取消一次登录尝试 / 释放微信槽位 pending。
   * 🔴 R6-6:控制台**恒带** `login_session_id`(来源 = `wechat_slots.pending_login_session_id`),
   * 不带会误杀刚重开的新尝试(N-3)。
   * 回包两形状:`{cancelled:true,stale:false}` / **幂等 no-op** `{cancelled:false,stale:true,current_login_session_id}`。
   */
  loginCancel: (id: string, loginSessionId: string) =>
    post<{ cancelled: boolean; stale: boolean; current_login_session_id?: string }>(`/accounts/${id}/login/cancel`, { login_session_id: loginSessionId }),
  /** #15 当前等人提示;刷新/重连后重取(二维码不落盘) */
  prompt: (id: string, loginSessionId?: string) =>
    request<Prompt>(`/accounts/${id}/prompt`, { query: loginSessionId ? { login_session_id: loginSessionId } : undefined }),
  /** #17 微信单槽切换;`confirm:true` = 用户已确认接管故障 holder(R5-4) */
  switchTo: (wxNN: string, confirm = false) =>
    post<{ holder_before: string; target: string }>(`/accounts/${wxNN}/switch`, { confirm }),
  /** #18 新增微信号 */
  switchNew: (confirm = false) =>
    post<{ target: string; merged_into?: string }>('/accounts/switch', { target: 'new', confirm }),
  /**
   * #22 账号级设置。
   * 🔴 总控裁决④:**`Account` 对象不带 `settings` 子对象**,账号级设置只走本端点写
   * (键集见 02 #22;`auto_recover`/`quota_mb` 等落在 Account 顶层,详情页从那里读)。
   */
  patchSettings: (id: string, body: Record<string, unknown>) =>
    request<Account>(`/accounts/${id}/settings`, { method: 'PATCH', body }),
  /** #23 批量:显式列 id,不接受 `*` */
  batch: (ids: string[], action: 'start' | 'stop' | 'restart' | 'enable' | 'disable') =>
    post<{ results: Record<string, { ok: boolean; code: string }> }>('/accounts/batch', { ids, action }),
  /** #13 / #14 凭据:只改 Vault 不登录 */
  putCredential: (id: string, body: { account?: string; secret: string; remember: true }) =>
    request<{ ok: boolean }>(`/accounts/${id}/credential`, { method: 'PUT', body }),
  deleteCredential: (id: string) => request<{ ok: boolean }>(`/accounts/${id}/credential`, { method: 'DELETE' }),
  /** #20 该账号当前实际可用能力 */
  capabilities: (id: string) =>
    request<{ capabilities: string[]; matrix: Record<string, string> }>(`/accounts/${id}/capabilities`),
  /** #97/#98 QQ WebUI。persist 表示一直开着，直到用户关闭。 */
  webuiOpen: (id: string, options?: number | { minutes?: number; persist?: boolean }) => {
    const body = typeof options === 'number' ? { minutes: options } : (options ?? { minutes: 10 })
    return post<{ url: string; until: string | null }>(`/accounts/${id}/webui/open`, body)
  },
  webuiClose: (id: string) => post<{ ok: boolean }>(`/accounts/${id}/webui/close`),
  /** #99 仅 QQ:导出 qq_data → job */
  exportIdentity: (id: string) => post<{ job_id: string }>(`/accounts/${id}/export-identity`),
  /** #100/#101 企点运行时自愈(P-26) */
  reconnectAdb: (id: string) => post<{ ok: boolean; adb_state: string }>(`/accounts/${id}/runtime/reconnect-adb`),
  restartStream: (id: string) => post<{ ok: boolean }>(`/accounts/${id}/runtime/restart-stream`),
  /**
   * #33 截图。🔴 **二进制,不是 JSON**:`Content-Type: image/png|image/jpeg`,
   * `media_id`/`sha256` 在响应头 `X-QT-Media-Id` / `X-QT-Sha256` 里(非 JSON 响应不带 `trace_id` 字段,
   * 指令 trace 在 `X-QT-Trace-Id`,backend-api-2 §6)。要存档/复盘就读这两个头,再走 #55 `GET /media/{sha256}`。
   * QQ 通道 `409 NOT_APPLICABLE`;企点截图执行层本期未接 ⇒ `409 UNSUPPORTED`(**不回占位图**)。
   */
  screenshot: (id: string, q?: { region?: string; format?: 'png' | 'jpeg' }) =>
    requestBinary(`/accounts/${id}/screenshot`, { query: q as Record<string, unknown> }),
  /**
   * #35 无 WS 时的 REST 注入兜底(C-08)。
   * 有 WS 时走控制帧、没有才用它(两条路都会写 `stream_input` 审计);
   * 画面流执行体未装配时 `503 NOT_READY` `reason=stream_backend_missing`。
   */
  streamInput: (id: string, body: Record<string, unknown>) =>
    post<{ ok: boolean }>(`/accounts/${id}/stream/input`, body),
}

/* ───────────────── 会话 / 消息 / 媒体 ───────────────── */
export interface MessageQuery {
  account_id?: string
  session_id?: string
  dir?: 'in' | 'out'
  type?: string
  q?: string
  since?: string
  until?: string
  needs_review?: boolean
  limit?: number
  cursor?: string
}

export const messagesApi = {
  /**
   * #26 会话列表。🔴 **C-42 分页已铺到本端点**(backend-api-3 §1②):
   * `?since&until&limit&cursor` → `{data, next_cursor}`,排序 = `last_msg_at` 降序。
   */
  sessions: (q?: Pick<MessageQuery, 'account_id' | 'since' | 'until' | 'limit' | 'cursor'> & { keyword?: string }) => requestList<SessionRow>('/sessions', { query: q as Record<string, unknown> }),
  /** #27b 单会话详情(02 只给了 PATCH 半,后端补的只读兄弟端点,待文档方登记) */
  session: (accountId: string, sessionId: string) =>
    request<SessionRow>(`/accounts/${accountId}/sessions/${sessionId}`),
  /**
   * #27 单会话设置。🔴 键集**只有这四个**,多一个键后端就 `400 bad_field`;
   * `retention_days > 30` 同样 400(E-18,与 #22 同判据)。
   */
  patchSession: (accountId: string, sessionId: string, body: Pick<SessionRow, 'muted' | 'capture_text' | 'retention_days'> & { media_policy?: string | null }) => request<SessionRow>(`/accounts/${accountId}/sessions/${sessionId}`, { method: 'PATCH', body }),

  list: (q: MessageQuery) => requestList<Message>('/messages', { query: q as Record<string, unknown> }),
  stats: () => request<{ total: number; received: number; sent: number }>('/stats/messages', { signal: AbortSignal.timeout(15_000) }),
  get: (id: string) => request<Message>(`/messages/${encodeURIComponent(id)}`, { signal: AbortSignal.timeout(15_000) }),
  /** #55 取媒体一律按 sha256,`ref` 只用于显示 */
  media: (sha256: string, options: { signal?: AbortSignal } = {}) =>
    requestBinary(`/media/${sha256}`, { signal: options.signal }),
  /**
   * #50 按消息 + 媒体**下标**取(路径参数是 `{idx}` = 媒体在 `media_json` 里的下标,不是 media_id;
   * 手上只有 media_id 就走 #55)。二进制 + `X-QT-Media-Id`/`X-QT-Sha256` 头。
   * 🔴 `pending:true`(HTTP 202)= 懒下载还没完 ⇒ 轮询本端点或等 `message` 事件的 `media[].state`,
   * **不是错误**;`413` = 超限未下载,`410` = 已过保留期。
   */
  mediaOfMessage: (messageId: string, idx: number) =>
    requestBinary(`/messages/${messageId}/media/${idx}`),
  /**
   * #53 语音转文字。🔴 回的 `trace_id` 是**作业 trace,不是指令 trace**
   * (`voice_to_text` 本期不走总线,backend-api-2 §7-8)——
   * 拿它去 `#31 GET /accounts/{id}/commands/{trace_id}` 查**是查不到的**,
   * 结果要等 `message` 事件回填的 `asr_text`/`asr_state`。
   * 执行体未装配时 `503 NOT_READY` `reason=asr_backend_missing`。
   */
  asr: (messageId: string) =>
    post<{ trace_id?: string }>(`/messages/${messageId}/asr`),
  /**
   * #54 消息清除(danger,admin 级)。🔴 **须 `confirm:true`**,缺则 400 且一行都不删;
   * `mode:'text_only'` 只清正文、`'all'` 删行并减媒体 refcount。回 `202 {job_id}`,进度走 #107。
   */
  purge: (body: { account_id?: string; before?: string; mode: 'all' | 'text_only' }) =>
    post<{ job_id: string }>('/messages/purge', { ...body, confirm: true }),
  /**
   * #51 异步导出 → `202 {job_id}`。
   * 🔴 入参逐字按 02 #51:`{fmt:'jsonl|csv|eml', with_media:'none|zip', filter:{…#48 的过滤}}`
   * (原先写的 `format`/`include_media` 两个键在 docs 里不存在)。
   */
  export: (body: { filter: MessageQuery; fmt: 'jsonl' | 'csv' | 'eml'; with_media: 'none' | 'zip' }) =>
    post<{ job_id: string }>('/messages/export', body),
}

/* ───────────────── 设置 ───────────────── */
export * from './clients/operations'
export * from './clients/settings'
export * from './clients/system'
/* WinAgent 能力不在这里:渲染进程被 webRequest 阻断,一律经 qt.wa.invoke → 主进程(§2.5 白名单)。 */
