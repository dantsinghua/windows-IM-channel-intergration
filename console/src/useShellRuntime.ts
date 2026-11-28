import { useExclusiveAction } from '@/stores/load-state'
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useSessionStore } from '@/stores/session'
import { useEventsStore, alertRoute } from '@/stores/events'
import { useAccountsStore } from '@/stores/accounts'
import { useResourcesStore } from '@/stores/resources'
import { useMessagesStore } from '@/stores/messages'
import { useCommandsStore } from '@/stores/commands'
import { useWorkflowsStore } from '@/stores/workflows'
import { useMailStore } from '@/stores/mail'
import { useEnvStore } from '@/stores/env'
import { useJobsStore } from '@/stores/jobs'
import { useUiStore } from '@/stores/ui'
import { useSetupStore } from '@/stores/setup'
import { installGuards } from '@/router'
import { CHANNELS, STATE_CODES } from '@/i18n/zh-CN/codes'
import type { AccountStatePayload, QtEvent } from '@/api/types'

export function useShellRuntime() {
  const route = useRoute()
  const router = useRouter()
  const session = useSessionStore()
  const events = useEventsStore()
  const accounts = useAccountsStore()
  const resources = useResourcesStore()
  const messages = useMessagesStore()
  const commands = useCommandsStore()
  const workflows = useWorkflowsStore()
  const mail = useMailStore()
  const env = useEnvStore()
  const jobs = useJobsStore()
  const ui = useUiStore()
  const setup = useSetupStore()

  const staleSeconds = ref(0)
  let staleTimer: ReturnType<typeof setInterval> | null = null
  let resourceTimer: ReturnType<typeof setInterval> | null = null
  let unsubRoute: (() => void) | undefined

  const onlineByChannel = computed(() =>
    Object.fromEntries(CHANNELS.map((ch) => [ch, accounts.summary[ch].online])) as Record<string, number>)

  const { busy: realtimeRetrying, run: runRetry } = useExclusiveAction()

  /** 认证失败和原门禁重试仍由主进程重取令牌。 */
  function retryRealtime(): Promise<void> {
    return runRetry(async () => {
      await session.retryToken()
      events.retry()
    })
  }

  /** 连接失败使用现有认证重连；没有认证失败证据时不要求重签令牌。 */
  function retryEventStream(): Promise<void> {
    if (events.authLost?.reason !== 'handshake' || session.authState !== 'ok') return retryRealtime()
    return runRetry(async () => {
      events.retry()
      await session.pingAgent()
    })
  }

  // 原15秒健康探测确认服务恢复时，仅恢复因连接失败而停下的事件流。
  watch(() => session.agentReachable && session.authState === 'ok', (ready, wasReady) => {
    if (ready && wasReady === false && !realtimeRetrying.value && !events.connected
        && events.authLost?.reason === 'handshake') events.retry()
  })

  /** 全量拉:首启、以及 WS 重放截断时(§5.1) */
  async function fullReload(mailData: Promise<void>): Promise<void> {
    await Promise.all([accounts.load(), resources.load(), resources.loadMetrics(), mailData.catch(() => undefined)])
    events.markSynced()
  }

  onMounted(async () => {
    session.install()
    await ui.loadFromConfig()
    ui.applyTheme()
    await setup.loadConfig()
    installGuards(() => setup.done)
    if (!setup.done && route.path !== '/setup') void router.replace('/setup')
    // R6-84(2026-10-10):告知改版重勾随「阅读须知」步退役;告知只在偏好设置里按需查看,启动不再核对 ack。

    for (const store of [accounts, resources, messages, commands, workflows, mail, env, jobs]) {
      store.bindEvents()
    }
    events.onReplayTruncated(() => void fullReload(mail.reloadAll()))
    events.start()

    await fullReload(mail.reloadStatus())
    void env.loadAll()

    // 资源池与监控快照来自不同端点；首屏和事件流之外均需兜底刷新。
    resourceTimer = setInterval(() => {
      void resources.load()
      void resources.loadMetrics()
    }, 30000)
    staleTimer = setInterval(() => {
      staleSeconds.value = events.disconnectedAt ? Math.round((Date.now() - events.disconnectedAt) / 1000) : 0
    }, 1000)

    unsubRoute = window.qt?.router.onRoute((r) => { void router.push(r) })

    // 系统通知:→login_required 且非向导中、→error、crit 告警(01 §2.8 / §7 notify 开关)
    events.on('account_state', (ev: QtEvent) => {
      const p = ev.payload as AccountStatePayload
      const id = ev.account_id ?? ''
      if (!ui.notifyEnabled || ev.replayed !== false || route.path.startsWith('/acct/new')) return
      if (p.state === 'login_required') {
        const zh = STATE_CODES[p.state_code]?.zh ?? '需要人工登录'
        void window.qt?.notify(`${id} 需要人工登录`, zh, `/screen/${id}`)
      } else if (p.state === 'error') {
        void window.qt?.notify(`${id} 进入故障`, p.state_reason || '账号异常', `/acct/${id}`)
      }
    })
    events.on('alert', (ev: QtEvent) => {
      const p = ev.payload as { severity?: string; state?: string; title?: string; message?: string; code?: string; subject?: string }
      if (!ui.notifyEnabled || ev.replayed !== false || p.state !== 'firing' || p.severity !== 'crit') return
      void window.qt?.notify(p.title ?? p.code ?? '严重告警', p.message ?? '', alertRoute({ code: p.code ?? '', subject: p.subject ?? '' }))
    })
  })

  watch(
    () => [onlineByChannel.value, events.unreadCount] as const,
    () => {
      void window.qt?.tray.update({ online: onlineByChannel.value, unreadAlerts: events.unreadCount })
    },
    { deep: true },
  )

  watch(() => ui.theme, () => ui.applyTheme())

  onUnmounted(() => {
    events.stop()
    session.uninstall()
    mail.stopPolling()
    if (resourceTimer) clearInterval(resourceTimer)
    if (staleTimer) clearInterval(staleTimer)
    unsubRoute?.()
  })
  return { route, router, session, events, resources, ui, realtimeRetrying, retryRealtime, retryEventStream }
}
