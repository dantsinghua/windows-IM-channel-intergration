import { websocketOrigin } from '@/api/ws'
import { agentOrigin } from '@/api/http'

export type StreamProfile = 'thumb' | 'focus' | 'focus15' | 'thumb10'
export type DecodePath = 'hardware' | 'software' | 'static'

export interface StreamHeader {
  codec: string
  width: number
  height: number
  profile?: StreamProfile
  fps?: number
  seq0?: number
}

export interface StreamStats {
  fps: number
  latencyMs: number | null
  decoder: DecodePath
  codec: string
  connected: boolean
}

export interface ControlFrame {
  type: 'touch' | 'key' | 'scroll' | 'text' | 'pause' | 'resume' | 'profile' | 'pong'
  [k: string]: unknown
}

export const SUBPROTOCOL = 'qtrade-scrcpy-v1'
/** 解码器队列超过这个数就开始丢非关键帧 */
export const MAX_DECODE_QUEUE = 6
/** 同一档连续解码出错这么多次才降档(01 §2.7.4 降级 1) */
export const MAX_DECODE_ERRORS = 3
const PROBE_CODEC = 'avc1.42E01E'

export function streamUrl(accountId: string, profile: StreamProfile): string {
  return `${websocketOrigin(agentOrigin())}/api/v1/accounts/${accountId}/stream?profile=${profile}`
}

/** 拆一帧二进制:前 8 字节 PTS(ms, BE uint64)+ Annex-B NAL */
export function parseFrame(buf: ArrayBuffer): { ptsMs: number; nal: Uint8Array } {
  const ptsMs = Number(new DataView(buf).getBigUint64(0))
  return { ptsMs, nal: new Uint8Array(buf, 8) }
}

export interface AnnexNal {
  /** NAL 头的低 5 位:7=SPS,8=PPS,5=IDR */
  type: number
  /** 不含起始码,含 NAL 头 */
  bytes: Uint8Array
}

/**
 * 拆 Annex-B。4 字节起始码 `00 00 00 01` 与 3 字节 `00 00 01` 都认。
 * `00 00 03` 是防竞争字节(emulation prevention),不是起始码,原样留在 NAL 里。
 * NAL 末尾的 `00`(下一个 4 字节起始码前多出的 trailing_zero)剥掉 —— 合法 NAL 不以 `00` 结尾。
 */
export function splitAnnexB(data: Uint8Array): AnnexNal[] {
  const marks: { sc: number; payload: number }[] = []
  for (let i = 0; i + 2 < data.length; i++) {
    if (data[i] !== 0 || data[i + 1] !== 0) continue
    if (data[i + 2] === 1) {
      marks.push({ sc: i, payload: i + 3 })
      i += 2
    } else if (data[i + 2] === 0 && i + 3 < data.length && data[i + 3] === 1) {
      marks.push({ sc: i, payload: i + 4 })
      i += 3
    }
  }
  const out: AnnexNal[] = []
  for (let n = 0; n < marks.length; n++) {
    let end = n + 1 < marks.length ? marks[n + 1].sc : data.length
    while (end > marks[n].payload && data[end - 1] === 0) end--
    const bytes = data.subarray(marks[n].payload, end)
    if (!bytes.length) continue
    out.push({ type: bytes[0] & 0x1f, bytes })
  }
  return out
}

/** Annex-B 关键帧判定:找 NAL type 5(IDR)或 7(SPS) */
export function isKeyFrame(nal: Uint8Array): boolean {
  return splitAnnexB(nal).some((n) => n.type === 5 || n.type === 7)
}

/**
 * WebCodecs 解 `avc1` 要的是 avcC 描述 + 4 字节长度前缀的 NAL,不是裸 Annex-B。
 * 把 Annex-B 直接塞进 `EncodedVideoChunk` 时,解码器报错、画布保持空白。
 * SPS/PPS 字节原样放进 avcC(含防竞争字节,avcC 存的就是 NAL 原文)。
 */
export function buildAvcC(sps: Uint8Array, pps: Uint8Array): { codec: string; description: Uint8Array } {
  const hex = (b: number) => b.toString(16).toUpperCase().padStart(2, '0')
  const codec = `avc1.${hex(sps[1] ?? 0)}${hex(sps[2] ?? 0)}${hex(sps[3] ?? 0)}`
  const description = new Uint8Array(11 + sps.length + pps.length)
  const lengths = new DataView(description.buffer)
  description.set([1, sps[1] ?? 0x42, sps[2] ?? 0xe0, sps[3] ?? 0x1f, 0xff, 0xe1])
  lengths.setUint16(6, sps.length)
  description.set(sps, 8)
  const ppsCountOffset = 8 + sps.length
  description[ppsCountOffset] = 1
  lengths.setUint16(ppsCountOffset + 1, pps.length)
  description.set(pps, ppsCountOffset + 3)
  return { codec, description }
}

/** 一条访问单元里的 NAL 串成 AVCC(每条前面 4 字节大端长度)。 */
export function lengthPrefixed(nals: Uint8Array[]): Uint8Array {
  const out = new Uint8Array(nals.reduce((size, nal) => size + 4 + nal.length, 0))
  const lengths = new DataView(out.buffer)
  let offset = 0
  for (const nal of nals) {
    lengths.setUint32(offset, nal.length)
    out.set(nal, offset + 4)
    offset += 4 + nal.length
  }
  return out
}

/**
 * 🔴 #34 的关闭码分诊(backend-api-2 §6:「前四个要分别提示,不要一律『连接失败』」)。
 * 02 §3.4.7 目前只定义了 4401/4400,其余三个是后端为 #34 补的(待文档方在 §3.4.7 补登,
 * 控制台的关闭码表 01 §5.1 也要跟着加)。
 */
export const STREAM_CLOSE_CODES: Record<number, { reason: string; text: string; retryable: boolean }> = {
  4401: { reason: 'unauthorized', text: '令牌无效或已过期,需要重新取令牌', retryable: false },
  4400: { reason: 'bad_request', text: '画面流参数或控制帧格式不对', retryable: false },
  4409: { reason: 'channel_no_stream', text: '该通道不提供画面流(微信请改用截图预览)', retryable: false },
  4410: { reason: 'focus_taken', text: '该账号已有 focus 连接(同时只允许 1 个)', retryable: true },
  /** R6-74:服务端单帧发送超 5 s(客户端接收/解码跟不上)⇒ 4408,可重试 */
  4408: { reason: 'client_too_slow', text: '接收超时:网络或解码太慢,正在重连', retryable: true },
  /** R6-72:#34 画面注入为 W 级,R 令牌发 touch/key/scroll/text ⇒ 4403;不可重试(重连后仍只能看) */
  4403: { reason: 'forbidden_inject', text: '当前令牌只能观看,不能操作画面', retryable: false },
  4503: { reason: 'stream_backend_missing', text: '画面流后端未就绪(本期未装配执行体)', retryable: false },
}

export interface StreamClosed {
  code: number
  reason: string
  text: string
  /** 本次连接曾经 open 过没有 —— 区分「握手就被拒」与「看着看着断了」 */
  everOpened: boolean
  /** 重试有没有意义(4503/4409/4403/4401/4400 都没有;4410/4408 有) */
  retryable: boolean
}

export function classifyClose(code: number, everOpened: boolean, reasonText = ''): StreamClosed {
  // 4503 有两种：真的没装画面服务，和重启时手机还没起来。后者必须重连，不能停在黑画布上。
  if (code === 4503 && reasonText.includes('打开失败')) {
    return { code, reason: 'stream_open_failed', text: '企点还在起来，画面会自己接上', everOpened, retryable: true }
  }
  const known = STREAM_CLOSE_CODES[code]
  if (known) return { code, reason: known.reason, text: known.text, everOpened, retryable: known.retryable }
  if (code === 1000 || code === 1001) return { code, reason: 'normal', text: '画面流已关闭', everOpened, retryable: true }
  return { code, reason: 'transport', text: `画面流连接中断(关闭码 ${code || '未知'})`, everOpened, retryable: true }
}

/** 视频断了之后页面怎么走。账号重启后的断线要继续重连，不能停在黑画布上。 */
export function screenAfterClose(reason: string, retryable: boolean): 'stop' | 'retry' | 'shots' {
  if (reason === 'forbidden_inject' || reason === 'channel_no_stream') return 'stop'
  if (reason === 'stream_open_failed' || reason === 'transport' || reason === 'normal' || reason === 'client_too_slow' || reason === 'focus_taken') return 'retry'
  if (!retryable) return 'shots'
  return 'retry'
}

export interface StreamHooks {
  onHeader(h: StreamHeader): void
  onStats(s: Partial<StreamStats>): void
  onFrame(frame: VideoFrame): void
  onFatal(reason: string): void
  /** 连接关闭:按 `STREAM_CLOSE_CODES` 分诊后交给页面(不重连、不降级的判断在页面) */
  onClosed?(info: StreamClosed): void
  onInputStatus?(accepted: boolean, reason?: 'device_rejected'): void
  /** 降到第三档:流已关,页面改走 #33 截图轮询 + #35 REST 注入 */
  onStatic?(reason: string): void
}

/** 兼容旧调用:本机 WebCodecs 能不能解这路 H.264(不区分软硬) */
export async function hardwareSupported(codec = PROBE_CODEC): Promise<boolean> {
  return (await probeDecodePath(codec)) !== 'static'
}

/**
 * 启动探测(01 §2.7.4 降级 1):
 * 没有 `VideoDecoder` ⇒ 软解也没有 ⇒ 直接静态预览;
 * `prefer-hardware` 支持 ⇒ 硬解;只有 `prefer-software` 支持 ⇒ 软解;都不支持 ⇒ 静态预览。
 */
export async function probeDecodePath(codec = PROBE_CODEC): Promise<DecodePath> {
  const VD = (globalThis as { VideoDecoder?: typeof VideoDecoder }).VideoDecoder
  if (!VD || typeof VD.isConfigSupported !== 'function') return 'static'
  const ok = async (hardwareAcceleration: HardwareAcceleration): Promise<boolean> => {
    try {
      return !!(await VD.isConfigSupported({ codec, optimizeForLatency: true, hardwareAcceleration })).supported
    } catch {
      return false
    }
  }
  if (await ok('prefer-hardware')) return 'hardware'
  if (await ok('prefer-software')) return 'software'
  return 'static'
}
