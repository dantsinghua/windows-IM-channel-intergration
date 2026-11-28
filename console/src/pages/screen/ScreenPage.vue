<script setup lang="ts">
/**
 * `P-SCREEN` 画面(01 §2.7.4):企点 WebCodecs 内嵌流 + 事件回注;QQ 与微信无画面(R6-94:微信窗口就在本机桌面)。
 * `login_required` 下画面注入照常可用(R-06),但发消息类不在画面里。
 * 降档:硬解 → 软解(thumb)→ 静态预览(每 2 s #33 截图 + #35 REST 注入);自动降、不自动升。
 */
import { screen as T, SCREEN_TOOLS } from '@/testids'
import StateDot from '@/components/StateDot.vue'
import { STATE_CODES } from '@/i18n/zh-CN/codes'
import { useScreenViewer } from './useScreenViewer'

const props = withDefaults(defineProps<{ embedded?: boolean; accountId?: string }>(), { embedded: false, accountId: '' })
const {
  router, focusId, canvas, stats, degradeMsg, streamClosed, shotUrl, shotOpen, staticSrc,
  streamable, localAccounts, focus, isWechat, loginPhase, notRunning, starting, isStatic, zoom, tool,
  startFocus, shotMeta, saveShot, selectThumb, startAccount, readOnly, takeoverAccount, inputStatus, toggleTakeover,
  onCanvasPointer, onStaticPointer, onWheel, onKey, imeOpen, imeText, imeInput, onImeKey, submitIme, closeIme,
} = useScreenViewer(props)
</script>

<template>
  <div class="screen" :class="{ embedded: props.embedded }">
    <aside v-if="!props.embedded" class="thumbs qt-glass">
      <div class="qt-eyebrow">ACCOUNT VIEWS</div>
      <div class="qt-section-title">账号画面</div>
      <div
        v-for="a in streamable"
        :key="a.id"
        class="thumb"
        :class="{ active: a.id === focusId, guide: a.state === 'login_required' }"
        :data-testid="T.thumb(a.id)"
        @click="selectThumb(a.id)"
      >
        <StateDot :state="a.state" :reason="a.state_reason" />
        <span class="qt-grow">{{ a.label || a.id }}<small class="thumb-id">{{ a.id }}</small></span>
        <span class="qt-small qt-muted">540p@5fps</span>
        <a-button
          v-if="['stopped', 'created', 'disabled'].includes(a.state)"
          size="small"
          :data-testid="T.thumbStart(a.id)"
          @click.stop="startAccount(a.id)"
        >启动</a-button>
      </div>
      <div
        v-for="a in localAccounts"
        :key="a.id"
        class="thumb qq"
        :data-testid="a.channel === 'qq' ? T.qqHint(a.id) : undefined"
        @click="router.push(`/acct/${a.id}`)"
      >
        {{ a.label || a.id }} · {{ a.channel === 'qq' ? '打开 QQ' : '微信在本机窗口直接操作' }}
      </div>
    </aside>

    <main class="focus qt-surface">
      <template v-if="focus">
        <header class="qt-row">
          <StateDot :state="focus.state" :reason="focus.state_reason" />
          <strong class="qt-grow">{{ focus.id }} {{ focus.label }}</strong>
          <span v-if="focus.state_code" class="qt-warn qt-small">
            {{ STATE_CODES[focus.state_code]?.zh ?? focus.state_code }}
          </span>
        </header>

        <!-- R-06:登录态可在画面里输验证码 / 拖滑块 -->
        <div v-if="loginPhase && !isWechat" class="banner" :data-testid="T.loginHint">
          登录中：可在画面里输入验证码或拖动滑块，完成当前账号的登录。
          ⚠️ 密码与短信码不回显、不落任何前端日志。
        </div>

        <a-skeleton v-if="starting" active />
        <a-empty v-else-if="notRunning" description="未运行">
          <a-button type="primary" @click="startAccount(focus.id)">{{ isWechat ? '登录此微信' : '启动' }}</a-button>
        </a-empty>

        <!-- R6-94:微信不提供画面 —— 窗口就在本机桌面,直接在微信里操作 -->
        <a-empty v-else-if="focus.channel === 'qq' || isWechat"
                 :description="isWechat ? '微信在本机 Windows 窗口里运行,请直接在微信中操作;收发记录在消息中心查看' : 'QQ 通过 NapCat 管理'">
          <a-button type="primary" @click="router.push(`/acct/${focus.id}`)">打开账号详情</a-button>
          <p v-if="isWechat && focus.state_code === 'SCREEN_LOCKED'" class="qt-danger">系统已锁屏,发送不可用</p>
        </a-empty>

        <!-- 企点:WebCodecs canvas + 事件回注;静态预览为第三档降级 -->
        <template v-else>
          <!--
            🔴 #34 关闭码分诊(backend-api-2 §6):4503 / 4409 / 4401 / 4400 各说各的,
            不一律「连接失败」;不可重试的一律停手,不无限重连。
            关闭码分诊 01 §5.1 已登记(4409/4410/4503/4403/4408);只读横幅两元素 01 §4 已登记(R6-72),
            下面的「不可重试」与「focus 被占用」两块横幅 01 §4 仍无元素 id(属新增设计,已转出)。
          -->
          <!-- R6-72:R 令牌只读。4403 后停流,点「重新连接(只看)」才重连,重连后仍只读 -->
          <div v-if="readOnly" class="banner" :data-testid="T.readonlyBanner">
            当前令牌只能观看,不能操作画面
            <a-button
              v-if="streamClosed?.reason === 'forbidden_inject'"
              size="small"
              :data-testid="T.readonlyReconnect"
              @click="startFocus(true)"
            >重新连接(只看)</a-button>
          </div>
          <div v-else-if="streamClosed && !streamClosed.retryable" class="banner crit">
            <strong>{{ streamClosed.text }}</strong>
            <span class="qt-small qt-muted">(关闭码 {{ streamClosed.code }} · {{ streamClosed.reason }})</span>
            <p v-if="streamClosed.reason === 'stream_backend_missing'" class="qt-small qt-muted">
              画面流执行体本期未装配,已停止重连。截图与事件回注同样不可用,请改用消息页操作。
            </p>
            <p v-else-if="streamClosed.reason === 'unauthorized'" class="qt-small qt-muted">
              请用顶部横幅的「重新取令牌」恢复,再回到本页。
            </p>
          </div>
          <div v-else-if="streamClosed && streamClosed.reason === 'focus_taken'" class="banner">
            {{ streamClosed.text }}
            <a-button size="small" @click="startFocus(true)">再试一次</a-button>
          </div>

          <!-- 第三档:静态预览(#33 每 2 s 一帧),点击/拖动松手时经 #35 REST 注入 -->
          <template v-if="isStatic">
            <img
              v-if="staticSrc"
              class="wxpreview static-preview"
            :class="{ readonly: readOnly }"
              :src="staticSrc"
              alt="静态预览"
              tabindex="0"
              draggable="false"
              :style="{ width: zoom + '%' }"
              @pointerdown="(e) => onStaticPointer(e, 'down')"
              @pointermove="(e) => onStaticPointer(e, 'move')"
              @pointerup="(e) => onStaticPointer(e, 'up')"
              @pointercancel="(e) => onStaticPointer(e, 'cancel')"
              @keydown="onKey"
            />
            <p v-else class="qt-small qt-muted">静态预览:正在取第一张截图…</p>
          </template>
          <canvas
            v-else
            ref="canvas"
            class="canvas"
            :class="{ readonly: readOnly }"
            tabindex="0"
            :data-testid="T.canvas"
            :style="{ width: zoom + '%' }"
            @pointerdown="(e) => onCanvasPointer(e, 'down')"
            @pointermove="(e) => onCanvasPointer(e, 'move')"
            @pointerup="(e) => onCanvasPointer(e, 'up')"
            @pointercancel="(e) => onCanvasPointer(e, 'cancel')"
            @lostpointercapture="(e) => onCanvasPointer(e, 'cancel')"
            @keydown="onKey"
            @wheel.prevent="onWheel"
          />
          <!-- 键盘输入:可打印字符攒在这里,回车整段发 text;控制键仍在画面上直接发 key -->
          <div v-if="imeOpen" class="qt-row ime">
            <input
              ref="imeInput"
              v-model="imeText"
              class="ime-input"
              :type="loginPhase ? 'password' : 'text'"
              autocomplete="off"
              spellcheck="false"
              placeholder="输入文字,回车发送到画面;Esc 取消"
              @keydown="onImeKey"
            />
            <a-button size="small" type="primary" @click="submitIme">发送</a-button>
            <a-button size="small" @click="closeIme">取消</a-button>
          </div>
          <div class="qt-row tools">
            <a-button v-if="focus?.channel === 'qidian' && !readOnly" size="small"
                      :aria-pressed="!!takeoverAccount" @click="toggleTakeover">
              {{ takeoverAccount ? '取消接管请求' : '人工接管' }}
            </a-button>
            <span v-if="inputStatus" role="status">{{ inputStatus }}</span>
            <a-button
              v-for="t in SCREEN_TOOLS"
              :key="t"
              size="small"
              :disabled="readOnly && t !== 'shot'"
              :data-testid="T.tool(t)"
              @click="tool(t)"
            >
              {{ ({ back: '返回', home: '主页', shot: '截图', keyboard: '键盘输入' } as Record<string, string>)[t] }}
            </a-button>
            <span v-if="degradeMsg" class="tag" :data-testid="T.degradeTag">{{ degradeMsg }}</span>
          </div>
          <div class="qt-row status qt-small qt-muted">
            <span :data-testid="T.statusDecoder">
              解码 {{ stats.decoder === 'hardware' ? '硬解' : stats.decoder === 'software' ? '软解' : '静态预览' }}
              {{ stats.codec }}
            </span>
            <span :data-testid="T.statusFps">{{ stats.fps }} fps</span>
            <span :data-testid="T.statusLatency">延迟 {{ stats.latencyMs == null ? '—' : `${stats.latencyMs} ms` }}</span>
            <span :data-testid="T.statusStreamDot" class="dot"
                  :style="{ background: stats.connected ? 'var(--qt-state-running)' : 'var(--qt-state-stopped)' }" />
            <label class="zoom">缩放
              <input type="range" min="40" max="160" v-model.number="zoom" />
              {{ zoom }}%
            </label>
          </div>
        </template>
      </template>
      <a-empty v-else description="没有可显示画面的账号" />
    </main>

    <a-modal v-model:open="shotOpen" title="截图" :footer="null" :data-testid="T.shotPreview">
      <img v-if="shotUrl" :src="shotUrl" class="shot" alt="截图" />
      <!-- 二进制响应的 media_id / sha256 只在响应头里(非 JSON 响应不带 trace_id 字段) -->
      <p v-if="shotMeta.sha256" class="qt-small qt-muted qt-mono">
        media_id {{ shotMeta.mediaId ?? '—' }} · sha256 {{ shotMeta.sha256.slice(0, 16) }}…
      </p>
      <a-button type="primary" :data-testid="T.shotSave" @click="saveShot">保存</a-button>
    </a-modal>
  </div>
</template>

<style scoped>
.screen { display: flex; min-height: 540px; height: 100%; gap: 20px; padding: 24px; }
.screen.embedded { padding: 0; min-height: 460px; }
.thumbs { width: 250px; flex: 0 0 auto; padding: 22px 16px; border: 1px solid var(--qt-border); border-radius: 24px; overflow: auto; }
.thumb { display: flex; align-items: center; gap: var(--qt-space-2); padding: 14px 12px; margin-top: 10px; cursor: pointer; border: 1px solid transparent; border-radius: 16px; }
.thumb-id { display: block; font-size: 11px; color: var(--qt-text-secondary); margin-top: 3px; }
.thumb:hover { background: var(--qt-bg-elevated); }
.thumb.active { background: var(--qt-bg-elevated); border: 1px solid var(--qt-primary); }
.thumb.guide { box-shadow: 0 0 0 2px var(--qt-state-login_required) inset; }
.thumb.qq { color: var(--qt-text-disabled); }
.focus { flex: 1 1 auto; min-width: 0; padding: 24px; overflow: auto; border: 1px solid var(--qt-border); border-radius: 24px; background: rgba(255,255,255,.82); }
.focus > header { padding-bottom: 18px; }
.embedded .focus { border: 0; background: transparent; padding: 12px 0 0; }
.banner { background: #FFFBE6; color: var(--qt-sev-warn); padding: 6px var(--qt-space-3); margin: var(--qt-space-2) 0; }
.banner.crit { background: #FFF1F0; color: var(--qt-sev-crit); }
.canvas, .wxpreview {
  width: 100%; max-width: 720px; max-height: 70vh; object-fit: contain;
  background: #211a2c; display: block; outline: none; cursor: pointer; margin: 18px auto; border-radius: 16px; box-shadow: 0 18px 44px rgba(56,35,82,.15);
}
/* 触屏/笔:不让浏览器把拖动当成页面滚动或缩放吞掉 */
.canvas, .static-preview { touch-action: none; user-select: none; }
.canvas.readonly, .static-preview.readonly { cursor: default; }
.ime { margin-top: var(--qt-space-2); gap: var(--qt-space-2); }
.ime-input { flex: 1 1 auto; max-width: 480px; padding: 2px 8px; border: 1px solid var(--qt-border); border-radius: var(--qt-radius-sm); }
.zoom { display: inline-flex; align-items: center; gap: 6px; }
.tools { margin-top: var(--qt-space-2); flex-wrap: wrap; }
.status { margin-top: var(--qt-space-2); gap: var(--qt-space-3); flex-wrap: wrap; padding: 10px 0; }
.dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
.tag { color: var(--qt-sev-warn); border: 1px solid var(--qt-sev-warn); border-radius: 8px; padding: 0 6px; font-size: var(--qt-font-xs); }
.shot { max-width: 100%; margin-bottom: var(--qt-space-3); }
@media (max-width: 900px) { .screen { flex-direction: column; padding: 16px; } .thumbs { width: auto; } .focus { padding: 16px; } }
</style>
