/* ────────────────────────── 探测结论(00 §8.5) ────────────────────────── */
export interface ProbeResultMeta {
  tone: 'ok' | 'warn' | 'fail' | 'na'
  zh: string
  /** 默认建议文案(可被 04 返回的 hint 覆盖) */
  hint: string
}

export const PROBE_RESULTS: Record<string, ProbeResultMeta> = {
  OK: { tone: 'ok', zh: '正常', hint: '' },
  DNS_FAIL: { tone: 'fail', zh: '域名解析失败', hint: '域名无法解析:检查 DNS 或公司 VPN 是否改写了解析' },
  TCP_TIMEOUT: { tone: 'fail', zh: '连接超时', hint: '目标不可达:确认公司 VPN 是否需要开启/关闭;不猜原因、不改用户网络' },
  TCP_REFUSED: { tone: 'fail', zh: '连接被拒', hint: '目标拒绝连接:端口或服务未开' },
  TLS_FAIL: { tone: 'fail', zh: 'TLS 失败', hint: 'TLS 握手失败:证书或中间设备拦截' },
  HTTP_4XX: { tone: 'warn', zh: 'HTTP 4xx', hint: '目标可达但拒绝(鉴权/路径)' },
  HTTP_5XX: { tone: 'warn', zh: 'HTTP 5xx', hint: '目标服务端错误,稍后重试' },
  PROXY_REQUIRED: { tone: 'fail', zh: '仅可经代理', hint: '当前网络无直连、只能经 HTTP 代理;企点/QQ 私有协议不走代理,无法登录(硬边界)' },
  BLOCKED_BY_POLICY: { tone: 'fail', zh: '被策略拦截', hint: '被本机/域策略拦截:联系 IT' },
  SKIPPED: { tone: 'na', zh: '未探测', hint: '未探测(目标未配置或 Agent 不可达)' },
}

export const PROBE_TARGETS: Record<string, string> = {
  apk_url: '企点安装包地址',
  mail_pop3: '邮件账号 POP3',
  mail_imap: '邮件账号 IMAP',
  mail_smtp: '邮件账号 SMTP',
  qidian_msf: '企点私有协议',
  qq_servers: 'QQ 服务器',
  wechat_servers: '微信服务器',
  docker_registry: 'docker 镜像仓库',
  winagent_from_wsl: '从 WSL 连 WinAgent',
  agent_from_windows: '从 Windows 连 Agent',
}

/* ────────────────────────── 微信版本匹配(00 §8.6) ────────────────────────── */
export const WECHAT_MATCH: Record<string, string> = {
  NOT_INSTALLED: '未检测到微信',
  SUPPORTED: '版本受支持',
  UNSUPPORTED_NEWER: '微信版本过新,当前取钥组件不支持',
  UNSUPPORTED_OLDER: '微信版本过旧',
  MULTIPLE_INSTALLS: '检测到多个微信安装,请选择',
}

export const WECHAT_ACTION: Record<string, string> = {
  KEEP: '保持',
  REINSTALL_BUNDLED: '用随包版本重装',
  BLOCK: '无法继续',
}

/* ────────────────────────── 消息/结果来源(00 §7.3/§7.4,A-1) ────────────────────────── */
export const SOURCE_TEXT: Record<string, string> = {
  history: '聊天记录',
  get_msg: '单条读取',
  chatlog: 'chatlog',
  qidian_db: '企点读库',
  frida: 'frida 钩子',
  uiautomator: '控件树',
  // A-1:恒显示「截图+OCR」,界面不出现「识别模型/转录」字样
  screenshot: '截图+OCR',
  onebot: 'OneBot',
  ui: '界面操作',
  winagent: 'WinAgent',
}

export const OCR_REVIEW_TEXT = 'OCR 低置信,需复核'

export const JOB_STATE_TEXT: Record<string, string> = {
  queued: '排队中',
  running: '执行中',
  succeeded: '已完成',
  failed: '失败',
  cancelled: '已取消',
  expired: '已过期',
}

export const WORKFLOW_STATUS_TEXT: Record<string, string> = {
  started: '进行中',
  running: '进行中',
  finished: '已完成',
  needs_human: '需人工',
  failed: '失败',
  paused: '已挂起',
  cancelled: '已取消',
}

export const CAPABILITY_KIND_TEXT: Record<string, string> = {
  read: '只读',
  write: '写',
  admin: '管理',
}

/** danger=true 的十项(02 §3.10 权威集合;本册只引用) */
export const DANGER_OPS = [
  'account_switch',
  'account_stop',
  'messages_purge',
  'account_purge',
  'account_delete',
  'settings_write',
  'vault_write',
  'workflow_run',
  'mail_cleanup_run',
  'system_wsl_restart',
] as const

/** 能力中文名(与 GET /capabilities 同一份 op;目录未给中文时回落 op 原文) */
export const CAPABILITY_TEXT: Record<string, string> = {
  read_messages: '读消息',
  list_sessions: '列会话',
  get_state: '取状态',
  screenshot: '截图',
  stream_touch: '画面点击',
  stream_key: '画面按键',
  stream_text: '画面输入文字',
  stream_scroll: '画面滚动',
  send_text: '发文本',
  send_file: '发文件',
  send_image: '发图片',
  voice_to_text: '语音转文字',
  account_switch: '切换微信账号',
  account_stop: '停止账号',
  messages_purge: '清空消息库',
  account_purge: '彻底删除账号数据',
  account_delete: '删除账号',
  settings_write: '修改配置',
  vault_write: '写保险库',
  workflow_run: '运行工作流',
  system_cleanup_run: '本地全量清理',
  mail_cleanup_run: '邮件清理(会删服务器邮件)',
  system_wsl_restart: '重启 WSL',
}

export function capabilityText(op: string): string {
  return CAPABILITY_TEXT[op] ?? op
}

/** 审计种类(02 §3.9 audit_log.kind) */
export const AUDIT_KIND_TEXT: Record<string, string> = {
  command: '指令审计',
  api: 'API 审计',
  system: '系统事件',
  stream_input: '画面注入',
}
