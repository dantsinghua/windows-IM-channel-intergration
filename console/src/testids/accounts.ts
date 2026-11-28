import { fixedIds } from './fixed'

/* ─────────────── P-ACCT-DETAIL ─────────────── */

export const ACCT_DETAIL_TABS = [
  'overview', 'runtime', 'identity', 'login', 'caps', 'settings', 'recent', 'resource',
] as const
export type AcctDetailTab = (typeof ACCT_DETAIL_TABS)[number]

export const acctDetail = {
  drawer: 'qt-acct-detail-drawer',
  tab: (t: AcctDetailTab | string) => `qt-acct-detail-tab-${t}`,
  ...fixedIds('qt-acct-detail', 'qt-acct-detail-state-card', 'qt-acct-detail-state-card-login-phase'),
  stateCardAction: (act: string) => `qt-acct-detail-state-card-action-${act}`,
  ...fixedIds('qt-acct-detail',
    'qt-acct-detail-read-degraded', 'qt-acct-detail-login-password',
    'qt-acct-detail-login-password-modal', 'qt-acct-detail-login-password-submit',
    'qt-acct-detail-label-edit', 'qt-acct-detail-label-save',
  ),
  op: (o: 'start' | 'stop' | 'restart' | 'screen') => `qt-acct-detail-${o}`,
  ...fixedIds('qt-acct-detail',
    'qt-acct-detail-delete', 'qt-acct-detail-purge', 'qt-acct-detail-purge-modal',
    'qt-acct-detail-purge-input', 'qt-acct-detail-purge-confirm', 'qt-acct-detail-copy-adb',
    'qt-acct-detail-adb-reconnect', 'qt-acct-detail-stream-rebuild',
  ),
  health: (h: string) => `qt-acct-detail-health-${h}`,
  ...fixedIds('qt-acct-detail',
    'qt-acct-detail-webui-open', 'qt-acct-detail-webui-close', 'qt-acct-detail-webui-countdown',
    'qt-acct-detail-export-qqdata', 'qt-acct-detail-export-progress', 'qt-acct-detail-cred-status',
    'qt-acct-detail-autostop', 'qt-acct-detail-autostop-note', 'qt-acct-detail-cred-update',
    'qt-acct-detail-cred-clear',
  ),
  cap: (op: string) => `qt-acct-detail-cap-${op}`,
  settings: (k: string) => `qt-acct-detail-settings-${k}`,
  settingsSave: 'qt-acct-detail-settings-save',
  recent: (trace: string) => `qt-acct-detail-recent-${trace}`,
  resField: (k: 'quota' | 'anon' | 'current' | 'max' | 'cpu') => `qt-acct-detail-res-${k}`,
} as const

/** 账号级设置控件(05 §2.5.5) */
export const ACCT_DETAIL_SETTING_KEYS = [
  'send-interval', 'send-jitter', 'send-max', 'allowlist', 'gates', 'log-body', 'retention', 'auto-recover',
] as const

/** per-account 健康项 H04–H08 */
export const ACCT_DETAIL_HEALTH_ITEMS = ['h04', 'h05', 'h06', 'h07', 'h08'] as const

/* ─────────────── P-ACCT ─────────────── */

export const acct = {
  group: (channel: string) => `qt-acct-group-${channel}`,
  add: (ch: string) => `qt-acct-add-${ch}`,
  ...fixedIds('qt-acct',
    'qt-acct-wechat-slot', 'qt-acct-wechat-pending-countdown', 'qt-acct-wechat-pending-cancel',
    'qt-acct-wechat-holder-fault', 'qt-acct-wechat-holder-force-release',
    'qt-acct-wechat-holder-force-release-confirm', 'qt-acct-wechat-switch',
  ),
  wechatHistorySwitch: (wxid: string) => `qt-acct-wechat-history-${wxid}-switch`,
  batchSelect: (id: string) => `qt-acct-batch-select-${id}`,
  ...fixedIds('qt-acct', 'qt-acct-batch-start', 'qt-acct-batch-stop'),
  row: (id: string) => `qt-acct-row-${id}`,
  rowState: (id: string) => `qt-acct-row-${id}-state`,
  rowStart: (id: string) => `qt-acct-row-${id}-start`,
  rowStop: (id: string) => `qt-acct-row-${id}-stop`,
  rowRestart: (id: string) => `qt-acct-row-${id}-restart`,
  rowScreen: (id: string) => `qt-acct-row-${id}-screen`,
  rowDetail: (id: string) => `qt-acct-row-${id}-detail`,
  rowMore: (id: string) => `qt-acct-row-${id}-more`,
  rowDisable: (id: string) => `qt-acct-row-${id}-disable`,
  rowEnable: (id: string) => `qt-acct-row-${id}-enable`,
  rowDelete: (id: string) => `qt-acct-row-${id}-delete`,
  rowLogout: (id: string) => `qt-acct-row-${id}-logout`,
  rowSwitch: (id: string) => `qt-acct-row-${id}-switch`,
  ...fixedIds('qt-acct',
    'qt-acct-delete-modal', 'qt-acct-delete-confirm', 'qt-acct-delete-cancel',
  ),
  emptyAdd: (channel: string) => `qt-acct-empty-${channel}-add`,
  staleBanner: 'qt-acct-stale-banner',
} as const

/* ─────────────── P-ACCT-NEW ─────────────── */

export const acctNew = {
  channel: (ch: string) => `qt-acct-new-channel-${ch}`,
  ...fixedIds('qt-acct-new',
    'qt-acct-new-steps', 'qt-acct-new-prev', 'qt-acct-new-next', 'qt-acct-new-cancel',
    'qt-acct-new-res-card', 'qt-acct-new-res-reject', 'qt-acct-new-res-alt-qq',
    'qt-acct-new-res-alt-goacct', 'qt-acct-new-label', 'qt-acct-new-profile-random',
    'qt-acct-new-profile-pick', 'qt-acct-new-account', 'qt-acct-new-secret', 'qt-acct-new-secret-eye',
    'qt-acct-new-remember', 'qt-acct-new-create', 'qt-acct-new-progress', 'qt-acct-new-prompt-card',
    'qt-acct-new-goto-screen', 'qt-acct-new-password-modal', 'qt-acct-new-password-submit',
    'qt-acct-new-retry', 'qt-acct-new-delete-back', 'qt-acct-new-stalled', 'qt-acct-new-qr-img',
    'qt-acct-new-qr-expire', 'qt-acct-new-qr-refresh', 'qt-acct-new-qr-open-webui',
    'qt-acct-new-wx-module-status', 'qt-acct-new-wx-enable-module', 'qt-acct-new-wx-user-agent-hint',
    'qt-acct-new-wx-holder-hint', 'qt-acct-new-wx-switch-confirm', 'qt-acct-new-wx-match',
  ),
  wxInstallPick: (n: number | string) => `qt-acct-new-wx-install-pick-${n}`,
  wxReinstallEnter: 'qt-acct-new-wx-reinstall-enter',
  wxReinstallCk: (k: 'backup' | 'autoupdate' | 'confirm') => `qt-acct-new-wx-reinstall-ck-${k}`,
  ...fixedIds('qt-acct-new',
    'qt-acct-new-wx-reinstall-run', 'qt-acct-new-wx-narrator-open', 'qt-acct-new-wx-narrator-timer',
    'qt-acct-new-wx-narrator-redo', 'qt-acct-new-wx-relaunch', 'qt-acct-new-wx-cancel',
    'qt-acct-new-wx-session-hint', 'qt-acct-new-wx-key-progress', 'qt-acct-new-wx-key-result',
    'qt-acct-new-wx-key-img-timer', 'qt-acct-new-wx-key-relogin-timer', 'qt-acct-new-wx-key-fail-hint',
    'qt-acct-new-wx-key-retry', 'qt-acct-new-wx-key-reinstall', 'qt-acct-new-wx-mismatch-hint',
    'qt-acct-new-done-summary', 'qt-acct-new-done-gocmd', 'qt-acct-new-done-golist',
  ),
} as const
