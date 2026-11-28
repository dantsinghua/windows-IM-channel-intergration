/* ────────────────────────── 告警码登记(02 §3.7 机器码单一来源) ────────────────────────── */

export type Severity = 'info' | 'warn' | 'crit'
export type AlertEventKind = 'alert' | 'mail' | 'net' | 'resource'

export interface AlertCodeMeta {
  /** 默认级别(升级由 count/持续时间触发) */
  severity: Severity
  /** 承载它的事件类型 */
  event: AlertEventKind
  /**
   * 中文常驻文案。
   * 绝大多数告警码的 title/message 由 Agent 下发(01 §2.10),故此处为 undefined;
   * 只有「需要常驻/无活告警时也要显示」的码按 N-25 判据收录固定文案。
   */
  zh?: string
}

/**
 * 02 §3.7 全表。**每个码都必须在此登记**(coverage 测试按 02 §3.7 逐行校验),
 * 但只有常驻码带 `zh`。
 */
function alertMeta(severity: Severity, event: AlertEventKind, zh: string): AlertCodeMeta {
  return { severity, event, zh }
}

function codes(severity: Severity, event: AlertEventKind, ...names: string[]): Record<string, AlertCodeMeta> {
  return Object.fromEntries(names.map(name => [name, { severity, event }]))
}

export const ALERT_CODES: Record<string, AlertCodeMeta> = {
  H01_AGENT_API_DOWN: { severity: 'crit', event: 'alert' },
  // Agent 对 H02/H03 只发码不带 message(app.py 直接 alerts.firing),按 §2.9 约定 6 在此配中文,免得铃里甩出裸枚举。
  H02_WINAGENT_API_DOWN: alertMeta('crit', 'alert', 'WinAgent 服务不可达(连续 3 次 ping 失败):Windows 侧服务未运行或端口不通。微信模块、凭据保险库与整机内存读数在恢复前不可用。'),
  H03_DOCKERD_DOWN: alertMeta('crit', 'alert', 'WSL 内 dockerd 未运行:企点/QQ 容器无法启动或巡检,请到环境页检查发行版与 Docker 状态。'),
  ...codes('crit', 'alert', 'H04_CONTAINER_EXITED', 'H05_BOOT_INCOMPLETE'),
  ...codes('warn', 'alert',
    'H06_ADB_OFFLINE', 'H07_SCRCPY_STALLED', 'H08_NAPCAT_HEARTBEAT_LOST', 'ACCOUNT_OFFLINE',
  ),
  ...codes('crit', 'alert', 'H09_CHATLOG_DOWN', 'H10_WECHAT_PROCESS_MISSING'),
  ...codes('warn', 'alert', 'H11_SESSION_LOCKED', 'H12_DISK_LOW'),
  DB_WRITE_FAILED: { severity: 'crit', event: 'alert' },
  WECHAT_DISK_LOW: alertMeta('warn', 'alert', '微信数据盘 {partition} 剩余不足:这是你的微信数据盘,与本程序容量治理无关;满了只会影响微信收发,请自行清理。'),
  // R6-118:只进铃与角标,不常驻、不进 P-RES 水位;{free}/{threshold} 由 evidence 的 free_bytes/threshold_bytes 换算为 GB
  WINAGENT_TEMP_DISK_LOW: alertMeta('warn', 'alert', 'Windows 临时目录所在磁盘 {volume} 剩余空间不足(剩余 {free},低于 {threshold}):微信读取服务的临时副本可能正在占用空间,程序会在读取空闲时自动回收;若持续不恢复,请清理该磁盘。'),
  H13_CLOCK_DRIFT: { severity: 'warn', event: 'alert' },
  H14_REBOOT_PENDING: { severity: 'info', event: 'alert' },
  H15_LOCALHOST_FORWARD_LOST: { severity: 'warn', event: 'alert' },
  H16_WINAGENT_BIND_MISMATCH: { severity: 'crit', event: 'alert' },
  ...codes('warn', 'alert',
    'H17_KSM_DISABLED', 'H18_WSLCONFIG_NOT_EFFECTIVE', 'H19_CONTAINER_MEM_HIGH',
    'H20_WECHAT_AUTO_UPDATED',
  ),
  NET_OFFLINE: { severity: 'crit', event: 'alert' },
  ALERT_STORM: { severity: 'warn', event: 'alert' },
  ...codes('info', 'alert', 'WSLCONFIG_PENDING_RESTART', 'WSL_SUBNET_CHANGED'),
  POOL_CALIBRATION_DRIFT: alertMeta('info', 'resource', '资源配额与实际占用偏差较大,建议到资源页重新校准'),
  NET_STATE_CHANGED: { severity: 'info', event: 'net' },

  // ── MAIL_* 十四码(R6-33:一律用 02 §3.7 全集,小写 kind 名与 imap_fallback 作废)
  MAIL_INBOUND_STALLED: alertMeta('warn', 'mail', '收信停滞'),
  MAIL_AUTH_FAILED: alertMeta('crit', 'mail', '邮件账号认证失败,多半是密码/授权码过期'),
  MAIL_QUOTA_HIGH: alertMeta('warn', 'mail', '邮件服务器容量告急'),
  MAIL_SMTP_FAILING: alertMeta('warn', 'mail', '发信连续失败'),
  MAIL_OUTBOX_DEAD: alertMeta('warn', 'mail', '有邮件进死信'),
  MAIL_CLEANUP_FAILED: alertMeta('warn', 'mail', '清理连续失败'),
  MAIL_PARSE_FAILED: alertMeta('info', 'mail', '指令邮件解析失败'),
  MAIL_SENDER_DENIED: alertMeta('warn', 'mail', '非白名单发件人尝试指令'),
  MAIL_WATERMARK_STALLED: alertMeta('crit', 'mail', '水位停滞(落库反复失败)'),
  MAIL_PAUSED_DISK_FULL: alertMeta('crit', 'mail', '本地磁盘已满,收信入库已暂停(邮件留在服务器不删)'),
  MAIL_PROTOCOL_FALLBACK: alertMeta('warn', 'mail', 'IMAP 不可用,已回落 POP3(Junk 不可见、无推送)'),
  MAIL_ROUTE_UNRESOLVED: alertMeta('warn', 'mail', '找不到可用的邮件路由,出站邮件未发出'),
  MAIL_ENDPOINT_CHANGED: alertMeta('info', 'mail', '公网出口已变化'),
  MAIL_MSG_OVERSIZE: alertMeta('warn', 'mail', '单封邮件超限,只登记元数据未取正文'),

  NET_PUBLIC_ENDPOINT_CHANGED: { severity: 'info', event: 'net' },
  ...codes('warn', 'alert', 'WEBHOOK_DEAD', 'EVENTS_QUEUE_OVERFLOW'),
  ADB_SELFHEAL_EXHAUSTED: alertMeta('warn', 'alert', 'ADB共享恢复额度已耗尽或不可验证，已停止自动重启，请检查日志'),
  WECHAT_READ_RETRY_EXHAUSTED: alertMeta('warn', 'alert', '微信消息读取重试已停止，请检查原始原因并手动重新检查读取服务；无需重复取钥'),
  QQ_LOGIN_RECOVERY_EXHAUSTED: alertMeta('warn', 'alert', 'QQ二维码恢复次数已达上限，已停止自动重启容器，请检查日志'),
  AUTO_RESTART_EXHAUSTED: { severity: 'crit', event: 'alert' },
  CONTAINER_OOM_KILLED: { severity: 'warn', event: 'alert' },
  MEM_PRESSURE: { severity: 'warn', event: 'resource' },
  ...codes('warn', 'alert', 'EVENTLOOP_BLOCKED', 'WA_VERSION_MISMATCH', 'WA_USER_VERSION_MISMATCH'),
  WINAGENT_USER_OFFLINE: alertMeta('info', 'alert', '用户会话代理未运行，请登录 Windows 桌面并启动会话代理'),
  WINAGENT_AUTH_FAILED: alertMeta('warn', 'alert', 'WinAgent 服务可达，但健康接口认证失败；请核对凭据来源和角色，不要关闭鉴权'),
  WINAGENT_HEALTH_UNAVAILABLE: alertMeta('warn', 'alert', 'WinAgent 服务可达，但健康详情不可读；会话代理状态未知，请检查服务日志'),
  ...codes('crit', 'alert', 'VAULT_ENTROPY_MISSING', 'DB_INTEGRITY'),
  QIDIAN_NOT_ROOT: alertMeta('warn', 'alert', '企点账号未取得 root,消息读取不可用(不提供控件树降级;请检查root前置条件)'),
  // R6-50:只进铃与角标,codes.ts 不配文案、不上横幅
  ...codes('warn', 'alert', 'QIDIAN_TABLE_DECODE_STUCK', 'QIDIAN_MSG_GAP'),
  QIDIAN_DB_UNAVAILABLE: alertMeta('warn', 'alert', '企点消息库暂不可读(路径或结构变化),消息读取不可用(不提供控件树降级;请检查root前置条件)'),
  QIDIAN_PROFILE_FALLBACK: { severity: 'info', event: 'alert' },
  ...codes('warn', 'alert', 'WECHAT_SWITCH_FAILED', 'H21_WECHAT_HOSTS_BLOCK_FAILED'),
  H22_PUBLIC_ENDPOINT_CHANGED: { severity: 'info', event: 'net' },
  ...codes('warn', 'alert', 'H23_VHDX_GROWTH', 'H26_GUEST_PROC_CRASH'),
  DOCKER_POOL_ALL_CONFLICT: alertMeta('warn', 'alert', 'docker 网段 {docker_cidr} 与本机/VPN 路由冲突:若某内网地址访问不通,可能与此网段冲突,可用安装参数 /QT_DOCKER_CIDR=<段> 重装指定,或换候选段重建 docker 网络(需确认)。'),
}
