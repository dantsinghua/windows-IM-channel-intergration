import { message } from 'ant-design-vue'
import { accountsApi, commandsApi } from '@/api/client'
import type { WizardState } from './wizardState'

type WizardNavigation = { active: () => boolean; go: (path: string) => void; armStallTimer: () => void }

export function useWechatSetup(state: WizardState, { active, go, armStallTimer }: WizardNavigation) {
  const {
    route, accounts, resources, session, settings, TOAST_S, toastError, channel, step, busy,
    createdId, profiles, wxStatus, wxVersionMatch, wxPickIndex, stateCode, wxFailed,
    loginSessionId, wxModuleEnabled, wxStatusError, wxModuleState, wxInstalls, wxNarratorChecking,
    syncWechatStep, wxReinstallCk, wxModuleLabel, wxDetected, wxMatch, wxAction,
    holderBusy, prompt, wxReadUnavailable, wxFailureReason, account,
  } = state

  async function withBusy(action: () => Promise<void>): Promise<void> {
    busy.value = true
    try { await action() } catch (e) { toastError(e) }
    finally { busy.value = false }
  }

  async function preload(): Promise<void> {
    await resources.load()
    if (channel.value === 'qidian') {
      try { profiles.value = (await commandsApi.deviceProfiles()).items } catch { profiles.value = [] }
    }
    if (channel.value === 'wechat') await loadWxStatus()
  }

  async function loadWxStatus(): Promise<void> {
    wxStatusError.value = ''
    try {
      if (!window.qt?.wa) throw new Error('WinAgent 连接不可用，无法确认微信模块状态')
      const status = await window.qt.wa.invoke('wechat.status', {}) as Record<string, unknown>
      if (typeof status?.enabled !== 'boolean') throw new Error('WinAgent 未返回有效的微信模块状态')
      wxStatus.value = status
    } catch (e) {
      wxStatus.value = null
      wxStatusError.value = e instanceof Error ? e.message : '无法确认微信模块状态，请重新检查服务连接'
    }
    // #29 只在模块已启用时才有意义(关着时 WinAgent 没有可比对的安装信息);失败不挡步①
    try {
      wxVersionMatch.value = wxStatus.value?.enabled === true
        ? await window.qt?.wa.invoke('wechat.version-match', {}) as Record<string, unknown>
        : null
    } catch { wxVersionMatch.value = null }
  }

  async function enableWechatModule(): Promise<void> {
    if (busy.value || wxModuleState.value !== 'disabled') return
    if (!window.qt?.wa || !session.winagentOnline) {
      toastError('请在已连接 WinAgent 的机器人采集终端启用微信模块。')
      return
    }
    await withBusy(async () => {
      await settings.saveWechatModule({ enabled: true })
      await loadWxStatus()
      if (!wxModuleEnabled.value) throw new Error('尚未确认微信模块已启用，请检查服务连接后重试。')
      message.success('微信模块已启用', TOAST_S)
    })
  }

  /* ── 微信流程 ── */

  async function reinstall(): Promise<void> {
    await withBusy(async () => {
      await window.qt?.wa.invoke('wechat.reinstall', {
        install_path: wxInstalls.value[wxPickIndex.value]?.path,
        confirmed: true,
      })
      await loadWxStatus()
      step.value = 1
    })
  }

  async function checkNarrator(): Promise<void> {
    if (!window.qt?.wa) {
      toastError('请在机器人采集终端中读取微信状态。请先打开本机微信。')
      return
    }
    wxNarratorChecking.value = true
    try {
      const st = (await window.qt.wa.invoke('wechat.login.status', {})) as { phase?: string; narrator?: { state?: string; remaining_s?: number | null; stop_pending?: boolean } }
      await accounts.load()
      if (!active()) return
      syncWechatStep()
      if (wxFailed.value) return
      const n = st.narrator ?? {}
      if (st.phase === 'idle') message.info('当前没有进行中的微信登录会话，请根据账号状态重新发起。', TOAST_S)
      else if (n.stop_pending) message.info('正在关闭讲述人,请稍候。', TOAST_S)
      else if (n.state === 'running') message.info('讲述人正在运行，正在等待登录流程确认微信状态。', TOAST_S)
      else message.info('已刷新登录进度，请按当前步骤提示继续。', TOAST_S)
    } catch (e) {
      toastError(e)
    } finally {
      wxNarratorChecking.value = false
    }
  }

  async function startWechatFlow(): Promise<void> {
    if (!active() || busy.value) return
    if (createdId.value) { await keyRetry(); return }
    await withBusy(async () => {
      const target = route.query.wxnn as string | undefined
      const r = target ? await accountsApi.switchTo(target) : await accountsApi.switchNew()
      if (!active()) return
      createdId.value = target ?? r.target
      step.value = 3
      await accounts.load()
      if (!active()) return
      syncWechatStep()
      if (!wxFailed.value) armStallTimer()
    })
  }

  /**
   * R6-91:向导里的号还没走完绑定(wxid 未回填)——只调 WinAgent `key/retry` 就算取到钥也没人做回填/绑定,账号救不回来。
   * 改为让 Agent 重跑这个号的登录流(#9 start;degraded(KEY_FAIL|WAIT_UI_TREE) 的微信号允许重跑,**不登出微信**)。
   */
  async function keyRetry(): Promise<void> {
    if (!active() || !createdId.value || busy.value) return
    const readRetry = stateCode.value === 'WECHAT_READ_FAILED'
    await withBusy(async () => {
      await accountsApi.start(createdId.value!)
      if (!active()) return
      await accounts.load()
      if (!active()) return
      syncWechatStep()
      if (!wxFailed.value) armStallTimer()
      message.info(readRetry ? '已受理消息读取重试，不会重新取钥。请等待读取状态更新。' : '已受理重试，正在检查取钥环境。请等待当前步骤提示。', TOAST_S)
    })
  }

  async function recheckRead(): Promise<void> {
    if (stateCode.value === 'WECHAT_READ_FAILED') await keyRetry()
    else await loadWxStatus()
  }

  /** 向导内「取消」也走 Agent 级取消(R4-4),不打 WinAgent 17610 */
  async function cancelWechatLogin(): Promise<void> {
    if (!createdId.value || !loginSessionId.value) return
    try {
      const r = await accountsApi.loginCancel(createdId.value, loginSessionId.value)
      if (r.stale) message.info('该次登录尝试已结束')
      else message.success('已取消本次登录')
    } catch (e) {
      toastError(e)
    } finally {
      await resources.load()
      go('/acct')
    }
  }

  return {
    createdId, resources, session, step, busy, wxVersionMatch, wxPickIndex, wxReinstallCk, wxStatusError,
    wxModuleState, wxModuleLabel, wxDetected, wxMatch, wxAction, wxInstalls, holderBusy, stateCode,
    wxNarratorChecking, loginSessionId, prompt, wxReadUnavailable, wxFailed, wxFailureReason,
    account, go, loadWxStatus, enableWechatModule, reinstall, startWechatFlow, checkNarrator,
    keyRetry, recheckRead, cancelWechatLogin, preload,
  }
}
