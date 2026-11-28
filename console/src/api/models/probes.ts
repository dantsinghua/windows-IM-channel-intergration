import { type Channel, PROBE_RESULTS } from '@/i18n/zh-CN/codes'

/**
 * #75/#76 的探测行。
 * 🔴 键名以真后端(= 04 的 `probe_results` 列)为准:结论列叫 **`status`**、诊断文字叫 `detail`,
 * 另带 `side`(哪一侧探的)与 `level_reached`。`result`/`hint` 作一次性兼容保留。
 */
export interface ProbeRow {
  side?: 'wsl' | 'windows' | string
  target: string | null
  status?: string
  /** @deprecated 兼容旧字段名(后端统一成 `status` 后删) */
  result?: string
  level_reached?: string | null
  detail?: string | null
  /** @deprecated 兼容旧字段名(后端统一成 `detail` 后删) */
  hint?: string | null
  at?: string | null
}

/** 探测结论(00 §8.5):后端列名 `status`,旧实现叫 `result` */
export function probeStatusOf(row: ProbeRow): string {
  return row.status ?? row.result ?? 'UNKNOWN'
}

/** 诊断文字:后端 `detail`,旧实现 `hint` */
export function probeDetailOf(row: ProbeRow): string | null {
  return row.detail ?? row.hint ?? null
}

/**
 * #79/#79b 一轮自检的出参(02 #79 逐字 `{redroid_boot_ms, napcat_ok, winagent_ok, probes}`)。
 * 🔴 它是**一个对象**,不是行数组 —— 01 §4 的自检表要行,所以行由 `selftestRows()` 派生。
 */
export interface SelftestRun {
  run_id?: string | null
  redroid_boot_ms?: number | null
  napcat_ok?: boolean | null
  /** 已在运行的 NapCat 容器，例如「qq92 运行中」 */
  napcat_detail?: string | null
  /** 日常检查看到的企点 / QQ 容器。不是安装时那只一次性容器。 */
  account_containers?: { id: string; channel: string; running: boolean }[]
  winagent_ok?: boolean | null
  winagent_version?: string | null
  probes?: ProbeRow[]
  started_at?: string | null
  finished_at?: string | null
  /** 没有执行体的步骤(`{step, reason}`)—— 不假装 ok,渲染成 warn + 原因 */
  skipped?: { step: string; reason: string }[]
}

/**
 * #76 `?kind=observed` 的行(R6-58 (dc))。
 * `id` = `probe_targets_observed.id`(#76b 的 `observed_ids` 就是它,**不得用行下标**);
 * `in_config` = 该行是否已在 `settings['probe.targets']` 里(01 §2.7.9「默认只勾新增项」的判据)。
 */
export interface ObservedProbeRow {
  id: number
  account_id?: string | null
  channel?: Channel | null
  remote_host?: string | null
  remote_ip: string
  port: number
  proto?: string
  samples?: number
  first_seen_at?: string | null
  last_seen_at?: string | null
  adopted_at?: string | null
  in_config: boolean
}

/** #76b `PUT /settings/probe` 出参(R6-58 (db) 逐字四键) */
export interface AdoptProbeResult {
  /** 与入参同维度 = 行 id */
  adopted: number[]
  adopted_rows?: ObservedProbeRow[]
  /** 元素逐字 `"host:port"`,**无** `channel_` 前缀 */
  targets: string[]
  hosts_by_channel?: { qidian_hosts?: string[]; qq_hosts?: string[]; wechat_hosts?: string[] }
}

export interface SampleRow extends Pick<ObservedProbeRow,
  'remote_host' | 'remote_ip' | 'port'> {
  account_id: string
  channel: Channel
  proto: string
  samples: number
}

export interface SelftestRow {
  item: string
  label: string
  /**
   * `skip` = 灰「未探测」:**不计红黄、不阻断**(C-18,01 §2.7.9 探测结论表 `SKIPPED` 灰;
   * 01 M4-7「SKIPPED 不计红项,P-SETUP 步 3 不因它阻断」)。把「没测」显示成「有问题」= 界面说假话。
   */
  level: 'ok' | 'warn' | 'error' | 'skip'
  message?: string
}

/**
 * 探测 `detail` 的**已知枚举** → 中文(04 §3.4/§4/§9;真后端就发这些串)。
 * 枚举之外的 `detail` 是诊断摘要原文(errno、TLS issuer、HTTP 状态,04 §3.2),按原文显示。
 * ⚠️ 文案单一来源本应是 `i18n/zh-CN/codes.ts`(01 §2.9 约定 6);本批为守文件边界暂放这里,建议后续搬家。
 */
const PROBE_DETAIL_ZH: Record<string, string> = {
  not_configured: '目标未配置',
  agent_probe_disabled: 'Agent 未开启出网探测',
  agent_unreachable: 'Agent 不可达',
  wrong_side: '该目标不归这一侧探测',
}

/** 一条探测 → 人话一句:结论走 i18n 中文(不甩裸枚举),detail 已知枚举转中文、未知按原文 */
export function probeLineZh(r: ProbeRow): string {
  const status = probeStatusOf(r)
  const statusZh = PROBE_RESULTS[status]?.zh ?? `未知结论(${status})`
  const detail = probeDetailOf(r)
  const detailZh = detail ? (PROBE_DETAIL_ZH[detail] ?? detail) : ''
  return `${r.target ?? r.side ?? '?'}:${statusZh}${detailZh ? `(${detailZh})` : ''}`
}

const RUNTIME_REASON_ZH: Record<string, string> = {
  no_executor: '没有可调用的检查程序',
  no_qq: '没有已启用的 QQ',
  install_only: '这是安装时才会启动的一次性容器 qtrade-selftest（端口 16099），测完即删。日常检查不启动它。',
}

function boolRow(item: string, label: string, v: boolean | null | undefined, skipped: string | null): SelftestRow {
  if (v === true) return { item, label, level: 'ok' }
  if (v === false) return { item, label, level: 'error', message: skipped ?? '检查未通过' }
  // null/undefined = 没跑(本期没有执行体)⇒ warn + 原因,**不假装 ok**
  return { item, label, level: 'warn', message: skipped ?? '未执行' }
}

/** #79/#79b 的一轮对象 → 01 §4 自检表的行;已经是行数组就原样用 */
export function selftestRows(run: SelftestRun | SelftestRow[] | null | undefined): SelftestRow[] {
  if (!run) return []
  if (Array.isArray(run)) return run
  const why = (step: string): string | null => run.skipped?.find((x) => x.step === step)?.reason ?? null
  const reason = why('napcat')
  const detail = reason ? RUNTIME_REASON_ZH[reason] ?? reason : null
  const napcat = boolRow('napcat', 'NapCat 可用', run.napcat_ok, detail)
  if (reason === 'install_only' || reason === 'no_qq') {
    napcat.level = 'skip'
    napcat.message = RUNTIME_REASON_ZH[reason]
  }
  if (run.napcat_detail) napcat.message = run.napcat_detail
  const containers = run.account_containers ?? []
  const rows: SelftestRow[] = [napcat]
  // 只有安装向导真的启动过 qtrade-selftest 才有耗时。日常检查不启动它，结果里不能留「未探测」。
  if (run.redroid_boot_ms != null) {
    rows.unshift({ item: 'redroid_boot', label: '一次性安装容器', level: 'ok', message: `${run.redroid_boot_ms} ms` })
  }
  if (containers.length) {
    const up = containers.filter((row) => row.running)
    rows.push({
      item: 'account_containers',
      label: '账号容器',
      level: up.length === containers.length ? 'ok' : up.length ? 'warn' : 'error',
      message: containers.map((row) => `${row.id} ${row.running ? '运行中' : '未运行'}`).join('、'),
    })
  }
  rows.push(
    boolRow(
      'winagent',
      `WinAgent 健康${run.winagent_version ? `(${run.winagent_version})` : ''}`,
      run.winagent_ok,
      why('winagent'),
    ),
  )
  const probes = run.probes ?? []
  if (probes.length) {
    /**
     * 色按 01 §2.7.9 探测结论表的**芯片色**单一来源(`PROBE_RESULTS[*].tone`),不再自列枚举名
     * (原先写死的 `FAIL/TCP_FAIL/BLOCKED` 在 00 §8.5 里根本不存在 ⇒ 真红项 `TCP_TIMEOUT`/
     * `PROXY_REQUIRED`/`BLOCKED_BY_POLICY` 反而被判成黄)。`SKIPPED`(tone=`na`)不计红黄:
     * 全是 `na` ⇒ 整行灰 `skip`;与 OK 混排时按 OK 算。
     */
    /** 未知结论不伪装成「正常」:按黄处理(诚实标不确定),色/文案仍走 i18n 单一来源 */
    const tones = probes.map(r => PROBE_RESULTS[probeStatusOf(r)]?.tone ?? 'warn')
    let level: SelftestRow['level'] = 'ok'
    if (tones.includes('fail')) level = 'error'
    else if (tones.includes('warn')) level = 'warn'
    else if (tones.every(t => t === 'na')) level = 'skip'
    rows.push({
      item: 'probes',
      label: `连通性探测(${probes.length} 项)`,
      level,
      message: probes.map(probeLineZh).join('、'),
    })
  }
  return rows
}
