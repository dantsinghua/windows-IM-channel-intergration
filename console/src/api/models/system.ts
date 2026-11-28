import type { AlertPayload } from './accounts'

/* ── 系统 / 环境 ── */

export interface SystemVersion {
  console?: string
  /**
   * 🔴 总控裁决①:`agent` 的形状**以后端现实现为准** = `{version}` 对象。
   * (此前前端按裸字符串渲染,真后端下发对象 ⇒ 版本栏显示 `[object Object]`,S-09。)
   */
  agent: { version: string; api_version?: string }
  winagent: { version: string | null; online: boolean; user_agent?: boolean }
  /** 未探到时后端给 `null`(不是空串)——页面显示「未知」 */
  kernel?: string | null
  kernel_state?: string | null
  wsl?: string | null
  wsl_state?: string | null
  docker?: string | null
  distro?: string | null
  images?: Record<string, unknown>
  api_version: string
  capabilities_version: string
  schema_version: number
  wa_schema_version?: number
  migration?: { state: 'idle' | 'pending' | 'running' | 'failed'; from?: number; to?: number; at?: string }
}

export type HealthCheckState = 'ok' | 'firing' | 'unknown'

/**
 * #72 `checks`。R6-58 (y):全局 `Hxx` 键集一个字不动,**另带** per-account 子键
 * `accounts: {"<account_id>": {H04..H08}}`(01 §2.7.3.4 的账号健康行取这里)。
 */
export interface SystemHealthChecks {
  accounts?: Record<string, Record<string, HealthCheckState>>
  [k: string]: HealthCheckState | Record<string, Record<string, HealthCheckState>> | undefined
}

/** 取一个全局健康项;未接入时该键缺席(R6-53)⇒ `unknown` */
export function globalCheck(checks: SystemHealthChecks | undefined, code: string): HealthCheckState {
  const v = checks?.[code]
  return typeof v === 'string' ? v : 'unknown'
}

/** 取某账号的 H04~H08(R6-58 (y)) */
export function accountCheck(
  checks: SystemHealthChecks | undefined,
  accountId: string,
  code: string,
): HealthCheckState {
  return checks?.accounts?.[accountId]?.[code] ?? 'unknown'
}

export interface SystemHealth {
  ok: boolean
  /** 免鉴权来源只回布尔级摘要(C-33);带令牌回全量对象 */
  agent: { version: string; api_version: string; uptime_s: number; db_mb: number; wal_mb: number } | boolean
  dockerd: boolean | null
  winagent: { online: boolean; version: string | null; user_agent: boolean | null } | boolean
  user_agent?: boolean
  accounts?: Record<string, number>
  disk_free_mb?: number | null
  mem?: { avail_mb: number; level: WatermarkLevel | 'ok' | 'unknown' }
  checks?: SystemHealthChecks
  /** 各定时任务 `runs/skipped/errors`(#72) */
  scheduler?: Record<string, { runs?: number; skipped?: number; errors?: number }>
  alerts?: AlertPayload[]
}

/**
 * #74 `GET /system/env`(P-ENV 环境快照,C-32)。
 * 🔴 形状按真后端 = 02 #74 的描述:**Windows 侧(`GET /wa/v1/net`)与 WSL 侧分成两半**,
 * WinAgent 不可达时 `windows` 为 `null` 且 `windows_error` 给原因(四态)——页面显示「未知 + 原因」,
 * 不是把 net_state 当空串糊过去。
 */
export interface SystemEnvWindows {
  net_state?: string
  proxy?: string | null
  vpn_adapter?: string | null
  wsl_subnet?: string | null
  host_ip?: string | null
  /** N-21 / V4:常驻冲突行的数据源(WinAgent 侧算) */
  docker_conflict?: { state: 'ok' | 'conflict'; source?: 'install' | 'runtime_vpn'; overlap_prefix?: string; at?: string }
  [k: string]: unknown
}

export interface SystemEnvWsl {
  iface?: string
  mtu?: number | null
  resolv_conf?: { source?: string; nameservers?: string[] }
  docker?: { default_address_pools?: { base: string; size: number }[] }
  ksm?: { run?: number | null }
  zram?: { disksize_mb?: number | null }
  kernel_release?: string | null
  clock?: { drift_ms?: number | null; last_probe_at?: string | null }
  adb_server?: { running?: boolean | null; reason?: string | null }
  [k: string]: unknown
}

export interface SystemEnv {
  windows: SystemEnvWindows | null
  /** WinAgent 侧取不到时的原因(`winagent_offline` / `winagent_error` / …) */
  windows_error?: string | null
  wsl: SystemEnvWsl | null
  /** `.wslconfig` 生效对比(会话代理不在线时为 null) */
  wslconfig?: Record<string, unknown> | null
  reboot_required?: boolean | null
  winagent?: SystemVersion['winagent']
}

/** docker 网段:WSL 侧 `default_address_pools` 的第一段(冲突判定在 Windows 侧) */
export function dockerCidrOf(env: SystemEnv | null): string | null {
  return env?.wsl?.docker?.default_address_pools?.[0]?.base ?? null
}

/* ── 监控快照(02 #77,E-19) ── */

export type WatermarkLevel = 'normal' | 'warn' | 'high' | 'critical'

export interface MetricsSnapshot {
  /**
   * 整机组(02 #77 与 `ours` 两组并排)。
   * 🔴 **可选**:后端本期还没下发这一组(S-07,后端侧会补)。页面一律走可选链 + 「—」占位,
   * 绝不写 `m.hardware.mem.total_mb` —— 那是一个 TypeError,整页白屏。
   */
  hardware?: {
    mem?: { total_mb: number; used_mb: number; avail_mb: number; vmmem_mb: number }
    cpu?: { logical_cores: number; load_pct: number }
    disks?: { mount: string; total_mb: number; free_mb: number; source?: string; roles?: string[]; backing_path?: string }[]
    disk_source_error?: string | null
  }
  ours: {
    procs: { agent_mb: number | null; winagent_mb: number | null; console_mb: number | null }
    /** R6-58 (aa):每进程明细(采样缺失时值为 `null`,不编造) */
    procs_detail?: { name: string; rss_mb: number | null; cpu_pct: number | null }[]
    accounts: {
      id: string
      rss_mb?: number | null
      anon_mb?: number | null
      current_mb?: number | null
      cpu_pct: number | null
      quota_mb: number
    }[]
    wechat?: { chatlog_mb: number | null; wechat_pc_mb: number | null }
    storage?: {
      db_mb?: number; media_mb?: number; mail_mb?: number
      accounts_mb?: number; backup_mb?: number; vhdx_mb?: number
    }
  }
  budget_vs_actual: { id: string; quota_mb: number; rss_mb: number | null; drift_pct: number | null }[]
  disk_watermark: {
    level: WatermarkLevel | 'unknown'
    free_mb: number | null
    scope?: 'deployment_volumes'
    runtime_level?: WatermarkLevel
    actions: string[]
    retention_shrunk_to?: number | null
    /** R6-30:扁平两键,不嵌套 */
    last_cleanup_at: string | null
    last_cleanup_freed_mb: number | null
    /** 后端本期未下发(S-07) */
    vhdx_grown_mb?: number | null
  }
  mem_watermark: {
    level: WatermarkLevel | 'ok' | 'unknown'
    avail_mb: number
    warn_mb?: number
    critical_mb?: number
    lru_suggest: { id: string; last_seen_at: string | null; rss_mb: number; auto_stop_on_pressure?: boolean }[]
  }
}

/**
 * #102 `GET /system/public-endpoint`(E-3)。
 * 🔴 键集逐字按 02 #102:`{public_ip, public_ip_v6?, configured_domain?, checked_at, changed_at,
 * probe:{url, unreachable_rounds}}`。此前前端自造的 `configured_host / dns_resolved_ip /
 * matches / last_changed_at / history` 在 docs 里**不存在**(S-04)。
 * `configured_domain` = `settings api.public_domain`,写回走 `PUT /settings/api {public_domain}`。
 */
export interface PublicEndpoint {
  public_ip: string | null
  public_ip_v6?: string | null
  configured_domain?: string | null
  checked_at: string | null
  changed_at?: string | null
  probe?: { url: string | null; unreachable_rounds: number }
}

/* ── 审计 ── */

/**
 * #95 `GET /audit` 的行。
 * 🔴 R6-58 (ag) 把列集定死为十列:`id, ts_ms, kind, transport, actor, action, account_id,
 * trace_id, result_code, detail_json` —— `cost_ms / ip / http_status / method / path / sig_ok`
 * **在 `detail_json` 里**,不是独立列(S-01;此前前端按 `ts/op/code/...` 取,P-LOG 全列空)。
 */
export interface AuditRow {
  id: number | string
  /** epoch 毫秒(库列即毫秒;本端点是 CSV 列序的唯一出处,不做 ISO 转换) */
  ts_ms: number
  kind: string
  transport?: string | null
  actor?: string | null
  /** 指令行 = op 名;api 行 = `"METHOD /path"` */
  action?: string | null
  account_id?: string | null
  trace_id?: string | null
  /** 指令行 = 结果码;api 行 = HTTP 状态的字符串形 */
  result_code?: string | null
  /** JSON 字符串(后端序列化后原样下发);解析用 `auditDetail()` */
  detail_json?: string | Record<string, unknown> | null
  /* 后端同时下发、但真值在 `detail_json` 里的几列(恒 null),留着只为不丢键 */
  cost_ms?: number | null
  http_status?: number | null
  ip?: string | null
}

/** `detail_json` 解开后的常见键(端点各异,一律可空) */
export interface AuditDetail {
  http_status?: number
  cost_ms?: number
  ip?: string
  method?: string
  path?: string
  sig_ok?: boolean
  op?: string
  args_digest?: string
  source?: string
  reason?: string
  [k: string]: unknown
}

/** 解析 `detail_json`(字符串或已解开的对象都吃得下;坏 JSON 回空对象,不抛) */
export function auditDetail(row: AuditRow): AuditDetail {
  const d = row.detail_json
  if (!d) return {}
  if (typeof d === 'object') return d as AuditDetail
  try {
    const parsed = JSON.parse(d) as unknown
    return typeof parsed === 'object' && parsed !== null ? (parsed as AuditDetail) : {}
  } catch {
    return {}
  }
}

/** 审计行时间 → 本地可读串(`ts_ms` 是毫秒,不是 ISO) */
export function auditTsText(row: AuditRow): string {
  return Number.isFinite(row.ts_ms) ? new Date(row.ts_ms).toLocaleString('zh-CN', { hour12: false }) : '—'
}
