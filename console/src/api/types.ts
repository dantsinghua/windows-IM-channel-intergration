import type { Channel } from '@/i18n/zh-CN/codes'

/** Agent `/api/v1` 的数据模型(00 §7,02 §3.4 出参口径) */
// 自检行的探测结论要按 01 §2.7.9 的色/中文渲染,文案与芯片色只此一份来源(01 §2.9 约定 6)
export * from './models/accounts'
export * from './models/jobs'
export * from './models/mail'
export * from './models/probes'
export * from './models/system'

/* ── 统一信封(00 §10 / 02 §3.4) ── */

export interface ApiError {
  message: string
  /** 机器可读子原因(00 §7.3;可空) */
  reason?: string | null
  retryable: boolean
  needs_human: boolean
  /** 409 RESOURCE_EXHAUSTED 时 Agent 给的替代方案原文 */
  alternatives?: unknown[]
  /** 表单标红用(JSON Pointer) */
  details?: { pointer: string; message: string }[]
  hint_actions?: string[]
}

export interface Envelope<T> {
  ok: boolean
  code?: string
  data?: T
  error?: ApiError
  trace_id?: string
  next_cursor?: string | null
  [k: string]: unknown
}

/** 采集端配置只返回凭据是否已保存，永不返回密钥或认证令牌。 */
export interface OssboxSettingsData {
  client_cert_file?: string
  client_key_file?: string
  ca_file?: string
  base_url: string
  workbench_name: string
  workbench_id: string
  saved: boolean
  credential_error?: 'vault_unavailable' | 'collector_credentials_missing'
  configured: boolean
  key_configured: boolean
  sm4_key_configured: boolean
}

export interface OssboxSettingsResponse {
  mode: 'its_relay'
  relay: OssboxSettingsData
  state?: 'pending_alignment' | 'running' | 'stopped' | 'error'
  institution_runtime?: import('./institution-reporting').InstitutionReportingStatus
  applied: boolean
  restart_required: boolean
}

export interface OssboxSettingsInput extends Pick<OssboxSettingsData,
  'base_url' | 'workbench_name' | 'client_cert_file' | 'client_key_file' | 'ca_file'> {
  key?: string
  sm4_key?: string
}

export interface OssboxAuthenticationResult {
  authenticated: boolean
  carrier?: 'its-relay'
  pending?: number
  token_generated?: boolean
}

/* ── 设置 ── */

/** #90 `GET /settings/api-clients`(不含 secret;键集按真后端) */
export interface ApiClientRow {
  app_id: string
  name: string
  auth_kind?: 'bearer' | 'hmac'
  level: 'read' | 'write' | 'admin'
  ip_allow: string[]
  allow_ops?: string[]
  allow_accounts?: string[]
  rate_per_min?: number
  api_version_min?: number
  enabled?: boolean
  secret_ref?: string | null
  builtin?: boolean
  /** 令牌前 6 位(只在创建那一次有;列表不回) */
  prefix6?: string
  created_at: string
  updated_at?: string
  last_used_at?: string | null
  revoked_at?: string | null
}

export interface VaultEntry {
  id: string
  scope: string
  version: number
  updated: string
  last_read?: string | null
  suspect: boolean
}

export interface MailTemplate {
  template_id: string
  name: string
  kind: 'inbound' | 'outbound'
  compat_profile: 'ibquote-163-v1' | 'collector-v1'
  subject_pattern: string
  body_fields: { key: string; label: string; order: number; required: boolean }[]
  referenced_by: string[]
  version: number
  updated_at: string
}

export interface MailRouteOverride {
  account_id: string
  channel: Channel
  inherit_from: string
  enabled: boolean
}

/** #24 `GET /device-profiles/templates`(字段名统一 `profile_key`) */
export interface DeviceProfileTemplate {
  profile_key: string
  brand: string
  model: string
  release?: string
  /** 随机挑档案时的权重(02 #24 出参列) */
  weight?: number
}
