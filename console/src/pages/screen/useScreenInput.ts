import { nextTick, ref, type Ref } from 'vue'
import type { Account } from '@/api/types'
import { accountsApi } from '@/api/client'
import { ApiFailure } from '@/api/http'
import type { ControlFrame, ScreenStream } from '@/codec/stream'
import { normInContain, PointerRelay, restGesture } from './pointer'

export function useScreenInput(
  focus: Ref<Account | null>, canvas: Ref<HTMLCanvasElement | null>, isStatic: Ref<boolean>,
  getStream: () => ScreenStream | null, clearConnectionTimers: () => void,
) {
  /**
   * R6-72:画面注入是 W 级。R 令牌注入 ⇒ #34 以 4403 关 WS、#35 回 403。
   * 渲染进程拿不到令牌级别(session store 只有 authState 三值),只能兜底:
   * 收到 4403 / 403 就进只读 —— 不再发 touch/key/scroll/text、不自动重连;
   * 只读跨账号保持(令牌是同一张),直到令牌变化(authState 离开 ok 再回到 ok = 重新取过令牌)。
   */
  const readOnly = ref(false)
  const takeoverAccount = ref('')
  const inputStatus = ref('')
  /** 画布指针 → #34 控制帧(首帧前不发、move ≤ 60 Hz、长按期间不发任何东西) */
  function sendInput(frame: ControlFrame): boolean {
    if (readOnly.value || !focus.value) return false
    const takeover = takeoverAccount.value === focus.value.id
    const sent = !!getStream()?.send(takeover ? { ...frame, takeover: true } : frame)
    if (takeover && sent) {
      takeoverAccount.value = ''
      inputStatus.value = '等待设备交接'
    }
    return sent
  }

  function sendRestInput(body: Record<string, unknown>): void {
    if (readOnly.value || !focus.value) return
    const account = focus.value.id
    const takeover = takeoverAccount.value === account
    if (takeover) { takeoverAccount.value = ''; inputStatus.value = '等待设备交接' }
    void accountsApi.streamInput(account, takeover ? { ...body, takeover: true } : body).then(() => {
      if (takeover && focus.value?.id === account) inputStatus.value = '已接管并提交输入'
    }).catch((error: unknown) => {
      if (focus.value?.id === account) {
        inputStatus.value = error instanceof ApiFailure && error.detail.reason === 'device_rejected'
          ? '设备未接受本次输入，请核对当前画面' : '输入未确认，请核对当前画面'
        /** #35 REST 注入被拒(R 令牌 ⇒ 403):进只读,之后不再请求 */
        if (error instanceof ApiFailure && error.status === 403) enterReadOnly()
      }
    })
  }

  function toggleTakeover(): void {
    if (focus.value?.channel !== 'qidian' || readOnly.value) return
    takeoverAccount.value = takeoverAccount.value === focus.value.id ? '' : focus.value.id
    inputStatus.value = takeoverAccount.value ? '下一次画面输入将请求人工接管' : ''
  }

  const relay = new PointerRelay((f) => { sendInput(f) })
  /** 流模式:canvas 指针事件原样透传(down / move / up / cancel),前端不合成 tap / longpress */
  function onCanvasPointer(e: PointerEvent, kind: 'down' | 'move' | 'up' | 'cancel'): void {
    if (focus.value?.channel === 'wechat' || !getStream() || readOnly.value) return
    const el = e.currentTarget as HTMLElement | null
    if (!el) return
    const box = el.getBoundingClientRect()
    if (kind === 'down') {
      if (relay.down(e, box)) {
        e.preventDefault()
        el.focus?.()
        try { el.setPointerCapture(e.pointerId) } catch { /* 指针已失效 */ }
      }
    } else if (kind === 'move') {
      relay.move(e, box)
    } else if (kind === 'up') {
      relay.up(e, box)
      try { el.releasePointerCapture(e.pointerId) } catch { /* 已释放 */ }
    } else {
      relay.cancel(e.pointerId)
    }
  }

  function onWheel(e: WheelEvent): void {
    if (focus.value?.channel === 'wechat' || !getStream() || readOnly.value) return
    const el = e.currentTarget as HTMLElement | null
    if (el) relay.wheel(e, e.deltaX, e.deltaY, el.getBoundingClientRect())
  }

  /**
   * 静态预览模式:#35 只有 tap/swipe,没有 down/move/up,
   * 所以按下记起点、松手时把整段手势换成一条 REST(长按 = 原地 swipe)。
   */
  let staticDown: { x: number; y: number; t: number; last: { x: number; y: number }; pointerId: number } | null = null

  function staticPoint(e: PointerEvent): { x: number; y: number } | null {
    const el = e.currentTarget as HTMLImageElement | null
    if (!el || !el.naturalWidth || !el.naturalHeight) return null
    return normInContain(e.clientX, e.clientY, el.getBoundingClientRect(), el.naturalWidth, el.naturalHeight)
  }

  function onStaticPointer(e: PointerEvent, kind: 'down' | 'move' | 'up' | 'cancel'): void {
    if (focus.value?.channel === 'wechat' || !focus.value || readOnly.value) return
    const el = e.currentTarget as HTMLElement | null
    if (kind === 'down') {
      const p = staticPoint(e)
      if (!p) return
      e.preventDefault()
      el?.focus?.()
      staticDown = { ...p, t: Date.now(), last: p, pointerId: e.pointerId }
      try { el?.setPointerCapture(e.pointerId) } catch { /* 指针已失效 */ }
      return
    }
    if (!staticDown || staticDown.pointerId !== e.pointerId) return
    if (kind === 'move') {
      const p = staticPoint(e)
      if (p) staticDown.last = p
      return
    }
    const start = staticDown
    staticDown = null
    if (kind === 'cancel') return
    const end = staticPoint(e) ?? start.last
    sendRestInput(restGesture(start, end, Date.now() - start.t))
  }

  /** 控制键 → `key`(按下 + 抬起各一帧);静态预览走 #35 */
  function sendKey(keycode: string): void {
    if (readOnly.value) return
    if (!isStatic.value && sendInput({ type: 'key', keycode, action: 'down' })) {
      if (!sendInput({ type: 'key', keycode, action: 'up' })) inputStatus.value = '按键松开未确认，请核对当前画面'
      return
    }
    sendRestInput({ type: 'key', keycode })
  }

  function sendText(text: string): void {
    if (!text || readOnly.value) return
    if (isStatic.value) sendRestInput({ type: 'text', text })
    else sendInput({ type: 'text', text })
  }

  const KEYCODE_OF: Record<string, string> = {
    Enter: 'ENTER', Backspace: 'DEL', Escape: 'ESCAPE', Tab: 'TAB', Delete: 'FORWARD_DEL',
    ArrowUp: 'DPAD_UP', ArrowDown: 'DPAD_DOWN', ArrowLeft: 'DPAD_LEFT', ArrowRight: 'DPAD_RIGHT',
    Home: 'MOVE_HOME', End: 'MOVE_END', PageUp: 'PAGE_UP', PageDown: 'PAGE_DOWN',
  }

  /**
   * 输入框攒字:可打印字符不逐个当 `text` 发(一次按键一条注入,又慢又会被输入法拆碎),
   * 而是攒进输入框(中文输入法也在这里上屏),回车一次发整段 `text`。
   * 登录态下(可能是密码/短信码)输入框按密码框显示,不回显(§2.7.4 / §6)。
   */
  const imeOpen = ref(false)
  const imeText = ref('')
  const imeInput = ref<HTMLInputElement | null>(null)

  function openIme(initial = ''): void {
    if (readOnly.value) return
    imeOpen.value = true
    imeText.value += initial
    void nextTick(() => imeInput.value?.focus())
  }

  function closeIme(): void {
    imeOpen.value = false
    imeText.value = ''
  }

  function submitIme(): void {
    const text = imeText.value
    closeIme()
    sendText(text)
    canvas.value?.focus()
  }

  function onImeKey(e: KeyboardEvent): void {
    // 输入法组字中(拼音候选)的回车 / Esc 归输入法,不算提交
    if (e.isComposing || e.keyCode === 229) return
    if (e.key === 'Enter') { e.preventDefault(); submitIme() }
    else if (e.key === 'Escape') { e.preventDefault(); closeIme(); canvas.value?.focus() }
  }

  function onKey(e: KeyboardEvent): void {
    if (focus.value?.channel === 'wechat' || readOnly.value || (!getStream() && !isStatic.value) || e.isComposing) return
    if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) {
      e.preventDefault()
      openIme(e.key)
      return
    }
    const keycode = KEYCODE_OF[e.key]
    if (!keycode) return
    e.preventDefault()
    sendKey(keycode)
  }

  /** 进只读:先置位再松开指针(松开时的 up/cancel 也不许再发) */
  function enterReadOnly(): void {
    readOnly.value = true
    takeoverAccount.value = ''
    inputStatus.value = ''
    clearConnectionTimers()
    relay.releaseAll()
    staticDown = null
    closeIme()
  }

  return {
    relay, readOnly, takeoverAccount, inputStatus, toggleTakeover, enterReadOnly, sendKey, openIme, closeIme,
    onCanvasPointer, onStaticPointer, onWheel, onKey, imeOpen, imeText, imeInput, onImeKey, submitIme,
  }
}
