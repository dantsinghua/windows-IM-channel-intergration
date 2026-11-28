/* ────────────────────────── 账号状态(00 §8.1 / 01 §2.6.1) ────────────────────────── */
export type AccountState = keyof typeof accountDefinitions

/** 灯形:空心 / 旋转 / 实心 / 实心+感叹 / 实心+半环 / 实心+叉 / 虚线圈 */
export type DotShape = 'hollow' | 'spin' | 'solid' | 'bang' | 'halfring' | 'cross' | 'dashed'

export interface AccountStateMeta {
  zh: string
  /** CSS 变量名(不新增色值,处理中态借 starting,静止态借 stopped) */
  token: string
  shape: DotShape
}

const accountDefinitions = {
  created: { zh: '已创建,未启动', token: '--qt-state-stopped', shape: 'hollow' },
  provisioning: { zh: '正在准备运行时(容器/APK/档案)', token: '--qt-state-starting', shape: 'spin' },
  starting: { zh: '启动中', token: '--qt-state-starting', shape: 'spin' },
  login_required: { zh: '登录中·等待你操作', token: '--qt-state-login_required', shape: 'bang' },
  logging_in: { zh: '登录中', token: '--qt-state-starting', shape: 'spin' },
  running: { zh: '在线', token: '--qt-state-running', shape: 'solid' },
  degraded: { zh: '部分能力不可用', token: '--qt-state-degraded', shape: 'halfring' },
  stopping: { zh: '停止中', token: '--qt-state-starting', shape: 'spin' },
  stopped: { zh: '已停止', token: '--qt-state-stopped', shape: 'solid' },
  error: { zh: '故障', token: '--qt-state-error', shape: 'cross' },
  disabled: { zh: '已停用,不占资源、不自动恢复', token: '--qt-state-stopped', shape: 'dashed' },
} satisfies Record<string, AccountStateMeta>
export const ACCOUNT_STATES: Record<AccountState, AccountStateMeta> = accountDefinitions

/** 01 §2.6.1 各状态的可用操作(界面按此禁用而不是隐藏) */
export interface StateOps {
  start: boolean
  stop: boolean
  restart: boolean
  screen: boolean
  /** IM 语义写类指令 */
  write: boolean
  /** 只读指令 get_state / screenshot */
  read: boolean
  /** 画面注入类 stream_touch|key|text|scroll(R-06) */
  inject: boolean
  del: boolean
}

function availableOps(...enabled: (keyof StateOps)[]): StateOps {
  const allowed = { start: false, stop: false, restart: false, screen: false, write: false, read: false, inject: false, del: false }
  for (const op of enabled) allowed[op] = true
  return allowed
}

export const STATE_OPS: Record<AccountState, StateOps> = {
  created: availableOps('start', 'del'),
  provisioning: availableOps('stop'),
  starting: availableOps('stop', 'screen'),
  // R-06:login_required 下画面可注入、只读可用,IM 写类一律禁
  login_required: availableOps('stop', 'restart', 'screen', 'read', 'inject'),
  logging_in: availableOps('stop', 'screen'),
  running: availableOps('stop', 'restart', 'screen', 'write', 'read', 'inject'),
  degraded: availableOps('stop', 'restart', 'screen', 'write', 'read', 'inject'),
  stopping: availableOps(),
  stopped: availableOps('start', 'del'),
  error: availableOps('start', 'stop', 'restart', 'screen', 'read', 'del'),
  disabled: availableOps('start', 'del'),
}

/* ────────────────────────── state_code(01 §2.10;枚举归 05) ────────────────────────── */
/** 等人 / 掉线 / 失败异常 —— D-2 三组语义不同 */
export type StateCodeGroup = 'wait' | 'offline' | 'fail'

export interface StateCodeMeta {
  group: StateCodeGroup
  /** 等人组 = 副标题;掉线组/失败组 = 卡片标题 */
  zh: string
  /** 默认引导动作的 act 名,落 qt-acct-detail-state-card-action-{act} */
  actions: string[]
}

/** 等人组下卡片标题恒定(D-2,基线 §11.15 [LOGINPHASE]) */
export const LOGIN_PHASE_TITLE = '登录中·等待你操作'

export const STATE_CODES: Record<string, StateCodeMeta> = {
  WAIT_PASSWORD: { group: 'wait', zh: '请输入密码(未保存密码)', actions: ['password'] },
  WAIT_SMS: { group: 'wait', zh: '请在画面里输入短信验证码', actions: ['goto-screen'] },
  WAIT_CAPTCHA: { group: 'wait', zh: '请在画面里完成滑块/图形验证', actions: ['goto-screen'] },
  WAIT_DEVICE_CONFIRM: { group: 'wait', zh: '请在原设备上确认新设备登录', actions: ['goto-screen'] },
  WAIT_QRCODE: { group: 'wait', zh: '请扫码', actions: ['goto-screen'] },
  WAIT_NARRATOR: { group: 'wait', zh: '讲述人仪式进行中', actions: [] },
  WAIT_UI_TREE: { group: 'wait', zh: '微信界面仍不可见,需再做一次仪式', actions: ['narrator-redo'] },
  WAIT_KEY_IMG: { group: 'wait', zh: '请在微信里随便打开一张图片(取 img_key,≈60s 窗口)', actions: [] },
  WAIT_KEY_RELOGIN: { group: 'wait', zh: '请退出微信后重新登录(取 data_key,≈30s 窗口;不重登必失败)', actions: [] },

  KICKED: { group: 'offline', zh: '账号在其它设备登录被顶下线(不自动重登)', actions: ['login'] },
  LOGGED_OUT: { group: 'offline', zh: '微信/账号已登出,需重新登录(不自动重登)', actions: ['login'] },
  TOKEN_EXPIRED: { group: 'offline', zh: '登录态已过期(QQ),请重新登录(不自动重登)', actions: ['login'] },
  LOGIN_TIMEOUT: { group: 'offline', zh: '登录超时,已回到登录阶段,请重新发起登录', actions: ['login'] },

  BOOT_TIMEOUT: { group: 'fail', zh: '容器启动超时', actions: ['restart', 'open-env'] },
  NETWORK_UNAVAILABLE: { group: 'fail', zh: 'Android 网络检查未通过，请检查后重试启动', actions: ['open-env'] },
  APK_UNAVAILABLE: { group: 'fail', zh: '企点安装包不可用', actions: ['open-env'] },
  INSTALL_FAILED: { group: 'fail', zh: '企点安装失败', actions: ['restart', 'open-env'] },
  BAD_CREDENTIAL: { group: 'fail', zh: '账号或密码错误', actions: ['cred-update'] },
  VAULT_UNAVAILABLE: { group: 'fail', zh: '保险库不可用(WinAgent 离线)', actions: ['restart'] },
  UI_UNEXPECTED: { group: 'fail', zh: '界面出现未知页面', actions: ['goto-screen', 'open-env'] },
  ONEBOT_UNREACHABLE: { group: 'fail', zh: 'QQ 网关不可达', actions: ['restart'] },
  CONTAINER_EXIT: { group: 'fail', zh: '容器意外退出', actions: ['restart', 'open-env'] },
  NARRATOR_UNAVAILABLE: { group: 'fail', zh: '讲述人无法启动', actions: ['open-logs'] },
  KEY_FAIL: { group: 'fail', zh: '微信取钥失败:消息读取与发送均不可用', actions: ['key-retry', 'reinstall'] },
  WECHAT_READ_FAILED: { group: 'fail', zh: '微信消息读取异常,暂停发送,自动重试中/需人工重启', actions: ['open-logs'] },
  SCREEN_LOCKED: { group: 'fail', zh: 'Windows 已锁屏,微信发送不可用', actions: ['unlock'] },
  WINAGENT_OFFLINE: { group: 'fail', zh: 'WinAgent 服务离线,微信与本机操作暂不可用(其它通道照常)', actions: ['open-env'] },
  WINAGENT_USER_OFFLINE: { group: 'fail', zh: '用户会话代理离线(未登录 Windows 桌面),微信与 wslctl 类操作暂不可用', actions: [] },
}

/** 等人组码集合 —— 决定 qt-acct-detail-state-card-login-phase 是否出现 */
export const WAIT_STATE_CODES = Object.keys(STATE_CODES).filter((c) => STATE_CODES[c].group === 'wait')
export const OFFLINE_STATE_CODES = Object.keys(STATE_CODES).filter((c) => STATE_CODES[c].group === 'offline')

export function stateCardTitle(stateCode: string | null | undefined): string {
  if (!stateCode) return ''
  const meta = STATE_CODES[stateCode]
  if (!meta) return stateCode
  return meta.group === 'wait' ? LOGIN_PHASE_TITLE : meta.zh
}

export function stateCardSubtitle(stateCode: string | null | undefined): string {
  if (!stateCode) return ''
  const meta = STATE_CODES[stateCode]
  if (!meta) return ''
  return meta.group === 'wait' ? meta.zh : ''
}
