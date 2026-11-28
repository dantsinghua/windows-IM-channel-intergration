import { fixedIds } from './testids/fixed'

export * from './testids/accounts'
export * from './testids/operations'
export * from './testids/settings'

/**
 * `data-testid` 全表(01 §4 —— 唯一出处,其它分册自造的 ID 作废,C-45)。
 *
 * 命名 `qt-{页面小写}-{元素}`;带 `{id}` 的元素在运行时拼接。
 * 页面与组件一律从本文件取 id,不在模板里手写字符串;
 * `tests/unit/testids-coverage.spec.ts` 从 docs/01 §4 反解全表并断言本文件逐条覆盖。
 */

/* ─────────────── 全局外框 shell ─────────────── */

/** 导航段名(= 路由 = 页面 ID 小写) */
export const NAV_SEGMENTS = [
  'dash', 'res', 'acct', 'screen', 'cmd', 'flow', 'msg', 'mail', 'env', 'set', 'log',
] as const
export type NavSegment = (typeof NAV_SEGMENTS)[number]

export const shell = {
  nav: (seg: NavSegment | string) => `qt-shell-nav-${seg}`,
  ...fixedIds('qt-shell',
    'qt-shell-nav-collapse', 'qt-shell-ws-dot', 'qt-shell-res-chip', 'qt-shell-alert-bell',
  ),
  alertItem: (n: number | string) => `qt-shell-alert-item-${n}`,
  ...fixedIds('qt-shell',
    'qt-shell-theme-toggle', 'qt-shell-gate', 'qt-shell-gate-retry', 'qt-shell-gate-login-hint',
    'qt-shell-sync-banner', 'qt-shell-watermark-banner',
  ),
} as const

/* ─────────────── P-SETUP ─────────────── */

export const setup = {
  steps: 'qt-setup-steps',
  // R6-84(2026-10-10):`qt-setup-notice-text / -fixed / -ack` 随「阅读须知」步退役,01 §4 已标「不再要求渲染」
  ...fixedIds('qt-setup',
    'qt-setup-next', 'qt-setup-prev', 'qt-setup-cancel', 'qt-setup-conn-agent',
    'qt-setup-conn-winagent', 'qt-setup-conn-retry', 'qt-setup-selfcheck-run',
    'qt-setup-selfcheck-table',
  ),
  loginAdd: (ch: string) => `qt-setup-login-${ch}-add`,
  ...fixedIds('qt-setup',
    'qt-setup-login-skip', 'qt-setup-autolaunch', 'qt-setup-tray-on-close', 'qt-setup-finish',
  ),
} as const

/* ─────────────── P-DASH ─────────────── */

export const dash = {
  ...fixedIds('qt-dash', 'qt-dash-pool-wsl', 'qt-dash-pool-windows'),
  canadd: (ch: string) => `qt-dash-canadd-${ch}`,
  add: (ch: string) => `qt-dash-add-${ch}`,
  ...fixedIds('qt-dash', 'qt-dash-wechat-switch', 'qt-dash-wechat-slot'),
  acctSummary: (channel: string) => `qt-dash-acct-summary-${channel}`,
  alertList: 'qt-dash-alert-list',
  alertItem: (n: number | string) => `qt-dash-alert-item-${n}`,
  alertItemAction: (n: number | string, act: string) => `qt-dash-alert-item-${n}-action-${act}`,
  ...fixedIds('qt-dash',
    'qt-dash-res-mem', 'qt-dash-res-disk', 'qt-dash-cleanup', 'qt-dash-mail-health',
  ),
  sys: (what: string) => `qt-dash-sys-${what}`,
  emptyAdd: (channel: string) => `qt-dash-empty-add-${channel}`,
} as const

/** qt-dash-sys-{agent|winagent|winagent-user|ws|kernel|docker} */
export const DASH_SYS_DOTS = ['agent', 'winagent', 'winagent-user', 'ws', 'kernel', 'docker'] as const

/* ─────────────── P-RES(E-19) ─────────────── */

export const res = {
  refresh: 'qt-res-refresh',
  col: (which: 'host' | 'ours') => `qt-res-col-${which}`,
  memHost: (k: 'total' | 'used' | 'avail') => `qt-res-mem-host-${k}`,
  memVmmem: 'qt-res-mem-vmmem',
  memProc: (p: 'agent' | 'winagent' | 'console') => `qt-res-mem-proc-${p}`,
  memAcct: (id: string, k: 'anon' | 'current') => `qt-res-mem-acct-${id}-${k}`,
  ...fixedIds('qt-res', 'qt-res-mem-wechat', 'qt-res-mem-chatlog'),
  memBudget: (ch: string) => `qt-res-mem-budget-${ch}`,
  memBudgetCalibrate: (ch: string) => `qt-res-mem-budget-${ch}-calibrate`,
  cpuHost: (k: 'cores' | 'load') => `qt-res-cpu-host-${k}`,
  cpuAcct: (id: string) => `qt-res-cpu-acct-${id}`,
  cpuProc: (name: string) => `qt-res-cpu-proc-${name}`,
  diskPart: (mount: string, k: 'total' | 'free') => `qt-res-disk-part-${mount}-${k}`,
  ...fixedIds('qt-res', 'qt-res-disk-watermark', 'qt-res-disk-degrade-list'),
  diskDegrade: (action: string) => `qt-res-disk-degrade-${action}`,
  diskDir: (dir: string) => `qt-res-disk-dir-${dir}`,
  ...fixedIds('qt-res', 'qt-res-disk-retention', 'qt-res-disk-vhdx-diff'),
  chart: (k: 'mem' | 'cpu' | 'disk') => `qt-res-chart-${k}`,
  chartAlertMark: (n: number | string) => `qt-res-chart-alert-mark-${n}`,
  ...fixedIds('qt-res',
    'qt-res-mem-watermark', 'qt-res-lru-note', 'qt-res-lru-list',
  ),
  lruRow: (id: string) => `qt-res-lru-row-${id}`,
  lruRowStop: (id: string) => `qt-res-lru-row-${id}-stop`,
  ...fixedIds('qt-res',
    'qt-res-action-cleanup', 'qt-res-action-cleanup-progress', 'qt-res-action-cleanup-result',
    'qt-res-action-calibrate', 'qt-res-action-calibrate-progress', 'qt-res-action-calibrate-result',
    'qt-res-action-open-env',
  ),
} as const

/** 我方目录占用条形的 {dir} 取值 */
export const RES_DIRS = ['db', 'media', 'mail', 'accounts', 'backup', 'vhdx'] as const
