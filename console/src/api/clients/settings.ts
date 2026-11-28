import { post } from './post'
import { requestEnvelope, requestList, request, pickOnceSecret } from '../http'
import { normalizeMailStatus, type MailInboxRow, type MailInboxDetail, type MailOutboxRow, type MailCleanupRow, type PendingConfirm, type OssboxSettingsInput, type OssboxSettingsResponse, type OssboxSettingsData, type OssboxAuthenticationResult, type ApiClientRow, type MailRouteOverride, type MailTemplate } from '../types'
import { normalizeInstitutionReporting } from '../institution-reporting'

/* ───────────────── 邮件 ───────────────── */
/**
 * `GET /mail/hmac-keys` 的一行(backend-api-3 §1⑤ 的六键)。
 * 🔴 这里**没有也不会有**密钥值字段 —— 明文只在 `#67 POST /mail/hmac-keys` 返回那一次。
 */
export interface HmacKeyRow {
  short_name: string
  sender: string
  /** 该短名所属路由;**全局短名为 `null`** */
  route_id: string | null
  /** 恒 `true`(吊销 = 删条目,没有「停用但保留」这个态) */
  enabled: boolean
  /** 保险库引用 `vault://mail/hmac/cmd/<短名>`;用于界面证明「有密钥」,**不是密钥本身** */
  secret_ref: string | null
  created_at?: string
}

export const mailApi = {
  /** #56。两形都接住(后端当前把它做成了列表端点),见 `normalizeMailStatus` 的说明 */
  status: () => requestEnvelope<unknown>('/mail/status').then((env) => normalizeMailStatus(
    env.data !== undefined ? env.data : { enabled: env.enabled, routes: env.routes, route: env.route },
  )),
  /** #58。🔴 C-42 分页已铺到本端点(backend-api-3 §1②):`?route&status&since&until&q&limit&cursor` → `{data, next_cursor}` */
  inbox: (q?: Record<string, unknown>) => requestList<MailInboxRow>('/mail/inbox', { query: q }),
  inboxDetail: (id: string) => request<MailInboxDetail>(`/mail/inbox/${id}`),
  reparse: (id: string) => post<{ ok: boolean }>(`/mail/inbox/${id}/reparse`),
  /** #61。🔴 C-42 分页已铺到本端点(backend-api-3 §1②),并补上了参数列里本就有的 `since&until` */
  outbox: (q?: Record<string, unknown>) => requestList<MailOutboxRow>('/mail/outbox', { query: q }),
  resend: (id: string) => post<{ ok: boolean }>(`/mail/outbox/${id}/resend`),
  discard: (id: string) => post<{ ok: boolean }>(`/mail/outbox/${id}/discard`),
  cleanupLog: () => requestList<MailCleanupRow>('/mail/cleanup/log'),
  /** 只清邮件(会动服务器邮件,danger);与 P-RES 的全量清理不是一回事 */
  cleanupRun: () => post<{ job_id: string }>('/mail/cleanup/run', { dry_run: false, trigger: 'manual' }),
  test: (which: 'inbound' | 'outbound', routeId?: string) =>
    post<{ ok: boolean; imap_ok?: boolean; pop3_ok?: boolean }>('/mail/test', { which, route_id: routeId }),
  /**
   * `GET /mail/hmac-keys`(暂记 **#67b**,02 §3.4 端点表还没给它编号,已转文档方):
   * 短名表 —— R6-58 (ac) 指名的**唯一来源**(`senders[].shortname` 不随 `GET /settings/mail` 下发)。
   *
   * 出参六键(backend-api-3 §1⑤):`{short_name, sender, route_id, enabled, secret_ref, created_at}`。
   * - 🔴 **绝不回密钥值**:只有 `secret_ref`(`vault://mail/hmac/cmd/<短名>`);明文只在 #67 那一次。
   * - `route_id` = 该短名落在哪条路由的 `inbound_json.hmac` 里(06 §3.1);**全局短名回 `null`**。
   * - `enabled` 恒 `true`:#68 吊销 = 删条目,列出来的就是启用中的(没有「停用但保留」这个态)。
   * - 邮件服务没装配也能列(短名存 `settings`) ⇒ P-SET 不会因为邮件没配就看不到短名表。
   */
  hmacKeys: () => requestList<HmacKeyRow>('/mail/hmac-keys'),
  /**
   * #67 入参只有 sender + short_name,**无 route**(短名全局唯一)。
   * `secret` 同 #91 是**一次性明文**,走信封取法(N-1 同型)。
   */
  createHmacKey: async (sender: string, shortName: string) => {
    const env = await requestEnvelope<{ secret?: string }>('/mail/hmac-keys', {
      method: 'POST', body: { sender, short_name: shortName },
    })
    return { secret: pickOnceSecret(env, 'secret'), traceId: env.trace_id ?? '' }
  },
  /** #68 按短名吊销,不按 sender */
  revokeHmacKey: (shortName: string) => request<{ ok: boolean }>(`/mail/hmac-keys/${shortName}`, { method: 'DELETE' }),
  /** #68b 出参八键;v1 无 confirm_via / confirm_nonce */
  pendingConfirms: () => requestList<PendingConfirm>('/mail/pending-confirms'),
  /** #68c 只按 {id} 操作,不核验任何 nonce */
  approve: (id: string) => post<{ job_id?: string }>(`/mail/pending-confirms/${id}/approve`),
  /** #68d */
  reject: (id: string) => post<{ ok: boolean }>(`/mail/pending-confirms/${id}/reject`),
}

async function ossboxSettingsRequest(body?: OssboxSettingsInput, signal?: AbortSignal): Promise<OssboxSettingsResponse> {
  const env = await requestEnvelope<never>('/settings/ossbox', {
    method: body ? 'PUT' : 'GET', body, signal,
  })
  const value = env.relay
  if (env.group !== 'ossbox' || env.mode !== 'its_relay' || !value || typeof value !== 'object'
    || !('base_url' in value) || typeof value.base_url !== 'string'
    || !('workbench_name' in value) || typeof value.workbench_name !== 'string'
    || !('workbench_id' in value) || typeof value.workbench_id !== 'string') {
    throw new Error('Invalid collector settings response')
  }
  const relay: OssboxSettingsData = {
    base_url: value.base_url,
    workbench_name: value.workbench_name,
    workbench_id: value.workbench_id,
    saved: 'saved' in value && value.saved === true,
    configured: 'configured' in value && value.configured === true,
    key_configured: 'key_configured' in value && value.key_configured === true,
    sm4_key_configured: 'sm4_key_configured' in value && value.sm4_key_configured === true,
    ...('credential_error' in value && (value.credential_error === 'vault_unavailable' || value.credential_error === 'collector_credentials_missing')
      ? { credential_error: value.credential_error } : {}),
  }
  for (const key of ['client_cert_file', 'client_key_file', 'ca_file'] as const) {
    if (key in value && typeof value[key as keyof typeof value] === 'string') {
      relay[key] = value[key as keyof typeof value] as string
    }
  }
  const institution = normalizeInstitutionReporting(env.institution_runtime)
  return {
    mode: 'its_relay', relay, applied: env.applied === true,
    ...(['pending_alignment', 'running', 'stopped', 'error'].includes(String(env.state)) ? { state: env.state as OssboxSettingsResponse['state'] } : {}),
    ...(institution ? { institution_runtime: institution } : {}),
    restart_required: env.restart_required === true,
  }
}

export const ossboxApi = {
  get: (signal?: AbortSignal) => ossboxSettingsRequest(undefined, signal),
  put: (body: OssboxSettingsInput, signal?: AbortSignal) => ossboxSettingsRequest(body, signal),
  test: (body: OssboxSettingsInput, signal?: AbortSignal) =>
    request<OssboxAuthenticationResult>('/settings/ossbox/test', { method: 'POST', body, signal }),
}

export const settingsApi = {
  get: <T = Record<string, unknown>>(group: string) => request<T>(`/settings/${group}`),
  /**
   * #89 整组替换。🔴 走 `requestEnvelope` —— 这个端点在 `data`(组值)**之外**还有四个业务键
   * `restart_required` / `config_written` / `warnings` / `secret_refs`(真后端实测),
   * 用 `request()` 的「有 data 就返回 data」会把它们**静默丢掉**(与 N-1 同型)。
   * 丢了 `restart_required`,界面就说不出「改完要重启 Agent 才生效」这句最关键的话。
   */
  put: async <T = Record<string, unknown>>(group: string, body: Record<string, unknown>) => {
    const env = await requestEnvelope<T>(`/settings/${group}`, { method: 'PUT', body })
    return {
      data: (env.data as T | undefined) ?? null,
      restartRequired: env.restart_required === true,
      configWritten: env.config_written === true,
      warnings: Array.isArray(env.warnings) ? (env.warnings as string[]) : [],
      secretRefs: (env.secret_refs ?? null) as Record<string, string> | null,
    }
  },

  apiClients: () => requestList<ApiClientRow>('/settings/api-clients'),
  /**
   * #91 新建 API 客户端。
   * 🔴 **一次性明文令牌**(N-1):走 `requestEnvelope` 拿完整信封,再用 `pickOnceSecret()` 挑键。
   * 成功响应是 **R6-55 顶层平铺**(`{ok, app_id, …行字段, token, trace_id}`,**无 `data`**);
   * `request()` 的「有 `data` 就返回 `data`」会把顶层的 `token`/`app_id` 静默丢掉,
   * 而令牌**只下发这一次**,丢了只能删了重建。`token` 为 `null` 说明后端这一版没下发,
   * 页面必须明说「本次没拿到明文,请吊销后重建」,不许显示一个空框假装成功。
   */
  createApiClient: async (body: Record<string, unknown>) => {
    const env = await requestEnvelope<ApiClientRow>('/settings/api-clients', { method: 'POST', body })
    // 🔴 最终形状 = 顶层平铺(总控 2026-09-21 裁决):`data` 是空的,行就在信封顶层,
    // 摘掉信封键与明文键即是。读 `env.data` 的那一路仅作防御,保留。
    const { ok: _ok, code: _c, error: _e, trace_id: _t, next_cursor: _n, token: _tk, secret: _s, data: _d, ...flatRow }
      = env as Record<string, unknown>
    const row = (env.data as ApiClientRow | undefined)
      ?? (typeof flatRow.app_id === 'string' ? (flatRow as unknown as ApiClientRow) : null)
    return {
      row,
      // app_id 同样两形兼容(收口后只留 data 那一路)
      appId: row?.app_id ?? (typeof env.app_id === 'string' ? env.app_id : null),
      token: pickOnceSecret(env, 'token') ?? pickOnceSecret(env, 'secret'),
      traceId: env.trace_id ?? '',
    }
  },
  /** #92 轮换:同样是一次性明文,取法同 #91;`grace_minutes` 是旧凭据宽限期 */
  rotateApiClient: async (appId: string) => {
    const env = await requestEnvelope<ApiClientRow>(`/settings/api-clients/${appId}/rotate`, { method: 'POST' })
    const data = (env.data ?? {}) as Record<string, unknown>
    const grace = data.grace_minutes ?? env.grace_minutes
    return {
      token: pickOnceSecret(env, 'token') ?? pickOnceSecret(env, 'secret'),
      graceMinutes: typeof grace === 'number' ? grace : null,
      traceId: env.trace_id ?? '',
    }
  },

  revokeApiClient: (appId: string) => request<{ ok: boolean }>(`/settings/api-clients/${appId}`, { method: 'DELETE' }),

  mailRoutes: () => requestList<MailRouteOverride>('/settings/mail/routes'),
  putMailRoutes: (rows: MailRouteOverride[]) =>
    request<{ ok: boolean }>('/settings/mail/routes', { method: 'PUT', body: { routes: rows } }),

  mailTemplates: () => requestList<MailTemplate>('/settings/mail/templates'),
  saveMailTemplate: (tpl: Partial<MailTemplate>) =>
    tpl.template_id
      ? request<MailTemplate>(`/settings/mail/templates/${tpl.template_id}`, { method: 'PUT', body: tpl })
      : post<MailTemplate>('/settings/mail/templates', tpl),
  deleteMailTemplate: (id: string) => request<{ ok: boolean }>(`/settings/mail/templates/${id}`, { method: 'DELETE' }),
  previewMailTemplate: (id: string, sampleMessageId: string) =>
    post<{ subject: string; body_text: string; warnings: string[] }>(`/mail/templates/${id}/preview`, { sample_message_id: sampleMessageId }),
  /**
   * #102 的落点逐字 = **`PUT /settings/api {public_domain}`**
   * (`PUT /settings/public-endpoint` 在 docs 里不存在,后端也没有)。
   * 🔴 #89 是**整组替换**:先把当前 `api` 组读回来再并上 `public_domain`,否则会把整组打回默认。
   */
  putPublicDomain: async (publicDomain: string) => {
    const cur = await request<Record<string, unknown>>('/settings/api')
    const env = await requestEnvelope<Record<string, unknown>>('/settings/api', {
      method: 'PUT', body: { ...cur, public_domain: publicDomain },
    })
    return { data: env.data ?? null, restartRequired: env.restart_required === true }
  },
  webhooks: () => requestList<{ id: string; url: string; enabled: boolean }>('/settings/webhooks'),
  addWebhook: (url: string) => post<{ id: string }>('/settings/webhooks', { url }),
  removeWebhook: (id: string) => request<{ ok: boolean }>(`/settings/webhooks/${id}`, { method: 'DELETE' }),

  /* 🔴 `/settings/compliance` 在 02 #88 的 group 枚举里**不存在** —— 合规告知(01-P3)走
     #86 `GET /system/notice` + #87 `POST /system/notice/ack`,见 `systemApi.notice/noticeAck`。 */
}
