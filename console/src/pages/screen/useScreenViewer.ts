import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useAccountsStore } from '@/stores/accounts'
import { useUiStore } from '@/stores/ui'
import { useSessionStore } from '@/stores/session'
import { accountsApi } from '@/api/client'
import { screenAfterClose, ScreenStream, type StreamClosed, type StreamProfile, type StreamStats } from '@/codec/stream'
import { useScreenInput } from './useScreenInput'

export function useScreenViewer(props: { embedded: boolean; accountId: string }) {
  const route = useRoute()
  const router = useRouter()
  const accounts = useAccountsStore()
  const ui = useUiStore()
  const session = useSessionStore()
  const focusId = ref<string>(props.accountId || String(route.params.id ?? ''))
  const canvas = ref<HTMLCanvasElement | null>(null)
  const stats = ref<StreamStats>({ fps: 0, latencyMs: null, decoder: 'hardware', codec: '', connected: false })
  const degradeMsg = ref('')
  /** #34 关闭码分诊结果(4401/4400/4409/4410/4503 分别提示,不一律「连接失败」) */
  const streamClosed = ref<StreamClosed | null>(null)
  const shotUrl = ref('')
  const shotOpen = ref(false)
  const staticSrc = ref('')
  let stream: ScreenStream | null = null
  let previewTimer: ReturnType<typeof setInterval> | null = null
  let visibilityOff: (() => void) | undefined
  /** 窗口当前是否被最小化/隐藏(§2.7.4:隐藏时全部 pause,轮询也停) */
  let hidden = false
  let active = true

  /** R6-94(2026-10-10 安琳):画面只给企点。微信窗口就在本机桌面上,截图轮询纯属多余(还白占 #33 带宽与 WinAgent) */
  const streamable = computed(() => accounts.items.filter((a) => a.channel === 'qidian'))
  const localAccounts = computed(() => ['qq', 'wechat'].flatMap(ch => accounts.items.filter(a => a.channel === ch)))
  const focus = computed(() => (focusId.value ? accounts.byId[focusId.value] ?? null : null))
  const isWechat = computed(() => focus.value?.channel === 'wechat')
  const loginPhase = computed(() => focus.value?.state === 'login_required')
  const notRunning = computed(() =>
    !!focus.value && ['stopped', 'disabled', 'created'].includes(focus.value.state))
  const starting = computed(() =>
    !!focus.value && ['starting', 'provisioning', 'logging_in'].includes(focus.value.state))
  const isStatic = computed(() => stats.value.decoder === 'static')

  const input = useScreenInput(focus, canvas, isStatic, () => stream, clearConnectionTimers)
  const { relay, readOnly, takeoverAccount, inputStatus, enterReadOnly, sendKey, openIme, closeIme } = input
  const PROFILE_OF: Record<string, StreamProfile> = { focus30: 'focus', focus15: 'focus15', thumb10: 'thumb10' }

  let focusGen = 0
  let retryTimer: ReturnType<typeof setTimeout> | null = null
  let retryWait = 800
  let noFrameTimer: ReturnType<typeof setTimeout> | null = null
  function clearConnectionTimers(): void {
    clearRetry()
    clearNoFrame()
  }

  const SCREEN_STATES = ['running', 'degraded', 'login_required', 'starting']

  function clearNoFrame(): void {
    if (noFrameTimer) { clearTimeout(noFrameTimer); noFrameTimer = null }
  }

  function clearRetry(): void {
    if (retryTimer) { clearTimeout(retryTimer); retryTimer = null }
  }

  /** 账号回到可看画面的状态，或视频断了，就再拉一次。间隔逐步放到 5 秒，避免打满。 */
  function scheduleLive(): void {
    if (!active || readOnly.value) return
    clearRetry()
    const wait = retryWait
    retryWait = Math.min(retryWait * 2, 5000)
    retryTimer = setTimeout(() => {
      retryTimer = null
      if (active && !readOnly.value) void startFocus()
    }, wait)
  }

  /** 连上以后一直没有帧，就不能停在黑画布上。 */
  function armNoFrame(): void {
    clearNoFrame()
    noFrameTimer = setTimeout(() => {
      if (!active || readOnly.value || stats.value.fps > 0) return
      useStillShots('视频流没有出帧，正在重连')
      scheduleLive()
    }, 8000)
  }

  function useStillShots(why: string): void {
    degradeMsg.value = why
    stopAll()
    stats.value = { ...stats.value, decoder: 'static', connected: false, fps: 0 }
    startStaticPreview()
  }

  function draw(frame: VideoFrame): void {
    retryWait = 800
    clearConnectionTimers()
    degradeMsg.value = ''
    const c = canvas.value
    const ctx = c?.getContext('2d')
    if (!c || !ctx) { frame.close(); return }
    if (c.width !== frame.displayWidth || c.height !== frame.displayHeight) {
      c.width = frame.displayWidth
      c.height = frame.displayHeight
      // 切档改了分辨率:以真正解出来的帧尺寸为准
      relay.setMedia(frame.displayWidth, frame.displayHeight)
    }
    ctx.drawImage(frame, 0, 0)
    frame.close()
  }

  function stopAll(): void {
    clearConnectionTimers()
    relay.releaseAll()
    relay.setMedia(0, 0)
    stream?.stop()
    stream = null
    if (previewTimer) clearInterval(previewTimer)
    previewTimer = null
  }

  async function startFocus(manual = false): Promise<void> {
    if (!active || (readOnly.value && !manual)) return
    const gen = ++focusGen
    takeoverAccount.value = ''
    inputStatus.value = ''
    stopAll()
    closeIme()
    const a = focus.value
    if (!a || a.channel === 'qq' || a.channel === 'wechat') return     // R6-94:QQ / 微信都不拉画面
    if (!SCREEN_STATES.includes(a.state)) { scheduleLive(); return }
    streamClosed.value = null
    const s = new ScreenStream(a.id, PROFILE_OF[ui.perfProfile] ?? 'focus', {
      onHeader: (h) => relay.setMedia(h.width, h.height),
      onInputStatus: (accepted, reason) => {
        if (gen !== focusGen) return
        if (reason === 'device_rejected') inputStatus.value = '设备未接受本次输入，请核对当前画面'
        else inputStatus.value = accepted ? '已接管并提交输入' : '输入已拦截。需要操作时请先选择人工接管'
      },
      onStats: (st) => { stats.value = { ...stats.value, ...st } },
      onFrame: draw,
      onFatal: (why) => { degradeMsg.value = why },
      onClosed: (info) => {
        streamClosed.value = info
        // 4403:令牌只能看。停手、不自动重连,等用户点「重新连接(只看)」
        if (info.reason === 'forbidden_inject') { enterReadOnly(); stopAll(); return }
        const next = screenAfterClose(info.reason, info.retryable)
        if (next === 'stop') { stopAll(); return }
        useStillShots(info.text || '画面断开了，正在重连')
        if (next !== 'shots') scheduleLive()
      },
      // 第三档:流已关,改走 #33 截图轮询,点击改走 #35 REST
      onStatic: () => {
        relay.releaseAll()
        startStaticPreview()
      },
    })
    stream = s
    if (hidden) s.pause()
    armNoFrame()
    await s.start()
    if (!active || gen !== focusGen) {
      s.stop()
      if (stream === s) stream = null
    }
  }

  function startStaticPreview(): void {
    if (!active) return
    if (previewTimer) clearInterval(previewTimer)
    previewTimer = setInterval(() => void pollStatic(), 2000)
    void pollStatic()
  }

  async function pollStatic(): Promise<void> {
    if (!active || !focus.value || hidden) return
    const accountId = focus.value.id
    try {
      const shot = await accountsApi.screenshot(accountId)
      if (!active || focus.value?.id !== accountId || !shot.blob) return
      if (staticSrc.value) URL.revokeObjectURL(staticSrc.value)
      staticSrc.value = URL.createObjectURL(shot.blob)
    } catch { /* 下一轮再试 */ }
  }

  /** 窗口可见性:隐藏 → pause,恢复 → resume(§2.7.4 规格策略) */
  function applyVisibility(visible: boolean): void {
    hidden = !visible
    if (visible) {
      stream?.resume()
      if (isStatic.value) void pollStatic()
    } else {
      relay.releaseAll()
      stream?.pause()
    }
  }

  function watchVisibility(): (() => void) | undefined {
    if (window.qt?.window?.onVisibility) return window.qt.window.onVisibility(applyVisibility)
    // 纯浏览器调试(没有 preload):退回页面可见性
    if (typeof document === 'undefined') return undefined
    const onChange = (): void => applyVisibility(document.visibilityState !== 'hidden')
    document.addEventListener('visibilitychange', onChange)
    return () => document.removeEventListener('visibilitychange', onChange)
  }

  const zoom = ref(100)

  function tool(t: string): void {
    if (t === 'back') sendKey('BACK')
    else if (t === 'home') sendKey('HOME')
    else if (t === 'shot') void takeShot()
    else if (t === 'keyboard') openIme()
  }

  /** #33:二进制 + `X-QT-Media-Id`/`X-QT-Sha256` 头 —— 存档时把这两个值一起显示,便于对账 */
  const shotMeta = ref<{ mediaId: string | null; sha256: string | null }>({ mediaId: null, sha256: null })

  async function takeShot(): Promise<void> {
    if (!focus.value) return
    const shot = await accountsApi.screenshot(focus.value.id)
    if (!shot.blob) return
    if (shotUrl.value) URL.revokeObjectURL(shotUrl.value)
    shotUrl.value = URL.createObjectURL(shot.blob)
    shotMeta.value = { mediaId: shot.mediaId, sha256: shot.sha256 }
    shotOpen.value = true
  }

  async function saveShot(): Promise<void> {
    if (!shotUrl.value) return
    const bytes = new Uint8Array(await (await fetch(shotUrl.value)).arrayBuffer())
    await window.qt?.files.saveAs(`${focus.value?.id}-${Date.now()}.png`, 'image/png', bytes)
  }

  function selectThumb(id: string): void {
    focusId.value = id
    ui.focusedAccountId = id
    void router.replace(`/screen/${id}`)
  }

  function startAccount(id: string): void {
    if (accounts.byId[id]?.channel === 'wechat') void router.push({ path: '/acct/new', query: { ch: 'wechat', wxnn: id } })
    else void accountsApi.start(id)
  }

  // 显式切换账号/路由允许开始观看,但不会解除令牌只读状态。
  watch(focusId, () => void startFocus(true))
  // 令牌变化(离开 ok 再回到 ok = 重新取过令牌)才解除只读;换账号不解除
  watch(() => session.authState, (v, old) => { if (v === 'ok' && old !== 'ok') readOnly.value = false })
  watch(() => focus.value?.state, (state, prev) => {
    if (!active || !prev || !state || !SCREEN_STATES.includes(state) || SCREEN_STATES.includes(prev)) return
    retryWait = 800
    void startFocus()
  })
  watch(() => route.params.id, (v) => { if (!props.embedded && v) focusId.value = String(v) })
  watch(() => props.accountId, (v) => { if (props.embedded && v) focusId.value = v })

  onMounted(async () => {
    // 🔴 先注册可见性监听,再走任何可能提前 return 的分支(B5:以前首次自动选账号后 return,监听没注册)
    visibilityOff = watchVisibility()
    if (!accounts.items.length) await accounts.load()
    if (!active) return
    if (focusId.value && !accounts.byId[focusId.value]) {
      try { accounts.upsert(await accountsApi.get(focusId.value)) } catch { return }
    }
    if (!active) return
    // 这里再调一次 startFocus 会和上面的 watch 各开一条 focus 流。
    // 后到的那条被服务端拒绝(同时只允许 1 个),页面就停在空白画布上。
    if (!focusId.value && streamable.value.length) {
      focusId.value = streamable.value[0].id
      return
    }
    await startFocus()
  })

  onUnmounted(() => {
    active = false
    stopAll()
    visibilityOff?.()
    visibilityOff = undefined
    if (shotUrl.value) URL.revokeObjectURL(shotUrl.value)
    if (staticSrc.value) URL.revokeObjectURL(staticSrc.value)
  })
  return {
    ...input, router, focusId, canvas, stats, degradeMsg, streamClosed, shotUrl, shotOpen, staticSrc,
    streamable, localAccounts, focus, isWechat, loginPhase, notRunning, starting, isStatic, zoom, tool,
    startFocus, shotMeta, saveShot, selectThumb, startAccount,
  }
}
