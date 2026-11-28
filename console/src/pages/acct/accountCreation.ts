import { accountsApi } from '@/api/client'
import { ApiFailure } from '@/api/http'
import type { WizardState } from './wizardState'

interface CreationFlow {
  active(): boolean
  mounted(): boolean
  cancelling(): boolean
  creating(pending: boolean): void
  requestCancellation(): void
  pendingCancellation(): boolean
  resetStart(): void
  starting(): void
  started(): void
  firstLoginReady(): boolean
  passwordExpired(): boolean
  passwordVersion(): number
  loginWithFirstPassword(id: string): ReturnType<typeof accountsApi.login>
  retryFirstPassword(): boolean
  preparePassword(password: string, expired: () => void): void
  clearFirstSecret(): void
  go(path: string): void
  armStallTimer(): void
}

export function useAccountCreation(state: WizardState, flow: CreationFlow) {
  const {
    accounts, toastError, channel, step, busy, createdId, rejectInfo, startError, passwordError,
    passwordBusy, stateCode, restoreError, cancelError, cancelling, FLOW_STORAGE_KEY, label,
    profileMode, profileKey, acctName, secret, remember, passwordModal, modalSecret, account,
    labelInvalid, clearPendingFlow, savePendingFlow,
  } = state

  async function restorePendingFlow(): Promise<void> {
    let saved: { createdId: string; channel: 'qidian' | 'qq' }
    try {
      const raw = window.sessionStorage.getItem(FLOW_STORAGE_KEY)
      if (!raw) return
      const value = JSON.parse(raw)
      if (!value || Object.keys(value).length !== 2 || typeof value.createdId !== 'string' || !/^[a-zA-Z0-9_-]+$/.test(value.createdId)
        || !['qidian', 'qq'].includes(value.channel)) {
        clearPendingFlow()
        return
      }
      saved = { createdId: value.createdId, channel: value.channel }
    } catch {
      clearPendingFlow()
      return
    }
    if (!flow.active() || (channel.value && channel.value !== saved.channel)) return
    busy.value = true
    restoreError.value = null
    channel.value = saved.channel
    flow.clearFirstSecret()
    flow.starting()
    const before = accounts.byId[saved.createdId]
    try {
      const a = await accountsApi.get(saved.createdId)
      if (!flow.active()) return
      if (a.id !== saved.createdId || a.channel !== saved.channel || a.deleted_ms != null) {
        clearPendingFlow()
        return
      }
      const latest = accounts.byId[a.id]
      accounts.upsert(latest && latest !== before ? { ...a, ...latest, label: a.label } : a)
      createdId.value = a.id
      label.value = a.label
      step.value = saved.channel === 'qq' ? 2 : 4
      flow.armStallTimer()
      // 恢复只读账号与提示;不得自动调用 #9 或 #12。
      const previousPrompt = accounts.prompts[a.id]
      try {
        const p = await accountsApi.prompt(a.id, accounts.loginSessions[a.id] ?? undefined)
        if (!flow.active() || accounts.prompts[a.id] !== previousPrompt) return
        if (p.kind) accounts.prompts[a.id] = p
        else delete accounts.prompts[a.id]
      } catch (e) {
        if (flow.active()) toastError(e)
      }
    } catch (e) {
      if (!flow.active()) return
      if (e instanceof ApiFailure && e.status === 404) clearPendingFlow()
      else {
        restoreError.value = e instanceof Error ? e.message : String(e)
        toastError(`无法恢复创建进度:${restoreError.value}`)
      }
    } finally {
      if (flow.active()) busy.value = false
    }
  }
  async function finishCancellation(): Promise<void> {
    const a = account.value
    try {
      if (createdId.value) {
        if (!a || a.id !== createdId.value || a.channel !== channel.value || a.channel === 'wechat') {
          throw new Error('无法确认本次创建的账号,已保留进度,请刷新后重试取消。')
        }
        // 已完成的在线账号不属于本次取消清理范围。
        if (a.state !== 'running' && a.deleted_ms == null) await accountsApi.softDelete(a.id, a.label)
      }
      clearPendingFlow()
      if (flow.mounted()) flow.go('/acct')
    } catch (e) {
      cancelError.value = e instanceof Error ? e.message : String(e)
      toastError(`取消失败:${cancelError.value}`)
    } finally {
      cancelling.value = false
      busy.value = false
    }
  }

  async function cancelWizard(): Promise<void> {
    if (cancelling.value || (!flow.active() && !cancelError.value)) return
    if (channel.value === 'wechat') { flow.go('/acct'); return }
    flow.requestCancellation()
    cancelling.value = true
    cancelError.value = null
    // 先阻断迟到响应的启动/密码续跑;软删失败时保留身份供重试或刷新恢复。
    if (flow.pendingCancellation()) return
    await finishCancellation()
  }

  /* ── 企点 / QQ 创建 ── */

  async function create(): Promise<void> {
    if (!flow.active() || busy.value || restoreError.value || createdId.value || !channel.value || channel.value === 'wechat' || labelInvalid.value) return
    busy.value = true
    rejectInfo.value = null
    startError.value = null
    passwordError.value = null
    flow.resetStart()
    const savePassword = remember.value
    const body: Parameters<typeof accountsApi.create>[0] = {
      channel: channel.value,
      label: label.value.trim(),
      profile_key: channel.value === 'qidian' && profileMode.value === 'pick' ? profileKey.value : undefined,
      login: channel.value === 'qq'
        ? { mode: 'qrcode' }
        : { mode: 'password', account: acctName.value, remember: savePassword,
          ...(savePassword ? { secret: secret.value } : {}) },
    }
    flow.preparePassword(channel.value === 'qidian' && !savePassword ? secret.value : '', () => {
      flow.clearFirstSecret()
      passwordError.value = '本次密码等待已超时,请重新输入密码登录。'
      toastError(passwordError.value)
    })
    // 提交时就清表单,不等网络响应。
    secret.value = ''
    flow.creating(true)
    try {
      const a = await accountsApi.create(body)
      flow.creating(false)
      if (!flow.active() && !flow.cancelling()) return
      createdId.value = a.id
      savePendingFlow(a.id, a.channel)
      // 创建响应到达前可能已收到该账号的状态事件,不能用旧的 created 覆盖它。
      accounts.upsert({ ...a, ...accounts.byId[a.id], label: a.label })
      step.value = channel.value === 'qq' ? 2 : 4
      if (flow.cancelling()) {
        await finishCancellation()
        return
      }
      flow.armStallTimer()
      await startCreatedAccount()
    } catch (e) {
      flow.clearFirstSecret()
      if (flow.cancelling() && !createdId.value) {
        clearPendingFlow()
        if (flow.mounted()) flow.go('/acct')
        return
      }
      if (!flow.active()) return
      if (e instanceof ApiFailure && e.code === 'RESOURCE_EXHAUSTED') {
        rejectInfo.value = { message: e.detail.message, alternatives: e.detail.alternatives ?? [] }
        step.value = 0
      } else {
        toastError(e)
      }
    } finally {
      flow.creating(false)
      if (flow.cancelling() && !createdId.value) cancelling.value = false
      if (flow.active()) busy.value = false
    }
  }

  async function startCreatedAccount(): Promise<void> {
    if (!flow.active() || !createdId.value) return
    flow.starting()
    startError.value = null
    try {
      await accountsApi.start(createdId.value)
      if (!flow.active()) return
      flow.started()
    } catch (e) {
      flow.clearFirstSecret()
      if (!flow.active()) return
      startError.value = e instanceof Error ? e.message : String(e)
      toastError(`启动失败:${startError.value}`)
    }
  }

  async function submitFirstSecret(): Promise<void> {
    if (!flow.active() || !createdId.value || passwordBusy.value || !flow.firstLoginReady()
      || account.value?.state !== 'login_required' || stateCode.value !== 'WAIT_PASSWORD') return
    if (flow.passwordExpired()) { flow.clearFirstSecret(); return }
    const version = flow.passwordVersion()
    passwordBusy.value = true
    try {
      await flow.loginWithFirstPassword(createdId.value)
      if (!flow.active() || version !== flow.passwordVersion()) return
      // #12 受理即清除,后续掉线不能复用。
      flow.clearFirstSecret()
      passwordError.value = null
    } catch (e) {
      if (!flow.active() || version !== flow.passwordVersion()) return
      const busy = e instanceof ApiFailure && e.status === 409 && e.code === 'NOT_APPLICABLE' && e.reason === 'busy'
      if (!busy || !flow.retryFirstPassword()) {
        flow.clearFirstSecret()
        passwordError.value = e instanceof Error ? e.message : String(e)
        toastError(passwordError.value)
      }
    } finally {
      if (flow.active() && version === flow.passwordVersion()) passwordBusy.value = false
    }
  }

  async function submitPassword(): Promise<void> {
    if (!flow.active() || !createdId.value || busy.value || passwordBusy.value || !modalSecret.value) return
    flow.clearFirstSecret()
    const version = flow.passwordVersion()
    passwordBusy.value = true
    const pending = accountsApi.login(createdId.value, { secret: modalSecret.value, remember: false })
    modalSecret.value = ''
    try {
      await pending
      if (!flow.active() || version !== flow.passwordVersion()) return
      passwordError.value = null
      passwordModal.value = false
    } catch (e) {
      if (!flow.active() || version !== flow.passwordVersion()) return
      passwordError.value = e instanceof Error ? e.message : String(e)
      toastError(passwordError.value)
    } finally {
      if (flow.active() && version === flow.passwordVersion()) passwordBusy.value = false
    }
  }


  function openPasswordModal(): void {
    flow.clearFirstSecret()
    passwordModal.value = true
  }

  function closePasswordModal(): void {
    flow.clearFirstSecret()
    modalSecret.value = ''
    passwordModal.value = false
  }

  async function refreshQr(): Promise<void> {
    if (createdId.value) await accounts.refreshPrompt(createdId.value)
  }

  async function retryStart(): Promise<void> {
    if (!flow.active() || !createdId.value || busy.value) return
    flow.clearFirstSecret()
    busy.value = true
    try { await startCreatedAccount() }
    finally { if (flow.active()) busy.value = false }
  }

  const deleteAndBack = cancelWizard

  return {
    restorePendingFlow, finishCancellation, cancelWizard, create, startCreatedAccount,
    submitFirstSecret, submitPassword, openPasswordModal, closePasswordModal, refreshQr, retryStart,
    deleteAndBack,
  }
}
