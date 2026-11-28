import type { MessageQuery } from '../client'
import { post } from './post'
import { request, requestList, requestEnvelope } from '../http'
import { type SystemVersion, type SystemHealth, type SystemEnv, type ProbeRow, type ObservedProbeRow, type SampleRow, type AdoptProbeResult, type SelftestRun, type SelftestRow, type PublicEndpoint, selftestRows, type AuditRow } from '../types'

/* ───────────────── 系统 / 环境(一律经 Agent,C-32) ───────────────── */
export const systemApi = {
  /**
   * #73。总控裁决①:`agent` 的形状**以后端现实现为准** = `{version}`(不是裸字符串);
   * `kernel/wsl/docker` 后端当前可能恒 `null` —— 页面按「未知」渲染,不写死。
   */
  version: () => request<SystemVersion>('/system/version'),
  /**
   * #72。🔴 **两种形态(免鉴权摘要、带令牌全量)都不带 `trace_id`,这是规格口径**
   * (总控 2026-09-21 确认;02 §3.4 通用段 R6-62 (b) 的例外①)——
   * 前端**不要**据此报错或告警,也不要把它当成「后端漏注入」。
   * 需要 trace 时用客户端回落的本地 ULID(`http.ts` 的 `recordTrace`)。
   */
  health: () => request<SystemHealth>('/system/health'),
  env: () => request<SystemEnv>('/system/env'),
  /**
   * #86 合规告知文案与版本(免鉴权 loopback)。
   * 真后端顺带回了 `ack_ms/acked_at/acked_version` —— 「这一版勾过没有」就从这里读,
   * 不必再去猜(#88 的 group 枚举里没有 compliance 组)。
   */
  notice: () => request<{
    notice_version: string
    text: string
    ack_ms?: number | null
    acked_at?: string | null
    acked_version?: string | null
  }>('/system/notice'),
  /** #87 勾选合规告知 → 写 `settings compliance.ack_ms / compliance.notice_version` */
  noticeAck: (noticeVersion: string) =>
    post<{ ok: boolean }>('/system/notice/ack', { notice_version: noticeVersion }),
  /** #76 `?kind=result`(缺省):探测结论 */
  probes: (kind?: 'result' | 'observed') =>
    requestList<ProbeRow>('/system/probes', { query: kind ? { kind } : undefined }),
  /**
   * #76 `?kind=observed`:实测采样候选。
   * 🔴 R6-58 (dc) 出参**两键** `{data, targets}` —— `targets` 是当前正式探测目标,
   * 行里带 `id` 与 `in_config`;丢掉 `targets` 就做不出 01 §2.7.9「默认只勾新增项」。
   */
  observedProbes: () =>
    requestEnvelope<ObservedProbeRow[]>('/system/probes', { query: { kind: 'observed' } })
      .then((env) => ({
        items: (env.data as ObservedProbeRow[]) ?? [],
        targets: (env.targets as string[]) ?? [],
      })),
  probe: (targets?: string[]) =>
    post<{ run_id: string; results: ProbeRow[] }>('/system/probe', { targets, trigger: 'manual' }),
  /** C-1 实测采样 */
  probeSample: (durationS = 30) =>
    post<{ sampled_at: string; rows: SampleRow[] }>('/system/probe', { mode: 'sample', duration_s: durationS }),
  /**
   * #76b 把采样行采纳为正式探测目标(经 Agent 转 WinAgent,控制台不直调 /wa/v1/probes)。
   * 🔴 R6-58 (z)/(db):`observed_ids` 是**采纳后的全集、不是增量** —— 不在集合里的已采纳行会被取消采纳,
   * `[]` 合法 = 清空全部采纳;传 `targets` 一律 `400 use_observed_ids`。
   */
  adoptProbeTargets: (observedIds: number[]) =>
    request<AdoptProbeResult>('/settings/probe', {
      method: 'PUT', body: { observed_ids: observedIds },
    }),
  /** #78 起一轮自检 → `202 {run_id}` */
  selftestRun: () => post<{ run_id: string }>('/system/selftest'),
  /**
   * #79b `GET /system/selftest[?run_id=]` —— 不带 `run_id` 取**最近一轮**。
   * 🔴 从没跑过时后端回 `{ok:true, data:null, run_id:null}`(不是 404):
   * 页面要显示「暂无」,不能弹红。
   */
  selftestResult: (runId?: string) =>
    requestEnvelope<SelftestRun | SelftestRow[] | null>('/system/selftest', {
      query: runId ? { run_id: runId } : undefined,
    }).then((env) => ({
      // #79 的 data 是**一轮的对象**(`{redroid_boot_ms, napcat_ok, winagent_ok, probes}`);
      // 01 §4 的自检表要行 ⇒ 在 selftestRows 里派生。没检查到的项不标成正常。
      items: selftestRows(env.data as SelftestRun | SelftestRow[] | null),
      run: (Array.isArray(env.data) ? null : (env.data as SelftestRun | null)) ?? null,
      runId: (env.run_id as string | null) ?? null,
    })),
  diagnostics: (withScreenshots: boolean) =>
    post<{ job_id: string }>('/system/diagnostics', { with_screenshots: withScreenshots }),
  /**
   * #85 写 docker 代理。真后端在有账号在跑时回 `{pending:true, reason:'accounts_running', running:[…]}`
   * (不立刻应用),两种出参都要接住。
   */
  dockerProxy: (enable: boolean) =>
    post<{
      applied?: boolean
      proxy?: string | null
      pending?: boolean
      reason?: string | null
      running?: string[]
    }>('/system/docker-proxy', { enable }),
  /** C-03:Agent 自 drain 后调 WinAgent;基线 §11-6 绝不自动 */
  wslRestart: () =>
    post<{ ok: boolean }>('/system/wsl-restart', { mode: 'shutdown', confirm: true }),
  publicEndpoint: (refresh = false) =>
    request<PublicEndpoint>('/system/public-endpoint', { query: refresh ? { refresh: true } : undefined }),
  /**
   * #82 排空(升级前用)。🔴 **之后整个控制台的写操作都会 `503` `reason=draining`** —— 这是预期,
   * 提示语要写「正在为升级排空」而不是「后端故障」;**后端没有逆操作端点**(交接 §7-3),
   * 恢复受理只能重启 Agent。界面必须在按下前把这句话说清楚。
   */
  drain: (timeoutS = 30) =>
    post<{
      drained: boolean
      inflight: number
      inflight_before: number
      waited_s: number
      stopped_accounts: string[]
    }>('/system/drain', { timeout_s: timeoutS }),
  /** #83 优雅停机:须 `confirm:true`,缺则 400。回 `202` 之后控制台会断开 */
  shutdown: () =>
    post<{ accepted?: boolean; stopping?: boolean }>('/system/shutdown', { confirm: true }),
}

/* ───────────────── 审计 ───────────────── */
export const auditApi = {
  /**
   * #95。🔴 服务端**只认** `kind|actor|account_id|action|since|until|limit|cursor|fmt`
   * (02 #95 参数列)。未知参数会被静默忽略 —— 把 `op`/`code`/`trace_id` 当查询串发出去,
   * 筛选器会「假装生效」。这三项改在客户端本地过滤,见 `stores/audit.ts`。
   */
  list: (q: Pick<MessageQuery, 'account_id' | 'since' | 'until' | 'limit' | 'cursor'> & {
    kind?: 'command' | 'api' | 'system' | 'stream_input'
    action?: string
    actor?: string
  }) => requestList<AuditRow>('/audit', { query: q as Record<string, unknown> }),
}
