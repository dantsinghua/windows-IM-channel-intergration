export type CollectorStage = 'idle' | 'native_publication' | 'downlink' | 'receive_only' | 'degraded' | 'unknown'
export interface CollectorProgress {
  stage: CollectorStage
  error: string | null
  failure_stage: CollectorStage | null
  last_native_flush_at: number | null
  last_poll_at: number | null
  last_publication_at: number | null
}
export interface InstitutionReportingStatus {
  contract: 'its-relay-path-v1'
  active: boolean
  account_workers: number
  last_directory_at: number
  errors: Record<string, string>
  collector_progress: Record<string, CollectorProgress>
  history: Record<string, { scanned: number; published: number; media_bytes: number; error: string | null }>
  native_presence: Record<string, { state: 'online' | 'offline' | 'unknown'; code: string; confirmed_at: number; channel?: 'qidian' | 'wechat'; account_uid?: string }>
}
const record = (v: unknown): Record<string, unknown> | null => v && typeof v === 'object' && !Array.isArray(v) ? v as Record<string, unknown> : null
const number = (v: unknown): number => typeof v === 'number' && Number.isFinite(v) && v >= 0 ? v : 0
const diagnosticCodes = new Set([
  'DETAIL_UNAVAILABLE', 'NATIVE_PUBLICATION_PENDING', 'NATIVE_INTAKE_NOT_READY', 'DOWNLINK_PROGRESS_PENDING',
  'COLLECTOR_ACCOUNT_OFFLINE', 'COLLECTOR_WORKER_STOP_FAILED', 'OFFLINE_SNAPSHOT_NOT_UPLOADED',
  'NATIVE_ACCOUNT_CHANGED', 'NATIVE_OLD_TASK_FINISHING', 'NATIVE_MAIN_VISIBLE',
  'NATIVE_ACCOUNT_OFFLINE', 'NATIVE_ACCOUNT_OPERATION_IN_PROGRESS', 'NATIVE_LOGIN_REQUIRED',
  'NATIVE_PRESENCE_INVALID', 'NATIVE_PRESENCE_UNAVAILABLE', 'NATIVE_PRESENCE_UNVERIFIED',
  'FILE_GATEWAY_HTTP_ERROR', 'FILE_GATEWAY_OUTCOME_UNKNOWN', 'FILE_GATEWAY_UNAVAILABLE',
  'FILE_GATEWAY_CONFIG_INVALID', 'FILE_GATEWAY_URL_INVALID', 'FILE_GATEWAY_PATH_INVALID',
  'FILE_GATEWAY_RESPONSE_INVALID', 'FILE_GATEWAY_RESPONSE_TOO_LARGE', 'FILE_GATEWAY_RESPONSE_TRUNCATED',
  'FILE_AUTH_REJECTED', 'FILE_ACCESS_DENIED', 'FILE_RATE_LIMITED', 'FILE_TOO_LARGE',
  'FILE_TLS_HANDSHAKE_FAILED', 'FILE_TLS_SERVER_CERT_INVALID', 'FILE_TLS_CLIENT_CERT_REQUIRED',
  'FILE_TLS_VERIFICATION_REQUIRED', 'FILE_TLS_HTTPS_REQUIRED', 'FILE_PENDING_RESPONSE_INVALID',
  'FILE_UPLOAD_OUTCOME_UNKNOWN', 'FILE_UPLOAD_RESPONSE_INVALID',
  'HISTORY_MEDIA_LOCAL_HASH_MISMATCH', 'HISTORY_MEDIA_SIZE_CONFLICT', 'HISTORY_MEDIA_SOURCE_LOST',
  'HISTORY_UNSUPPORTED_MESSAGE_TYPE', 'ORGANIZATION_REFRESH_FAILED', 'FRIENDS_PROVIDER_INVALID',
  'CAPTURE_NATIVE_ACCOUNT_CHANGED', 'CAPTURE_NATIVE_IDENTITY_UNVERIFIED',
  'CAPTURE_NATIVE_SOURCE_UNAVAILABLE', 'CAPTURE_MEDIA_UNAVAILABLE', 'CAPTURE_SOURCE_EXPIRED',
  'WECHAT_NOT_RUNNING', 'WECHAT_READ_FAILED', 'WINAGENT_OFFLINE', 'WINAGENT_USER_OFFLINE',
  'OSError', 'TimeoutError', 'ConnectionError', 'FileGatewayError', 'ProtocolError', 'ValueError',
])
const code = (v: unknown): string => {
  if (typeof v !== 'string') return 'DETAIL_UNAVAILABLE'
  const match = /^([A-Za-z][A-Za-z0-9_]*)(?: \(HTTP ([1-5][0-9]{2})\))?$/.exec(v)
  return match && diagnosticCodes.has(match[1]!) ? v : 'DETAIL_UNAVAILABLE'
}
const component = (v: string): string => ['component', 'gateway', 'directory', 'metadata', 'presence', 'capture', 'shutdown', 'directory_shutdown'].includes(v)
  || /^(?:qd|wx|qq)[0-9]{1,12}$/.test(v) || /^(?:contacts|history|presence):(?:(?:wechat|qidian):)?[0-9]{1,30}$/.test(v) ? v : 'component'
const stage = (v: unknown): CollectorStage => v === 'idle' || v === 'native_publication' || v === 'downlink' || v === 'receive_only' || v === 'degraded' ? v : 'unknown'
const progressError = (v: unknown): string | null => v === null ? null
  : v === 'NATIVE_PUBLICATION_PENDING' || v === 'NATIVE_INTAKE_NOT_READY' || v === 'DOWNLINK_PROGRESS_PENDING' ? v : 'DETAIL_UNAVAILABLE'
const timestamp = (v: unknown): number | null => typeof v === 'number' && Number.isFinite(v) && v > 0 && v <= 8640000000000 ? v : null
export function normalizeInstitutionReporting(value: unknown): InstitutionReportingStatus | undefined {
  const v = record(value)
  if (!v || v.contract !== 'its-relay-path-v1' || typeof v.active !== 'boolean') return undefined
  const out: InstitutionReportingStatus = { contract: 'its-relay-path-v1', active: v.active, account_workers: number(v.account_workers), last_directory_at: number(v.last_directory_at), errors: {}, collector_progress: {}, history: {}, native_presence: {} }
  for (const [aid, raw] of Object.entries(record(v.collector_progress) || {}).slice(0, 30)) {
    const p = record(raw)
    if (!p || !/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}$/.test(aid) || ['__proto__', 'constructor', 'prototype'].includes(aid)) continue
    out.collector_progress[aid] = {
      stage: stage(p.stage), error: progressError(p.error),
      failure_stage: p.failure_stage === null || p.failure_stage === undefined ? null : stage(p.failure_stage),
      last_native_flush_at: timestamp(p.last_native_flush_at),
      last_poll_at: timestamp(p.last_poll_at), last_publication_at: timestamp(p.last_publication_at),
    }
  }
  for (const [name, error] of Object.entries(record(v.errors) || {}).slice(0, 100)) {
    out.errors[component(name)] = code(error)
  }
  for (const [uid, raw] of Object.entries(record(v.history) || {}).slice(0, 30)) {
    const h = record(raw)
    if (h && /^[0-9]{1,30}$/.test(uid)) out.history[uid] = { scanned: number(h.scanned), published: number(h.published), media_bytes: number(h.media_bytes), error: h.error == null ? null : code(h.error) }
  }
  for (const [uid, raw] of Object.entries(record(v.native_presence) || {}).slice(0, 30)) {
    const p = record(raw)
    if (p && /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$/.test(uid)) out.native_presence[uid] = { state: p.state === 'online' || p.state === 'offline' ? p.state : 'unknown', code: code(p.code), confirmed_at: number(p.confirmed_at), channel: p.channel === 'wechat' ? 'wechat' : 'qidian', account_uid: typeof p.account_uid === 'string' ? p.account_uid : uid }
  }
  return out
}
