/**
 * 🔴 `GET/PUT /settings/mail` 的**线上形状**,R6-58 (ac) 逐字定死:
 * `{enabled, require_signature, template_version, scopes:{default|qidian|qq|wechat:
 *   {override, route_id, enabled, inbound, outbound}}}`
 * 一块卡片 = 一条 `mail_routes` 行;`inbound`/`outbound` 的键名 = 02 §7.1
 * `[mail.inbound]` / `[mail.outbound]`(见 02 §3.1 `mail_routes.inbound_json/outbound_json` 注释)。
 * `secret`/`password` 类**只写不读**(读回来只有 `*_ref`)。
 */
interface MailServerWire {
  host?: string
  port?: number | null
  ssl?: boolean
  user?: string
  /** 只读引用;写入用 `secret` */
  secret_ref?: string | null
  secret?: string
}

export interface MailInboundWire extends MailServerWire {
  protocol?: 'imap' | 'pop3'
  folders?: string[]
  processed_folder?: string
  poll_interval_s?: number | null
  idle?: boolean
  keep_raw?: boolean
  allowed_senders?: string[]
  require_signature?: boolean
  allow_ops?: string[]
  scope_subject_prefix?: string[]
  [k: string]: unknown
}

export interface MailOutboundWire extends MailServerWire {
  enabled?: boolean
  from?: string
  recipients?: string[]
  cc?: string[]
  send_rate_per_min?: number | null
  compat_title?: string
  receipt_to_sender?: boolean
  /** 出站模板(#105 `outbound_template_id`) */
  template_id?: string | null
  [k: string]: unknown
}

export interface MailScopeWire {
  override: boolean
  route_id: string | null
  enabled: boolean
  inbound: MailInboundWire
  outbound: MailOutboundWire
}

const mailScopeDefaults = {
  override: false,
  route_id: null as string | null,
  enabled: true,
  // E-1:默认 imap
  proto: 'imap' as 'imap' | 'pop3',
  host: '',
  port: null as number | null,
  ssl: true,
  user: '',
  /** 只写:留空即不改(读回来永远是空串) */
  pass: '',
  /** 已配置的凭据引用(只读,用来显示「已配置 / 未配置」) */
  passRef: null as string | null,
  poll: 60 as number | null,
  'smtp-host': '',
  'smtp-port': null as number | null,
  'smtp-from': '',
  'smtp-pass': '',
  smtpPassRef: null as string | null,
  recipients: '',
  'template-id': 'ibquote-163-v1',
}

type MailScopeDefaults = typeof mailScopeDefaults
/**
 * P-SET 邮件卡片的**表单视图**(01 §4 的 `qt-set-mail-{scope}-{field}` 就是这些键)。
 * 它**不是**线上形状 —— 与 `MailScopeWire` 的互转在 `scopeFromWire` / `scopeToWire`,
 * 线上一律按 #88 的 `{override, route_id, enabled, inbound, outbound}` 走。
 */
export interface MailScopeConfig extends MailScopeDefaults {
  allow_ops: string[]
  /**
   * 发件人白名单。地址来自 `inbound.allowed_senders`;
   * 🔴 **短名不随本组下发**(R6-58 (ac)) —— `shortname`/`keyed` 连同 `route_id`/`secret_ref`
   * 一律由 `GET /mail/hmac-keys`(暂记 #67b)侧补齐,那里**不回密钥值**。
   */
  senders: {
    addr: string
    shortname: string
    keyed: boolean
    /** 保险库引用(证明「有密钥」,不是密钥);未建密钥时 null */
    secret_ref?: string | null
    /** 短名所属路由;全局短名为 null */
    route_id?: string | null
  }[]
}

export function emptyMailScope(): MailScopeConfig {
  return { ...mailScopeDefaults, allow_ops: [], senders: [] }
}

/** 线上形状 → 表单视图 */
export function scopeFromWire(w: Partial<MailScopeWire> | undefined): MailScopeConfig {
  const base = emptyMailScope()
  if (!w) return base
  const i = w.inbound ?? {}
  const o = w.outbound ?? {}
  return {
    ...base,
    override: w.override === true,
    route_id: w.route_id ?? null,
    enabled: w.enabled !== false,
    proto: i.protocol ?? base.proto,
    host: i.host ?? '',
    port: i.port ?? null,
    ssl: i.ssl !== false,
    user: i.user ?? '',
    passRef: i.secret_ref ?? null,
    poll: i.poll_interval_s ?? base.poll,
    'smtp-host': o.host ?? '',
    'smtp-port': o.port ?? null,
    'smtp-from': o.from ?? '',
    smtpPassRef: o.secret_ref ?? null,
    recipients: (o.recipients ?? []).join(', '),
    'template-id': o.template_id ?? base['template-id'],
    allow_ops: i.allow_ops ?? [],
    senders: (i.allowed_senders ?? []).map((addr) => ({
      addr, shortname: '', keyed: false, secret_ref: null, route_id: null,
    })),
  }
}

function splitList(v: string): string[] {
  return v.split(/[,;\s]+/).map((x) => x.trim()).filter(Boolean)
}

/** 表单视图 → 线上形状(密码为空即不下发那个键,保住「只写不读、留空不改」) */
export function scopeToWire(f: MailScopeConfig): MailScopeWire {
  const inbound: MailInboundWire = {
    protocol: f.proto,
    host: f.host,
    port: f.port,
    ssl: f.ssl,
    user: f.user,
    poll_interval_s: f.poll,
    allowed_senders: f.senders.map((s) => s.addr).filter(Boolean),
    allow_ops: f.allow_ops,
  }
  if (f.pass) inbound.secret = f.pass
  const outbound: MailOutboundWire = {
    host: f['smtp-host'],
    port: f['smtp-port'],
    from: f['smtp-from'],
    recipients: splitList(f.recipients),
    template_id: f['template-id'] || null,
  }
  if (f['smtp-pass']) outbound.secret = f['smtp-pass']
  return { override: f.override, route_id: f.route_id, enabled: f.enabled, inbound, outbound }
}
