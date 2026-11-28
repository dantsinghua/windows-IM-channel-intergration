<script setup lang="ts">
/**
 * `P-ACCT-NEW` 新增账号向导(01 §2.7.3.1~§2.7.3.3)。
 * 企点:资源预检→起名→机型档案→账号密码→创建与登录→完成
 * QQ  :资源预检→起名→扫码→完成
 * 微信:检查模块与槽位→版本匹配→(重装引导)→发起→讲述人仪式→首次登录→取钥三段→完成
 *
 * 🔴 密码提交即清表单;未保存密码仅在本次首次流程的局部变量中有界暂留(R6-78)。
 * 🔴 取钥是实测三段固定顺序(R-05):起 hook → 先开图片取 img_key → 再退出重登取 data_key。
 */
import { accountsApi } from '@/api/client'
import { acctNew as T } from '@/testids'
import { ACCOUNT_STATES, CHANNELS, CHANNEL_TEXT } from '@/i18n/zh-CN/codes'
import PromptCard from '@/components/PromptCard.vue'
import WechatWizardSteps from './WechatWizardSteps.vue'
import { wizardState, useWizardNavigation } from './wizardState'
import { useAccountCreation } from './accountCreation'
import { useWechatSetup } from './wechatSetup'

const state = wizardState()
const {
  completion, resources, session, AccountScreen, screenOpen, channel, step, busy, createdId,
  rejectInfo, stalled, startError, passwordBusy, restoreError, cancelError,
  cancelling, label, profileMode, profileKey, profiles, acctName, secret, showSecret, remember,
  passwordModal, modalSecret, steps, account, prompt, stateCode, canAddHere, labelDup,
  labelInvalid, formLastStep, canNavigateForm, nextDisabled,
} = state
let stallTimer: ReturnType<typeof setTimeout> | null = null
let flowActive = true
let pageMounted = true
let createPending = false
let cancelRequested = false
let startAccepted = false
// 仅本页首次创建使用,不进入响应式状态、路由或持久存储。
let firstSecret = ''
let secretDeadline = 0
let secretVersion = 0
let passwordAttempts = 0
let secretTimer: ReturnType<typeof setTimeout> | null = null
let passwordRetryTimer: ReturnType<typeof setTimeout> | null = null

const active = () => flowActive
const wechat = useWechatSetup(state, { active, go, armStallTimer })
const { preload, loadWxStatus } = wechat
const { restorePendingFlow, cancelWizard, create, openPasswordModal, closePasswordModal, submitFirstSecret, submitPassword,
  refreshQr, retryStart, deleteAndBack } = useAccountCreation(state, {
  active, mounted: () => pageMounted, cancelling: () => cancelRequested,
  creating(pending) { createPending = pending },
  requestCancellation() { cancelRequested = true },
  pendingCancellation() {
    leaveFlow()
    return !createdId.value && createPending
  },
  resetStart() { startAccepted = false; clearFirstSecret(); passwordAttempts = 0 },
  starting() { startAccepted = false },
  started() { startAccepted = true; void submitFirstSecret() },
  firstLoginReady: () => startAccepted && !!firstSecret && !passwordRetryTimer,
  passwordExpired: () => Date.now() >= secretDeadline,
  passwordVersion: () => secretVersion,
  loginWithFirstPassword(id) {
    passwordAttempts++
    return accountsApi.login(id, { secret: firstSecret, remember: false })
  },
  retryFirstPassword() {
    if (passwordAttempts >= 3 || Date.now() + 300 >= secretDeadline) return false
    passwordRetryTimer = setTimeout(() => {
      passwordRetryTimer = null
      void submitFirstSecret()
    }, 300)
    return true
  },
  preparePassword, clearFirstSecret, go, armStallTimer,
})

function clearFirstSecret(): void {
  firstSecret = ''
  secretDeadline = 0
  secretVersion++
  passwordBusy.value = false
  if (secretTimer) clearTimeout(secretTimer)
  if (passwordRetryTimer) clearTimeout(passwordRetryTimer)
  secretTimer = null
  passwordRetryTimer = null
}

function leaveFlow(): void {
  flowActive = false
  clearFirstSecret()
  secret.value = ''
  modalSecret.value = ''
  passwordModal.value = false
  if (stallTimer) clearTimeout(stallTimer)
}

function go(path: string): void { state.navigate(path, leaveFlow) }

function armStallTimer(): void {
  if (stallTimer) clearTimeout(stallTimer)
  stalled.value = false
  // 超过 10 分钟无状态变化 → 提示「进度停滞,可去环境页看日志」
  stallTimer = setTimeout(() => { stalled.value = true }, 10 * 60 * 1000)
}

function preparePassword(value: string, expired: () => void): void {
  if (!value) return
  firstSecret = value
  secretDeadline = Date.now() + 5 * 60 * 1000
  secretTimer = setTimeout(expired, 5 * 60 * 1000)
}

const { nextFormStep, pickChannel } = useWizardNavigation(state, {
  active, armStallTimer, clearFirstSecret, submitFirstSecret, loadWxStatus, restorePendingFlow, preload,
  clearStallTimer() {
    if (!stallTimer) return
    clearTimeout(stallTimer)
    stallTimer = null
    stalled.value = false
  },
  unmount() { pageMounted = false; leaveFlow() },
})
</script>

<template>
  <div class="qt-page qt-stack account-wizard">
    <header class="qt-page-heading"><div><div class="qt-eyebrow">CONNECT AN ACCOUNT</div><h1>{{ channel ? `连接${CHANNEL_TEXT[channel]}账号` : '把新的账号，带入机器人采集终端' }}</h1><p>按步骤完成准备与登录，进度会随真实账号状态更新。</p></div><span class="wizard-security">凭据受控 · 账号独立</span></header>
    <section v-if="cancelError" class="qt-card box">
      <p>账号 {{ createdId }} 的进度已保留,可重试取消或刷新恢复。</p>
    </section>
    <section v-if="restoreError" class="qt-card box">
      <p>上次的创建进度还没读回来。</p>
      <a-button :loading="busy" :data-testid="T.retry" @click="restorePendingFlow">重新读取账号进度</a-button>
    </section>
    <!-- 入口:选分支 -->
    <section v-if="!channel" class="qt-card box">
      <div class="qt-section-title">选择要连接的通道</div>
      <div class="chcards">
        <div
          v-for="ch in CHANNELS"
          :key="ch"
          class="qt-glass chcard"
          role="button"
          tabindex="0"
          :data-testid="T.channel(ch)"
          @click="pickChannel(ch)"
          @keydown.enter="pickChannel(ch)"
          @keydown.space.prevent="pickChannel(ch)"
        >
          <span class="channel-icon">{{ ch === 'qidian' ? '企' : ch === 'wechat' ? '微' : 'Q' }}</span>
          <div class="qt-section-title">{{ CHANNEL_TEXT[ch] }}</div>
          <p class="qt-small qt-muted">
            {{ ch === 'qidian' ? '账密登录(短信/滑块在画面里过)' : ch === 'qq' ? '扫码登录(qq_data 免扫)' : '微信 PC 扫码 + 三段取钥' }}
          </p>
          <span class="channel-enter">开始连接 ↗</span>
        </div>
      </div>
    </section>

    <template v-else>
      <a-steps class="wizard-steps qt-glass" :current="step" size="small" :data-testid="T.steps">
        <a-step v-for="s in steps" :key="s" :title="s" />
      </a-steps>

      <!-- ① 资源预检(企点/QQ) -->
      <section v-if="channel !== 'wechat' && step === 0" class="qt-card box" :data-testid="T.resCard">
        <div class="qt-section-title">资源预检</div>
        <p>
          WSL 池剩余 {{ ((resources.pool?.pools.wsl.free_mb ?? 0) / 1024).toFixed(1) }} GB ·
          单账号预算 {{ ((resources.pool?.quota_mb?.[channel] ?? 0) / 1024).toFixed(1) }} GB ·
          还能开 <b>{{ canAddHere }}</b> 个
        </p>
        <div v-if="canAddHere === 0 || rejectInfo" class="reject" :data-testid="T.resReject">
          <p class="qt-danger">{{ rejectInfo?.message ?? '当前资源不足,无法新增' }}</p>
          <ul v-if="rejectInfo?.alternatives?.length">
            <li v-for="(alt, i) in rejectInfo.alternatives" :key="i">{{ String(alt) }}</li>
          </ul>
          <div class="qt-row">
            <a-button :data-testid="T.resAltQq" @click="pickChannel('qq')">改为新增 QQ</a-button>
            <a-button :data-testid="T.resAltGoacct" @click="go('/acct')">去账号页停用</a-button>
            <a-button :loading="cancelling" :data-testid="T.cancel" @click="cancelWizard">取消</a-button>
          </div>
        </div>
      </section>

      <!-- ② 起名 -->
      <section v-if="channel !== 'wechat' && step === 1" class="qt-card box">
        <div class="qt-section-title">起名</div>
        <a-input
          v-model:value="label"
          :data-testid="T.label"
          placeholder="例:张三-固收(≤ 20 字,需唯一)"
          :status="labelInvalid && label ? 'error' : undefined"
          :maxlength="20"
        />
        <p v-if="labelDup" class="qt-danger qt-small">该标签已被占用</p>
      </section>

      <!-- ③ 机型档案(企点) -->
      <section v-if="channel === 'qidian' && step === 2" class="qt-card box">
        <div class="qt-section-title">机型档案</div>
        <a-radio-group v-model:value="profileMode">
          <a-radio value="random" :data-testid="T.profileRandom">随机分配(推荐)</a-radio>
          <a-radio value="pick">从档案库选</a-radio>
        </a-radio-group>
        <a-select
          v-if="profileMode === 'pick'"
          v-model:value="profileKey"
          class="pick"
          :data-testid="T.profilePick"
          :options="profiles.map((p) => ({ value: p.profile_key, label: `${p.brand} ${p.model}` }))"
          placeholder="选择机型"
        />
        <p class="qt-small qt-warn">一经生成永不改变。</p>
        <p v-if="!profiles.length && profileMode === 'pick'" class="qt-small qt-muted">档案库拉取失败,只保留「随机」。</p>
      </section>

      <!-- ④ 账号密码(企点) -->
      <section v-if="channel === 'qidian' && step === 3" class="qt-card box">
        <div class="qt-section-title">账号密码</div>
        <a-input v-model:value="acctName" :data-testid="T.account" placeholder="企点账号" autocomplete="off" />
        <div class="qt-row pwrow">
          <a-input
            v-model:value="secret"
            class="qt-grow"
            :data-testid="T.secret"
            :type="showSecret ? 'text' : 'password'"
            placeholder="密码"
            autocomplete="new-password"
          />
          <a-button :data-testid="T.secretEye" @click="showSecret = !showSecret">{{ showSecret ? '隐藏' : '显示' }}</a-button>
        </div>
        <a-checkbox
          v-model:checked="remember"
          :data-testid="T.remember"
          :disabled="!session.winagentOnline"
        >保存到保险库(WinAgent,DPAPI)</a-checkbox>
        <p class="qt-small qt-muted">
          {{ session.winagentOnline ? '不保存则每次启动需手输。' : 'WinAgent 未运行,保险库暂不可用。' }}
        </p>
        <a-button type="primary" :loading="busy" :disabled="labelInvalid" :data-testid="T.create" @click="create">创建并登录</a-button>
      </section>

      <!-- QQ ③ 扫码 -->
      <section v-if="channel === 'qq' && step === 1" class="qt-card box">
        <a-button type="primary" :loading="busy" :disabled="labelInvalid" :data-testid="T.create" @click="create">创建并取二维码</a-button>
      </section>

      <!-- 企点 ⑤ 创建与登录 -->
      <section v-if="account && ((channel === 'qq' && step === 2) || (channel === 'qidian' && step === 4))" :key="channel" class="qt-card box">
        <div class="qt-section-title">{{ channel === 'qq' ? '扫码登录' : '创建与登录' }}</div>
        <p :data-testid="T.progress" role="status">当前阶段:{{ ACCOUNT_STATES[account.state].zh }} ({{ account.state }})</p>
        <p v-if="account.state_reason" class="qt-muted">{{ account.state_reason }}</p>
        <template v-if="channel === 'qq'">
          <PromptCard
            :prompt="prompt"
            :state-code="stateCode"
            :testid="T.promptCard"
            :qr-testid="T.qrImg"
            :expire-testid="T.qrExpire"
          />
          <div class="qt-row">
            <a-button :data-testid="T.qrRefresh" @click="refreshQr">刷新二维码</a-button>
          </div>
        </template>
        <template v-else>
          <PromptCard :prompt="prompt" :state-code="stateCode" :testid="T.promptCard">
            <div class="qt-row">
              <a-button
                v-if="['WAIT_SMS', 'WAIT_CAPTCHA', 'WAIT_DEVICE_CONFIRM'].includes(stateCode)"
                type="primary"
                :data-testid="T.gotoScreen"
                @click="screenOpen = true"
              >去画面</a-button>
            </div>
          </PromptCard>
          <div v-if="screenOpen && createdId" class="qt-card inner">
            <a-button @click="screenOpen = false">收起画面</a-button>
            <AccountScreen :key="createdId" embedded :account-id="createdId" />
          </div>
          <a-button
            v-if="account.state === 'login_required' && stateCode === 'WAIT_PASSWORD'"
            type="primary"
            :disabled="busy || passwordBusy"
            @click="openPasswordModal"
          >输入密码登录</a-button>
        </template>
        <div v-if="startError || ['created', 'stopped', 'error'].includes(account.state)" class="qt-row">
          <a-button :loading="busy" :data-testid="T.retry" @click="retryStart">重试启动</a-button>
          <a-button danger :disabled="busy" :data-testid="T.deleteBack" @click="deleteAndBack">删除并返回</a-button>
        </div>
        <p v-if="stalled" class="qt-warn" :data-testid="T.stalled">进度停滞,可去环境页看日志</p>
      </section>

      <WechatWizardSteps v-if="channel === 'wechat'" :panel="wechat" />

      <!-- 完成 -->
      <section v-if="completion" class="qt-card box">
        <div class="qt-section-title">完成</div>
        <div :data-testid="T.doneSummary" class="qt-col">
          <div v-for="(row, index) in completion.details" :key="index" v-bind="row.css ? { class: row.css } : {}">{{ row.text }}</div>
        </div>
        <p v-if="completion.mismatch" class="qt-warn" :data-testid="T.wxMismatchHint">{{ completion.mismatch }}</p>
        <div class="qt-row">
          <a-button type="primary" @click="go(`/acct/${createdId}`)">进入机器人采集终端</a-button>
          <a-button :data-testid="T.doneGolist" @click="go('/acct')">返回列表</a-button>
        </div>
      </section>

      <footer class="qt-row wizard-footer">
        <a-button :loading="cancelling" :data-testid="T.cancel" @click="cancelWizard">取消</a-button>
        <span class="qt-grow" />
        <a-button v-if="canNavigateForm && step > 0" :data-testid="T.prev" @click="step = Math.max(0, step - 1)">上一步</a-button>
        <a-button
          v-if="canNavigateForm && step < formLastStep"
          type="primary"
          :data-testid="T.next"
          :disabled="nextDisabled"
          @click="nextFormStep"
        >下一步</a-button>
      </footer>
    </template>

    <a-modal
      v-model:open="passwordModal"
      title="输入密码登录"
      @ok="submitPassword"
      @cancel="closePasswordModal"
    >
      <div :data-testid="T.passwordModal">
        <a-input v-model:value="modalSecret" type="password" autocomplete="new-password" placeholder="密码(不回显、不入库)" />
      </div>
      <template #footer>
        <a-button @click="closePasswordModal">取消</a-button>
        <a-button type="primary" :loading="passwordBusy" :disabled="busy || !modalSecret" :data-testid="T.passwordSubmit" @click="submitPassword">登录</a-button>
      </template>
    </a-modal>
  </div>
</template>

<style scoped src="./AcctNewPage.css"></style>
