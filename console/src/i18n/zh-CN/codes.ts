/**
 * 结果码 / 状态码 / 告警码 / 枚举 → 中文对照。
 *
 * 单一来源(01 §2.9 约定 6、§2.10):页面与组件一律从本文件取文案,不得自写中文。
 * 机器码枚举的唯一来源在 02(告警码 §3.7、枚举总表 §3.9)与 00(§8.1/§8.3/§8.5/§8.6);
 * 本文件只配中文与引导动作,不新增码。
 */

import type { Severity } from './codes/alerts'

export * from './codes/accounts'
export * from './codes/alerts'
export * from './codes/operations'

/* ────────────────────────── 结果码(00 §8.3 / 01 §2.10) ────────────────────────── */
export type ResultCode = keyof typeof resultDefinitions

/** 芯片色令牌(01 §2.9 设计令牌) */
export type CodeTone = 'ok' | 'pending' | 'fail' | 'blocked' | 'na'

export interface ResultCodeMeta {
  /** 中文文案 */
  zh: string
  /** 芯片色令牌 --qt-code-{tone} */
  tone: CodeTone
  /** 附带动作的说明(01 §2.10 第四列;没有则空) */
  action?: string
}

const resultDefinitions = {
  OK: { zh: '成功', tone: 'ok' },
  DELIVERED: { zh: '已送达(读回确认)', tone: 'ok', action: '显示 confirmed_by / confirm_ms' },
  SEND_CALLED_BUT_UNCONFIRMED: { zh: '已发出,期限内未读回确认(待核)', tone: 'pending', action: '再查一次(同幂等键)' },
  SEND_FAILED: { zh: '发送失败', tone: 'fail', action: '重试(同幂等键)' },
  IDEMPOTENT_REPLAY: { zh: '重复请求,已返回上次结果', tone: 'na' },
  GATE_BLOCKED: { zh: '被安全闸拦截(对象校验/出口词表/自定义闸)', tone: 'blocked' },
  UNSUPPORTED: { zh: '该通道不支持此能力', tone: 'na' },
  NOT_APPLICABLE: { zh: '该通道无此概念(不算失败)', tone: 'na' },
  NOT_READY: { zh: '界面或服务未就绪,稍后重试', tone: 'pending', action: '重试' },
  TARGET_NOT_FOUND: { zh: '会话/联系人/消息不存在', tone: 'fail' },
  LOGIN_REQUIRED: { zh: '账号已掉线,需要重新登录', tone: 'pending', action: '去画面' },
  CAPTCHA_REQUIRED: { zh: '需要人工完成验证', tone: 'pending', action: '去画面' },
  TIMEOUT: { zh: '超时(超过 timeout_ms)', tone: 'fail', action: '重试' },
  RESOURCE_EXHAUSTED: { zh: '资源不足', tone: 'fail', action: '显示 Agent 给的替代方案原文' },
  INVALID_ARGS: { zh: '参数错误', tone: 'fail' },
  UNAUTHORIZED: { zh: '令牌无效或已过期', tone: 'fail' },
  FORBIDDEN: { zh: '当前令牌无此权限', tone: 'fail' },
  RATE_LIMITED: { zh: '请求过于频繁', tone: 'pending', action: '自动退避后重试' },
  INTERNAL: { zh: '内部错误', tone: 'fail', action: '去环境页导出诊断包' },
  DISK_FULL: { zh: '本地磁盘空间不足,已暂停写入并触发清理', tone: 'fail', action: '去环境页 / 立即清理' },
  // 🔴 R6-58 (ca):00 §8.3 本轮补登 `CONFIRM_REQUIRED` —— 高危 op 经邮件触发后**已受理、停在待控制台确认、尚未执行**。
  //   语气用 `pending` 而不是 `fail`:它不是失败,是在等人批;文案里给出下一步该去哪儿点。
  CONFIRM_REQUIRED: { zh: '已受理,等待在机器人采集终端确认后才会执行', tone: 'pending', action: '去邮件页待确认列表' },
  CONFIRM_EXPIRED: { zh: '该确认已过期,已自动作废', tone: 'na' },
} satisfies Record<string, ResultCodeMeta>
export const RESULT_CODES: Record<ResultCode, ResultCodeMeta> = resultDefinitions

/**
 * `INVALID_ARGS` 的 `error.reason` 专属文案(R6-48,02 §3.10)。
 * 命中时取代通用「参数错误」,并标红对应输入框、不给「重试」。
 */
export const INVALID_ARGS_REASONS: Record<string, string> = {
  text_has_control_chars: '正文含不可见控制字符(表情转义/控制符),请删除后重发',
}

/** approve 复算失败(R6-29):不走通用「内部错误」文案 */
export const ARGS_DIGEST_MISMATCH_TEXT = '指令参数与受理时不一致,已拒绝执行(疑似数据被改动)'

export function resultCodeText(code: string, reason?: string | null): string {
  if (code === 'INVALID_ARGS' && reason && INVALID_ARGS_REASONS[reason]) {
    return INVALID_ARGS_REASONS[reason]
  }
  return RESULT_CODES[code as ResultCode]?.zh ?? code
}

export function resultCodeTone(code: string): CodeTone {
  return RESULT_CODES[code as ResultCode]?.tone ?? 'na'
}

/** 企点「读取已降级」横幅只认这两个码(R6-50:不得扩到 STUCK/GAP) */
export const QIDIAN_READ_DEGRADED_CODES = ['QIDIAN_NOT_ROOT', 'QIDIAN_DB_UNAVAILABLE'] as const

/** P-MAIL 顶部横幅承接的六码(R6-35;MAIL_PROTOCOL_FALLBACK 不上横幅) */
export const MAIL_BANNER_CODES = [
  'MAIL_AUTH_FAILED', 'MAIL_INBOUND_STALLED', 'MAIL_PAUSED_DISK_FULL',
  'MAIL_WATERMARK_STALLED', 'MAIL_ROUTE_UNRESOLVED', 'MAIL_ENDPOINT_CHANGED',
] as const

/** hint_actions 取值(02 §3.7 末 / 04 §4);未知动作只显示不落按钮 */
export const HINT_ACTIONS: Record<string, string> = {
  wsl_restart_when_convenient: '方便时重启 WSL',
  open_env: '去环境页',
  open_logs: '查看系统日志',
  wechat_reinstall_bundled: '用随包版本重装微信',
  fix_firewall: '修复防火墙规则',
  calibrate: '去资源页校准',
  wechat_switch: '去切换微信账号',
  retry_key: '重试取钥',
  open_account: '去账号页',
  open_mail: '去邮件页',
}

export const SEVERITY_TEXT: Record<Severity, string> = {
  info: '提示',
  warn: '警告',
  crit: '严重',
}

/* ────────────────────────── 邮件收件状态(06 §2.3.5) ────────────────────────── */
export const MAIL_INBOX_STATUS: Record<string, string> = {
  RECEIVED: '已取信',
  ACCEPTED: '已进总线',
  DONE: '已执行',
  RECEIPT_SENT: '已回执',
  RECEIPT_SKIPPED: '不回执',
  UNSUPPORTED: '非本模板',
  OUT_OF_SCOPE: '范围外(只登记)',
  OVERSIZE: '超限(只登记元数据,未取正文)',
  PARSE_FAILED: '解析失败',
  SENDER_DENIED: '发件人不在白名单',
  SIG_INVALID: '签名无效',
  EXPIRED: '已过期',
  DUPLICATE: '重复投递',
  DUPLICATE_NONCE: '重复 nonce',
  OP_DENIED: '操作不允许',
  TARGET_NOT_FOUND: '目标不存在',
  INGEST_ERROR: '落库异常',
  CONFIRM_REQUIRED: '待机器人采集终端确认',
  CONFIRM_EXPIRED: '确认已过期',
  ROUTE_MISMATCH: '账号不属于本路由',
}

/** OP_DENIED 的 reason 前缀三值(R6-29);前缀缺失/未知回落「操作不允许」 */
export const OP_DENIED_REASONS: { prefix: string; zh: string; red: boolean }[] = [
  { prefix: 'NOT_ALLOWED:', zh: '该操作未在邮件白名单内', red: false },
  { prefix: 'REJECTED:', zh: '已在机器人采集终端驳回', red: false },
  { prefix: 'ARGS_TAMPERED:', zh: ARGS_DIGEST_MISMATCH_TEXT, red: true },
]

export function mailInboxStatusText(status: string, reason?: string | null): { zh: string; red: boolean } {
  if (status === 'OP_DENIED') {
    const hit = OP_DENIED_REASONS.find((r) => (reason ?? '').startsWith(r.prefix))
    if (hit) return { zh: hit.zh, red: hit.red }
    return { zh: MAIL_INBOX_STATUS.OP_DENIED, red: false }
  }
  return { zh: MAIL_INBOX_STATUS[status] ?? status, red: false }
}

/* ────────────────────────── 通道 / 网络形态 / 其它枚举 ────────────────────────── */
export type Channel = 'qidian' | 'qq' | 'wechat'

export const CHANNELS: Channel[] = ['qidian', 'qq', 'wechat']

export const CHANNEL_TEXT: Record<Channel, string> = {
  qidian: '企点',
  qq: 'QQ',
  wechat: '微信',
}

/**
 * 邮件路由列(`#58`/`#61` 的派生列 `route`)的中文显示。
 * 🔴 后端下发的是 **scope 名**(`default` / `qidian|qq|wechat` / `<account_id>`,
 * backend-api-4 §1 P-1),不是中文显示名 —— 原样渲染会在界面上甩英文枚举。
 * 认不出来的值(按账号覆盖时就是账号 id)原样显示,空值给「—」。
 */
export function mailRouteText(scope: string | null | undefined): string {
  if (!scope) return '—'
  if (scope === 'default') return '全局默认'
  return CHANNEL_TEXT[scope as Channel] ?? scope
}

export const CHANNEL_TOKEN: Record<Channel, string> = {
  qidian: '--qt-ch-qidian',
  qq: '--qt-ch-qq',
  wechat: '--qt-ch-wechat',
}

export const NET_STATE_TEXT: Record<string, string> = {
  DIRECT: '直连',
  SYSTEM_PROXY: '机器级代理',
  VPN_ACTIVE: 'VPN 已连接',
  VPN_ACTIVE_WITH_PROXY: 'VPN + 代理',
  OFFLINE: '离线',
}

export const KERNEL_STATE_TEXT: Record<string, string> = {
  DEFAULT: '系统默认内核',
  OURS: '我方内核',
  OURS_STALE: '我方内核(版本较旧)',
  OTHER_CUSTOM: '其它自定义内核',
}

export const WSL_STATE_TEXT: Record<string, string> = {
  NONE: '未安装 WSL',
  FEATURE_OFF: 'WSL 功能未开启',
  WSL1_ONLY: '仅 WSL1',
  WSL2_INBOX: 'WSL2(系统内置)',
  WSL2_STORE: 'WSL2(应用商店版)',
  VIRT_DISABLED: '虚拟化未开启',
  POLICY_BLOCKED: '被策略阻止',
}
