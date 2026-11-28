import { computed, defineAsyncComponent, onMounted, onUnmounted, ref, toDisplayString, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { message } from 'ant-design-vue'
import { useAccountsStore } from '@/stores/accounts'
import { useResourcesStore } from '@/stores/resources'
import { useSessionStore } from '@/stores/session'
import { useSettingsStore } from '@/stores/settings'
import { STATE_CODES, type Channel } from '@/i18n/zh-CN/codes'
import type { Account, DeviceProfileTemplate } from '@/api/types'

export function wizardState() {
  const route = useRoute()
  const router = useRouter()
  const accounts = useAccountsStore()
  const resources = useResourcesStore()
  const session = useSessionStore()
  const settings = useSettingsStore()
  const AccountScreen = defineAsyncComponent(() => import('@/pages/screen/ScreenPage.vue'))
  const screenOpen = ref(false)
  /** 操作失败一律 3 秒 toast(安琳 2026-10-10:不在页面上留红字),成功/取消同样走 toast;只有「状态」才留在页面上 */
  const TOAST_S = 3
  function toastError(e: unknown): void {
    message.error(e instanceof Error ? e.message : String(e), TOAST_S)
  }

  const channel = ref<Channel | null>((route.query.ch as Channel) ?? null)
  const step = ref(0)
  const busy = ref(false)
  const createdId = ref<string | null>(null)
  const rejectInfo = ref<{ message: string; alternatives: unknown[] } | null>(null)
  const stalled = ref(false)
  const startError = ref<string | null>(null)
  const passwordError = ref<string | null>(null)
  const passwordBusy = ref(false)
  const restoreError = ref<string | null>(null)
  const cancelError = ref<string | null>(null)
  const cancelling = ref(false)
  const FLOW_STORAGE_KEY = 'qtrade.acct-new.pending'
  /* 企点表单 */
  const label = ref('')
  const profileMode = ref<'random' | 'pick'>('random')
  const profileKey = ref<string | undefined>()
  const profiles = ref<DeviceProfileTemplate[]>([])
  const acctName = ref('')
  const secret = ref('')
  const showSecret = ref(false)
  const remember = ref(true)
  const passwordModal = ref(false)
  const modalSecret = ref('')

  /* 微信流程 */
  const wxStatus = ref<Record<string, any> | null>(null)
  /** 02 #29 `GET /wa/v1/wechat/version-match` → `{match, action, current_version, bundled_version, dll, status}` */
  const wxVersionMatch = ref<Record<string, any> | null>(null)
  const wxPickIndex = ref(0)
  const wxReinstallCk = ref({ backup: false, autoupdate: false, confirm: false })
  const STEP_NAMES: Record<Channel, string[]> = {
    qidian: ['资源预检', '起名', '机型档案', '账号密码', '创建与登录', '完成'],
    qq: ['资源预检', '起名', '扫码', '完成'],
    wechat: ['检查模块与槽位', '版本匹配', '发起', '讲述人仪式', '首次登录', '取钥', '完成'],
  }

  const steps = computed(() => (channel.value ? STEP_NAMES[channel.value] : []))
  const account = computed<Account | null>(() => (createdId.value ? accounts.byId[createdId.value] ?? null : null))
  const prompt = computed(() => (createdId.value ? accounts.prompts[createdId.value] ?? null : null))
  const stateCode = computed(() => account.value?.state_code ?? '')
  const wxFailed = computed(() => channel.value === 'wechat' && (
    ['stopped', 'error', 'disabled'].includes(account.value?.state ?? '') || ['KEY_FAIL', 'WECHAT_READ_FAILED'].includes(stateCode.value)
  ))
  const wxReadUnavailable = computed(() => stateCode.value === 'WECHAT_READ_FAILED' || wxFailed.value && stateCode.value === 'KEY_FAIL'
    && wxStatus.value?.chatlog?.key_ok === true
    && (!account.value?.self_uid || wxStatus.value?.wechat?.wxid === account.value.self_uid))
  const wxFailureReason = computed(() => account.value?.state_reason
    || STATE_CODES[stateCode.value]?.zh || '本次微信登录已结束，尚未完成取钥。请检查环境后重试。')
  const loginSessionId = computed(() => (createdId.value ? accounts.loginSessions[createdId.value] ?? null : null))
  const canAddHere = computed(() => (channel.value ? resources.canAdd[channel.value] ?? 0 : 0))
  const labelDup = computed(() => accounts.items.some((a) => a.label === label.value.trim() && a.id !== createdId.value))
  const labelInvalid = computed(() => !label.value.trim() || label.value.trim().length > 20 || labelDup.value)
  const formLastStep = computed(() => channel.value === 'qidian' ? 3 : channel.value === 'qq' ? 1 : 2)
  const canNavigateForm = computed(() => !busy.value && !restoreError.value && !createdId.value && Number.isInteger(step.value) && step.value <= formLastStep.value)
  const nextDisabled = computed(() => busy.value
    || (step.value === 0 && channel.value !== 'wechat' && canAddHere.value === 0)
    || (step.value === 1 && channel.value !== 'wechat' && labelInvalid.value)
    || (channel.value === 'wechat' && step.value === 0 && (!wxModuleEnabled.value || resources.hasPending)))

  /**
   * R6-86:步①/② 的数据来源以 02 为准 ——
   * - 模块是否启用 = #28 `GET /wa/v1/wechat/status` 的 `enabled`;
   * - 会话代理是否在线 = Agent `#72 /system/health` 的 `winagent.user_agent`(`session.userAgentOnline`),**不从 #28 取**;
   * - 检测到的微信版本 = #28 `wechat.version`;结论/处理/随包版本 = #29 `GET /wa/v1/wechat/version-match`。
   * 此前照 01 旧文读 `module_enabled/user_agent/match`,WinAgent 从不返回这些键 ⇒ 真机上永远「未启用 / 不在线」。
   */
  const wxModuleEnabled = computed(() => wxStatus.value?.enabled === true)
  const wxStatusError = ref('')
  const wxModuleState = computed(() => wxStatus.value?.enabled === true ? 'enabled' : wxStatus.value?.enabled === false ? 'disabled' : 'unknown')
  const wxModuleLabel = computed(() => ({ enabled: '已启用', disabled: '未启用', unknown: '无法确认' })[wxModuleState.value])
  const wxDetected = computed(() => (wxStatus.value?.wechat as { installed?: boolean; version?: string | null } | null) ?? null)
  const wxMatch = computed(() => (wxVersionMatch.value?.match as string) ?? '')
  const wxAction = computed(() => (wxVersionMatch.value?.action as string) ?? '')
  const wxInstalls = computed(() => (wxStatus.value?.installed as { path: string; version: string }[]) ?? [])
  const holderBusy = computed(() => (resources.slots?.holder ?? '') !== '')
  /**
   * 步④ 的按钮此前没有任何处理(2026-10-10 安琳:「点了没反应」)。讲述人由 WinAgent 会话代理自动开启(05 §2.4.3),
   * 控制台不能也不该去起它;这里只做一件诚实的事:读 #33 `login/status`(白名单③只读),把讲述人现状说清楚。
   */
  const wxNarratorChecking = ref(false)
  const finalStep = computed(() => channel.value ? STEP_NAMES[channel.value]?.length - 1 : NaN)
  const completion = computed(() => {
    const a = account.value
    if (a?.state !== 'running' || step.value !== finalStep.value) return null
    const details: { text: string; css?: string }[] = [
      { text: `账号 ${createdId.value ?? ''} · ${a.label ?? ''}` },
      { text: `昵称 ${a.self_nick ?? '—'}` },
    ]
    if (channel.value === 'qq') {
      details.push({ text: `QQ 号 ${a.self_uid ?? '—'}` },
        { text: '设备指纹已存入 qq_data 卷,下次启动免扫码;请勿删除数据卷。', css: 'qt-small qt-muted' })
    } else if (channel.value === 'qidian') {
      details.push({ text: `端口 adb${a.runtime?.adb_port ?? ''} 流${a.runtime?.stream_port ?? ''}` })
    } else {
      details.push({ text: ' 微信 PC 勿休眠、勿锁屏(锁屏会进 degraded(SCREEN_LOCKED),发送不可用)。 ', css: 'qt-small qt-muted' })
      if (a.wxid) details.push({ text: `wxid ${a.wxid}`, css: 'qt-small' })
    }
    return { details, mismatch: a.wxid && route.query.wxnn && a.id !== route.query.wxnn
      ? ` 登录的是 ${toDisplayString(a.id)},不是你选的 ${toDisplayString(route.query.wxnn)}` : '' }
  })
  function navigate(path: string, leave: () => void): void {
    if (path !== `/screen/${createdId.value}`) clearPendingFlow()
    leave()
    void router.push(path)
  }

  function clearPendingFlow(): void {
    try { window.sessionStorage.removeItem(FLOW_STORAGE_KEY) } catch { /* 存储被禁用时仍可继续当前流程 */ }
  }

  function savePendingFlow(id: string, ch: Channel): void {
    if (ch === 'wechat') return
    try {
      // 仅持久化已建档身份,不复制表单、账号名、密码或登录提示。
      window.sessionStorage.setItem(FLOW_STORAGE_KEY, JSON.stringify({ createdId: id, channel: ch }))
    } catch {
      message.warning('无法保存向导进度,刷新后请到账号列表继续。')
    }
  }

  function syncWechatStep(): void {
    if (channel.value !== 'wechat' || !account.value) return
    if (account.value.state === 'running') step.value = 6
    else if (wxFailed.value || ['WAIT_KEY_IMG', 'WAIT_KEY_RELOGIN'].includes(stateCode.value)) step.value = 5
    else if (stateCode.value === 'WAIT_QRCODE') step.value = 4
    else step.value = 3
  }


  return {
    finalStep, completion, navigate, route, router, accounts, resources, session, settings, AccountScreen, screenOpen, TOAST_S,
    toastError, channel, step, busy, createdId, rejectInfo, stalled, startError, passwordError,
    passwordBusy, restoreError, cancelError, cancelling, FLOW_STORAGE_KEY, label,
    profileMode, profileKey, profiles, acctName, secret, showSecret, remember, passwordModal,
    modalSecret, wxStatus, wxVersionMatch, wxPickIndex, wxReinstallCk, STEP_NAMES, steps, account,
    prompt, stateCode, wxFailed, wxReadUnavailable, wxFailureReason, loginSessionId, canAddHere,
    labelDup, labelInvalid, formLastStep, canNavigateForm, nextDisabled, wxModuleEnabled,
    wxStatusError, wxModuleState, wxModuleLabel, wxDetected, wxMatch, wxAction, wxInstalls,
    holderBusy, wxNarratorChecking, clearPendingFlow, savePendingFlow,
    syncWechatStep,
  }
}

export type WizardState = ReturnType<typeof wizardState>

interface WizardLifecycle {
  active(): boolean
  armStallTimer(): void
  clearStallTimer(): void
  clearFirstSecret(): void
  submitFirstSecret(): Promise<void>
  loadWxStatus(): Promise<void>
  restorePendingFlow(): Promise<void>
  preload(): Promise<void>
  unmount(): void
}

export function useWizardNavigation(state: WizardState, lifecycle: WizardLifecycle) {
  const { screenOpen, channel, step, createdId, startError, passwordError, account, stateCode, wxFailed,
    formLastStep, finalStep, canNavigateForm, nextDisabled, clearPendingFlow, syncWechatStep } = state
  function nextFormStep(): void {
    if (canNavigateForm.value && step.value < formLastStep.value && !nextDisabled.value) step.value++
  }

  function pickChannel(ch: Channel): void {
    channel.value = ch
    step.value = 0
    void lifecycle.preload()
  }

  watch(() => [account.value?.state, stateCode.value] as const, ([s, c]) => {
    if (!lifecycle.active() || !s) return
    lifecycle.armStallTimer()
    if (['running', 'degraded', 'error', 'stopping', 'stopped', 'disabled'].includes(s)
      || ['fail', 'offline'].includes(STATE_CODES[c]?.group ?? '')) lifecycle.clearFirstSecret()
    if (s === 'running') {
      clearPendingFlow()
      startError.value = null
      passwordError.value = null
      step.value = Number.isFinite(finalStep.value) ? finalStep.value : 6
    } else if (channel.value === 'qidian' || channel.value === 'qq') {
      step.value = channel.value === 'qq' ? 2 : 4
      void lifecycle.submitFirstSecret()
    }
    if (channel.value === 'wechat' && s !== 'running') {
      syncWechatStep()
      if (wxFailed.value) {
        void lifecycle.loadWxStatus()
        lifecycle.clearStallTimer()
      }
    }
  })

  watch(createdId, () => { screenOpen.value = false })

  onMounted(async () => {
    await lifecycle.restorePendingFlow()
    if (lifecycle.active() && channel.value) void lifecycle.preload()
  })
  onUnmounted(lifecycle.unmount)
  return { nextFormStep, pickChannel }
}
