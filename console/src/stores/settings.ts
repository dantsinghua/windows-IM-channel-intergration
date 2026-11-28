/**
 * `settings` store:Agent 各组设置、API 客户端、邮件 routes/模板、公网端点、
 * WinAgent 侧(微信模块 / .wslconfig / 保险库,经主进程 IPC 代调,§2.5 白名单)。
 */
import { errorMessage } from './load-state'
import { emptyMailScope, scopeFromWire, type MailScopeConfig, type MailScopeWire } from './mail-scope'
export * from './mail-scope'
import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { mailApi, settingsApi, systemApi, type HmacKeyRow } from '@/api/client'
import type { ApiClientRow, MailRouteOverride, MailTemplate, PublicEndpoint, VaultEntry } from '@/api/types'

/** 短名格式(唯一出处 = 02 #67):`^[A-Za-z0-9._-]{1,32}$`,不含冒号 */
export const SHORT_NAME_RE = /^[A-Za-z0-9._-]{1,32}$/

export const useSettingsStore = defineStore('settings', () => {
  const groups = ref<Record<string, Record<string, unknown>>>({})
  const apiClients = ref<ApiClientRow[]>([])
  const mailScopes = ref<Record<string, MailScopeConfig>>({
    default: emptyMailScope(), qidian: emptyMailScope(), qq: emptyMailScope(), wechat: emptyMailScope(),
  })
  const mailEnabled = ref(false)
  const requireSignature = ref(true)
  /**
   * 归档开关。⚠️ #88 的 `mail` 组形状里**没有** `archive` 这一键(R6-58 (ac) 逐字四键),
   * 归档保留期在 `retention` 组的 `mail_archive_days`;这里只做界面状态,不往 `mail` 组里塞。
   */
  const mailArchive = ref(true)
  const mailTemplateVersion = ref('')
  const mailRoutes = ref<MailRouteOverride[]>([])
  const mailTemplates = ref<MailTemplate[]>([])
  const publicEndpoint = ref<PublicEndpoint | null>(null)
  const webhooks = ref<{ id: string; url: string; enabled: boolean }[]>([])
  const vault = ref<VaultEntry[]>([])
  /**
   * #67/#68/#67b 的短名表(`GET /mail/hmac-keys`) —— R6-58 (ac) 指名的**唯一来源**。
   * 六键出参见 `client.ts` 的 `HmacKeyRow`;🔴 里面**没有密钥值**,只有 `secret_ref`。
   */
  const hmacKeys = ref<HmacKeyRow[]>([])
  /** #90~#93 后端未就绪时的一句话原因(P-SET 令牌页据此显示「不可用 + 重试」而不是空表) */
  const apiClientsUnavailable = ref<string | null>(null)
  /** 已保存但要重启 Agent 才生效的组(见 `applySaved` 的说明) */
  const pendingRestart = ref<Record<string, boolean>>({})
  const wechatModule = ref<Record<string, unknown>>({})
  const wslConfig = ref<Record<string, unknown>>({})
  const wslPendingRestart = ref(false)
  const loading = ref(false)
  const error = ref<string | null>(null)

  /** 短名**全局唯一**(跨四块与按账号覆盖面板,06 §6) */
  const allShortNames = computed(() => {
    const out: { scope: string; addr: string; shortname: string }[] = []
    for (const [scope, cfg] of Object.entries(mailScopes.value)) {
      for (const s of cfg.senders) if (s.shortname) out.push({ scope, addr: s.addr, shortname: s.shortname })
    }
    return out
  })

  /** 返回校验错误文案;通过则 null */
  function validateShortName(scope: string, index: number, value: string): string | null {
    if (!value) return '请填写短名'
    if (!SHORT_NAME_RE.test(value)) return '短名只能是字母/数字/点/下划线/连字符,长度 1~32,且不含冒号'
    const clash = allShortNames.value.find(
      (s, i) => s.shortname === value && !(s.scope === scope && indexInScope(scope, i) === index),
    )
    if (clash) return `短名已被 ${clash.scope} 的 ${clash.addr} 占用`
    return null
  }

  function indexInScope(scope: string, flatIndex: number): number {
    let n = 0
    for (const [sc, cfg] of Object.entries(mailScopes.value)) {
      for (let i = 0; i < cfg.senders.length; i++) {
        if (cfg.senders[i].shortname) {
          if (n === flatIndex) return sc === scope ? i : -1
          n++
        }
      }
    }
    return -1
  }

  async function loadGroup(name: string): Promise<Record<string, unknown>> {
    const g = await settingsApi.get(name)
    groups.value[name] = g
    return g
  }

  /**
   * 保存成功后的回填(#88/#89;backend-api-3 §3 实测)。
   *
   * 🔴 现状:除 `public_domain` 与 `resources` 外,`GET /settings/{group}` 读的是**当前生效值**,
   * 而 #89 按 R6-58 (ad)「v1 可热加载键清单 = 空集」一律要重启才生效 ⇒ **保存后再 GET 读回的还是旧值**,
   * 用户会以为没保存成功。后端说「要不要回待生效值是新设计」,已转文档方裁决。
   *
   * 在裁决之前按总控口径处置:**用本次提交的值回填表单,并记下这一组「重启后生效」**;
   * 🔴 **不自创接口**(不去猜一个 `?pending=1` 之类的参数)。
   * `restart_required:false`(如 `resources`)才回头 GET 一次读真值。
   */
  function applySaved(name: string, body: Record<string, unknown>, restartRequired: boolean): void {
    groups.value[name] = { ...(groups.value[name] ?? {}), ...body }
    if (restartRequired) pendingRestart.value[name] = true
  }

  /** 该组有「已保存、待重启生效」的改动(界面据此在卡片上挂标记) */
  function isPendingRestart(name: string): boolean {
    return pendingRestart.value[name] === true
  }

  async function loadAll(): Promise<void> {
    loading.value = true
    error.value = null
    try {
      const [, , , , , mail] = await Promise.all([
        loadGroup('api'), loadGroup('retention'), loadGroup('resources'),
        loadGroup('asr'), loadGroup('ocr'), loadGroup('mail'),
      ])
      mailEnabled.value = mail.enabled === true
      requireSignature.value = mail.require_signature !== false
      mailTemplateVersion.value = String(mail.template_version ?? '')
      const scopes = (mail.scopes ?? {}) as Record<string, Partial<MailScopeWire>>
      for (const k of Object.keys(mailScopes.value)) {
        mailScopes.value[k] = scopeFromWire(scopes[k])
      }
      // 🔴 短名表只有这一处来源(R6-58 (ac):`senders[].shortname` 不随 mail 组下发)
      await loadHmacKeys()
    } catch (e) {
      error.value = errorMessage(e)
    }
    // 下面这些端点后端可能还没实现(#90~#93 等):各自兜底,一个 404 不该让整页空白
    const [clients, routes, templates, hooks, pubep] = await Promise.allSettled([
      settingsApi.apiClients(), settingsApi.mailRoutes(), settingsApi.mailTemplates(),
      settingsApi.webhooks(), systemApi.publicEndpoint(),
    ])
    apiClients.value = clients.status === 'fulfilled' ? clients.value.items : []
    apiClientsUnavailable.value = clients.status === 'rejected'
      ? (errorMessage(clients.reason))
      : null
    mailRoutes.value = routes.status === 'fulfilled' ? routes.value.items : []
    mailTemplates.value = templates.status === 'fulfilled' ? templates.value.items : []
    webhooks.value = hooks.status === 'fulfilled' ? hooks.value.items : []
    publicEndpoint.value = pubep.status === 'fulfilled' ? pubep.value : null
    loading.value = false
  }

  /** `GET /mail/hmac-keys`:短名表的唯一来源;端点未就绪时留空表(界面照常能填地址) */
  async function loadHmacKeys(): Promise<void> {
    try {
      const rows = (await mailApi.hmacKeys()).items
      hmacKeys.value = rows
      const byAddr = new Map(rows.map((r) => [r.sender, r]))
      for (const cfg of Object.values(mailScopes.value)) {
        for (const s of cfg.senders) {
          const hit = byAddr.get(s.addr)
          if (hit) s.shortname = hit.short_name
          // `enabled` 恒 true(吊销 = 删条目),所以「列出来了」本身就等于「已建密钥」
          s.keyed = !!hit && hit.enabled !== false
          s.secret_ref = hit?.secret_ref ?? null
          s.route_id = hit?.route_id ?? null
        }
      }
    } catch {
      hmacKeys.value = []
    }
  }

  /* ── WinAgent 侧:一律经主进程 IPC(§2.5 白名单),渲染进程不直连 17610 ── */

  async function loadVault(): Promise<void> {
    const r = (await window.qt?.wa.invoke('vault.list', {})) as { items?: VaultEntry[] } | undefined
    vault.value = r?.items ?? []
  }

  async function updateVault(id: string, secret: string): Promise<void> {
    // 写/删 Vault 由主进程先弹原生模态确认(R-07/§11.19)
    await window.qt?.wa.invoke('vault.put', { id, secret })
    await loadVault()
  }

  async function deleteVault(id: string): Promise<void> {
    await window.qt?.wa.invoke('vault.delete', { id })
    await loadVault()
  }

  async function loadWechatModule(): Promise<void> {
    wechatModule.value = ((await window.qt?.wa.invoke('wechat.settings.get', {})) ?? {}) as Record<string, unknown>
  }

  async function saveWechatModule(patch: Record<string, unknown>): Promise<void> {
    await window.qt?.wa.invoke('wechat.settings.put', patch)
    await loadWechatModule()
  }

  async function loadWslConfig(): Promise<void> {
    wslConfig.value = ((await window.qt?.wa.invoke('wsl.config.get', {})) ?? {}) as Record<string, unknown>
  }

  async function saveWslConfig(patch: Record<string, unknown>): Promise<void> {
    const r = (await window.qt?.wa.invoke('wsl.config.put', patch)) as { pending_restart?: boolean } | undefined
    wslPendingRestart.value = !!r?.pending_restart
    await loadWslConfig()
  }

  return {
    groups, apiClients, apiClientsUnavailable, mailScopes, mailEnabled, requireSignature, mailArchive,
    mailTemplateVersion, hmacKeys, mailRoutes, mailTemplates,
    publicEndpoint, webhooks, vault, pendingRestart, wechatModule, wslConfig, wslPendingRestart, loading, error,
    allShortNames, validateShortName, loadGroup, applySaved, isPendingRestart, loadAll, loadHmacKeys,
    loadVault, updateVault, deleteVault, loadWechatModule, saveWechatModule, loadWslConfig, saveWslConfig,
  }
})
