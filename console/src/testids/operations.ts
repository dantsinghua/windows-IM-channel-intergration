import { fixedIds } from './fixed'

/* ─────────────── P-LOG ─────────────── */

export const log = {
  tab: (k: 'command' | 'api' | 'system' | 'alerts') => `qt-log-tab-${k}`,
  filter: (k: 'account' | 'op' | 'code' | 'actor' | 'since' | 'until') => `qt-log-filter-${k}`,
  ...fixedIds('qt-log',
    'qt-log-search', 'qt-log-load-more', 'qt-log-table',
  ),
  row: (n: number | string) => `qt-log-row-${n}`,
  rowTrace: (n: number | string) => `qt-log-row-${n}-trace`,
  ...fixedIds('qt-log', 'qt-log-trace-drawer', 'qt-log-export'),
} as const

export const LOG_FILTER_KEYS = ['account', 'op', 'code', 'actor', 'since', 'until'] as const

/* ─────────────── P-MAIL ─────────────── */

export const MAIL_BLOCKS = ['danger', 'health', 'inbox', 'outbox', 'cleanup'] as const

export const mail = {
  block: (b: (typeof MAIL_BLOCKS)[number] | string) => `qt-mail-block-${b}`,
  disabledHint: 'qt-mail-disabled-hint',
  disabledGotoSettings: 'qt-mail-goto-settings',
  ...fixedIds('qt-mail',
    'qt-mail-refresh', 'qt-mail-danger-note', 'qt-mail-danger-list',
  ),
  dangerRow: (n: number | string) => `qt-mail-danger-row-${n}`,
  dangerRowTtl: (n: number | string) => `qt-mail-danger-row-${n}-ttl`,
  dangerRowApprove: (n: number | string) => `qt-mail-danger-row-${n}-approve`,
  dangerRowReject: (n: number | string) => `qt-mail-danger-row-${n}-reject`,
  healthCard: 'qt-mail-health-card',
  healthRoute: (scope: string) => `qt-mail-health-route-${scope}`,
  healthRouteItem: (scope: string, k: string) => `qt-mail-health-route-${scope}-${k}`,
  health: (k: string) => `qt-mail-health-${k}`,
  ...fixedIds('qt-mail', 'qt-mail-health-proto-fallback', 'qt-mail-health-junk-hint'),
  inboxFilter: (k: 'route' | 'status' | 'since' | 'until' | 'q') => `qt-mail-inbox-filter-${k}`,
  inboxRow: (n: number | string) => `qt-mail-inbox-row-${n}`,
  inboxRowRoute: (n: number | string) => `qt-mail-inbox-row-${n}-route`,
  inboxRowTrace: (n: number | string) => `qt-mail-inbox-row-${n}-trace`,
  inboxRowDetail: (n: number | string) => `qt-mail-inbox-row-${n}-detail`,
  inboxRowReparse: (n: number | string) => `qt-mail-inbox-row-${n}-reparse`,
  inboxDetailDrawer: 'qt-mail-inbox-detail-drawer',
  inboxDetail: (k: 'template' | 'op' | 'args' | 'target' | 'reqid' | 'sig') => `qt-mail-inbox-detail-${k}`,
  ...fixedIds('qt-mail', 'qt-mail-inbox-detail-trace', 'qt-mail-inbox-detail-result'),
  outboxRow: (n: number | string) => `qt-mail-outbox-row-${n}`,
  outboxRowResend: (n: number | string) => `qt-mail-outbox-row-${n}-resend`,
  outboxRowDiscard: (n: number | string) => `qt-mail-outbox-row-${n}-discard`,
  ...fixedIds('qt-mail', 'qt-mail-outbox-resend-receipt', 'qt-mail-cleanup-log'),
  cleanupRow: (n: number | string) => `qt-mail-cleanup-row-${n}`,
  ...fixedIds('qt-mail',
    'qt-mail-cleanup-run', 'qt-mail-error-banner', 'qt-mail-testmode-banner',
  ),
} as const

/** 健康块状态项 */
export const MAIL_HEALTH_ITEMS = [
  'proto', 'watermark', 'last-success', 'idle', 'failures', 'quota', 'outbox', 'cleanup',
] as const

/* ─────────────── P-ENV ─────────────── */

export const ENV_VERSION_ITEMS = [
  'console', 'agent', 'winagent', 'winagent-user', 'kernel', 'wsl', 'docker', 'distro',
] as const

export const ENV_SNAPSHOT_ITEMS = [
  'netstate', 'proxy', 'vpn', 'subnet', 'hostip', 'mtu', 'clock', 'wslconfig', 'pending-restart',
] as const

export const env = {
  version: (k: string) => `qt-env-version-${k}`,
  ...fixedIds('qt-env', 'qt-env-selfcheck-run', 'qt-env-selfcheck-table'),
  selfcheckRow: (item: string) => `qt-env-selfcheck-row-${item}`,
  snapshot: (k: string) => `qt-env-snapshot-${k}`,
  ...fixedIds('qt-env',
    'qt-env-docker-cidr', 'qt-env-docker-conflict', 'qt-env-probe-run',
  ),
  probeRunTarget: (target: string) => `qt-env-probe-run-${target}`,
  probeTable: 'qt-env-probe-table',
  probeRow: (target: string) => `qt-env-probe-row-${target}`,
  ...fixedIds('qt-env', 'qt-env-probe-sample', 'qt-env-sample-table'),
  sampleRow: (account: string, n: number | string) => `qt-env-sample-row-${account}-${n}`,
  sampleRowPick: (account: string, n: number | string) => `qt-env-sample-row-${account}-${n}-pick`,
  ...fixedIds('qt-env', 'qt-env-sample-apply', 'qt-env-sample-apply-modal'),
  pubep: (k: 'ip' | 'host' | 'dns' | 'changed') => `qt-env-pubep-${k}`,
  pubepHistory: 'qt-env-pubep-history',
  pubepHistoryRow: (n: number | string) => `qt-env-pubep-history-row-${n}`,
  ...fixedIds('qt-env',
    'qt-env-wxblock-domains', 'qt-env-wxblock-state', 'qt-env-wechat-disk-warn',
    'qt-env-wxblock-toggle', 'qt-env-kernel-reapply', 'qt-env-kernel-rollback', 'qt-env-distro-repair',
    'qt-env-firewall-fix', 'qt-env-docker-proxy', 'qt-env-wsl-restart', 'qt-env-wsl-restart-modal',
    'qt-env-diag-export', 'qt-env-diag-with-shots', 'qt-env-open-logs',
  ),
} as const

/* ─────────────── P-SCREEN ─────────────── */

export const screen = {
  thumb: (id: string) => `qt-screen-thumb-${id}`,
  thumbStart: (id: string) => `qt-screen-thumb-${id}-start`,
  qqHint: (id: string) => `qt-screen-qq-hint-${id}`,
  canvas: 'qt-screen-canvas',
  // 02 #34 控制帧没有旋转:01 §4 工具条枚举里的「旋转」按钮已不渲染(待文档方出裁决删条)
  tool: (t: 'back' | 'home' | 'shot' | 'keyboard') => `qt-screen-tool-${t}`,
  perfMenu: 'qt-screen-perf-menu',
  perf: (p: 'focus30' | 'focus15' | 'thumb10' | 'retry-hw') => `qt-screen-perf-${p}`,
  ...fixedIds('qt-screen',
    'qt-screen-status-decoder', 'qt-screen-status-fps', 'qt-screen-status-latency',
    'qt-screen-status-stream-dot', 'qt-screen-degrade-tag', 'qt-screen-shot-preview',
    'qt-screen-shot-save', 'qt-screen-login-hint',
  ),
  // R6-72 只读提示(R 令牌 4403 / 403);01 §4 P-SCREEN 已登记
  ...fixedIds('qt-screen', 'qt-screen-readonly-banner', 'qt-screen-readonly-reconnect'),
} as const

export const SCREEN_TOOLS = ['back', 'home', 'shot', 'keyboard'] as const
export const SCREEN_PERF_ITEMS = ['focus30', 'focus15', 'thumb10', 'retry-hw'] as const

/* ─────────────── P-CMD ─────────────── */

export const cmd = {
  mode: (m: 'single' | 'broadcast') => `qt-cmd-mode-${m}`,
  ...fixedIds('qt-cmd', 'qt-cmd-account', 'qt-cmd-broadcast-pick'),
  cap: (op: string) => `qt-cmd-cap-${op}`,
  capTag: (op: string) => `qt-cmd-cap-tag-${op}`,
  form: 'qt-cmd-form',
  field: (name: string) => `qt-cmd-field-${name}`,
  ...fixedIds('qt-cmd',
    'qt-cmd-session-pick', 'qt-cmd-idem', 'qt-cmd-idem-regen', 'qt-cmd-confirm', 'qt-cmd-timeout',
    'qt-cmd-run', 'qt-cmd-result-code',
  ),
  result: (k: 'cost' | 'source' | 'state' | 'trace') => `qt-cmd-result-${k}`,
  ...fixedIds('qt-cmd', 'qt-cmd-result-ocr-review', 'qt-cmd-result-json'),
  resultShot: (k: 'before' | 'after') => `qt-cmd-result-shot-${k}`,
  ...fixedIds('qt-cmd',
    'qt-cmd-result-recheck', 'qt-cmd-result-retry', 'qt-cmd-result-gohuman', 'qt-cmd-copy-curl',
  ),
  history: (n: number | string) => `qt-cmd-history-${n}`,
  historyReplay: 'qt-cmd-history-replay',
  broadcastResult: (id: string) => `qt-cmd-broadcast-result-${id}`,
} as const

/* ─────────────── P-FLOW ─────────────── */

export const flow = {
  list: 'qt-flow-list',
  row: (wf: string) => `qt-flow-row-${wf}`,
  rowRun: (wf: string) => `qt-flow-row-${wf}-run`,
  rowYaml: (wf: string) => `qt-flow-row-${wf}-yaml`,
  ...fixedIds('qt-flow',
    'qt-flow-run-accounts', 'qt-flow-run-inputs', 'qt-flow-run-submit',
  ),
  run: (runId: string) => `qt-flow-run-${runId}`,
  runStep: (runId: string, step: string) => `qt-flow-run-${runId}-step-${step}`,
  runPausedHint: 'qt-flow-run-paused-hint',
  stepShot: (step: string) => `qt-flow-step-${step}-shot`,
  stepGohuman: (step: string) => `qt-flow-step-${step}-gohuman`,
  runCancel: 'qt-flow-run-cancel',
} as const

/* ─────────────── P-MSG ─────────────── */

export const msg = {
  sessionList: 'qt-msg-session-list',
  session: (sid: string) => `qt-msg-session-${sid}`,
  ...fixedIds('qt-msg', 'qt-msg-session-all', 'qt-msg-session-search'),
  filter: (k: 'account' | 'dir' | 'type' | 'since' | 'until' | 'q') => `qt-msg-filter-${k}`,
  ...fixedIds('qt-msg',
    'qt-msg-filter-ocr-review', 'qt-msg-q-hint', 'qt-msg-search', 'qt-msg-list',
  ),
  row: (id: string) => `qt-msg-row-${id}`,
  rowSource: (id: string) => `qt-msg-row-${id}-source`,
  rowOcrReview: (id: string) => `qt-msg-row-${id}-ocr-review`,
  rowLate: (id: string) => `qt-msg-row-${id}-late`,
  rowOriginExternal: (id: string) => `qt-msg-row-${id}-origin-external`,
  rowReply: (id: string) => `qt-msg-row-${id}-reply`,
  rowReplyJump: (id: string) => `qt-msg-row-${id}-reply-jump`,
  ...fixedIds('qt-msg',
    'qt-msg-new-banner', 'qt-msg-detail', 'qt-msg-media-preview', 'qt-msg-media-download',
    'qt-msg-media-pending', 'qt-msg-raw-view', 'qt-msg-export', 'qt-msg-export-with-media',
    'qt-msg-export-progress', 'qt-msg-export-cancel', 'qt-msg-export-download',
  ),
} as const
