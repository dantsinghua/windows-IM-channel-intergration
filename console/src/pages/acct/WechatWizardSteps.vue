<script lang="ts">
import { defineComponent, type PropType } from 'vue'
import { acctNew as T } from '@/testids'
import { WECHAT_ACTION, WECHAT_MATCH } from '@/i18n/zh-CN/codes'
import PromptCard from '@/components/PromptCard.vue'
import type { useWechatSetup } from './wechatSetup'

export default defineComponent({
  components: { PromptCard },
  props: { panel: { type: Object as PropType<ReturnType<typeof useWechatSetup>>, required: true } },
  setup({ panel }) { return { ...panel, T, WECHAT_ACTION, WECHAT_MATCH } },
})
</script>

<template>
  <!-- 微信 ① 检查模块与槽位 -->
  <section v-if="step === 0" class="qt-card box">
    <div class="qt-section-title">检查模块与槽位</div>
    <div :data-testid="T.wxModuleStatus" class="qt-col">
      <div>微信模块:{{ wxModuleLabel }}</div>
      <div>用户会话代理:{{ session.userAgentOnline == null ? '无法确认' : session.userAgentOnline ? '在线' : '不在线' }}</div>
      <div>槽位:holder {{ resources.slots?.holder || '—' }} · pending {{ resources.slots?.pending || '—' }}</div>
    </div>
    <a-popconfirm v-if="wxModuleState === 'disabled'" title="启用本机微信模块，以便继续添加微信账号？" @confirm="enableWechatModule">
      <a-button :data-testid="T.wxEnableModule" :loading="busy" :disabled="busy || !session.winagentOnline">启用微信模块</a-button>
    </a-popconfirm>
    <p v-if="!session.winagentOnline" class="qt-warn" :data-testid="T.wxUserAgentHint">WinAgent 服务未运行:微信由 Windows 侧 WinAgent 承载,需先安装并启动 WinAgent 服务与会话代理,才能启用微信模块。</p>
    <p v-else-if="session.userAgentOnline == null" class="qt-warn" :data-testid="T.wxUserAgentHint">无法确认会话代理状态，请检查 WinAgent 认证和健康接口。</p>
    <p v-else-if="session.userAgentOnline === false" class="qt-warn" :data-testid="T.wxUserAgentHint">请先登录 Windows 桌面，并确认用户会话代理已启动。</p>
    <p v-if="wxStatusError" role="status" class="qt-warn">{{ wxStatusError }}</p>
    <a-button v-if="wxModuleState === 'unknown'" aria-label="重新检查微信模块" :disabled="busy" @click="loadWxStatus">重新检查模块状态</a-button>
    <p v-if="resources.hasPending" class="qt-danger">另一次切换正在进行,不能继续。</p>
    <p v-else-if="holderBusy" class="qt-warn" :data-testid="T.wxHolderHint">
      当前 {{ resources.slots?.holder }} 在线,新增会先登出它;历史档案保留。
    </p>
  </section>

  <!-- 微信 ② 版本匹配 -->
  <section v-if="step === 1" class="qt-card box">
    <div class="qt-section-title">版本匹配</div>
    <div class="qt-card inner" :data-testid="T.wxMatch">
      <div>检测到的版本:{{ wxDetected?.version ?? wxVersionMatch?.current_version ?? (wxDetected?.installed === false ? '未安装' : '—') }}</div>
      <div>结论:<b>{{ WECHAT_MATCH[wxMatch] ?? wxMatch ?? '—' }}</b></div>
      <div>处理:{{ WECHAT_ACTION[wxAction] ?? wxAction ?? '—' }}</div>
      <div class="qt-small qt-muted">随包版本 {{ wxVersionMatch?.bundled_version ?? '—' }}</div>
    </div>
    <div v-if="wxMatch === 'MULTIPLE_INSTALLS'" class="qt-col">
      <a-radio-group v-model:value="wxPickIndex">
        <a-radio
          v-for="(ins, i) in wxInstalls"
          :key="ins.path"
          :value="i"
          :data-testid="T.wxInstallPick(i)"
        >{{ ins.path }}({{ ins.version }})</a-radio>
      </a-radio-group>
    </div>
    <a-button
      v-if="['UNSUPPORTED_NEWER', 'UNSUPPORTED_OLDER', 'NOT_INSTALLED'].includes(wxMatch)"
      type="primary"
      :data-testid="T.wxReinstallEnter"
      @click="step = 1.5"
    >用随包版本重装</a-button>
  </section>

  <!-- 微信 ②b 重装引导 -->
  <section v-if="step === 1.5" class="qt-card box">
    <div class="qt-section-title">重装引导</div>
    <div class="qt-col">
      <a-checkbox v-model:checked="wxReinstallCk.backup" :data-testid="T.wxReinstallCk('backup')">我已备份聊天数据</a-checkbox>
      <a-checkbox v-model:checked="wxReinstallCk.autoupdate" :data-testid="T.wxReinstallCk('autoupdate')">我已关闭微信自动更新</a-checkbox>
      <a-checkbox v-model:checked="wxReinstallCk.confirm" :data-testid="T.wxReinstallCk('confirm')">我确认重装</a-checkbox>
    </div>
    <a-button
      type="primary"
      danger
      :loading="busy"
      :disabled="!(wxReinstallCk.backup && wxReinstallCk.autoupdate && wxReinstallCk.confirm)"
      :data-testid="T.wxReinstallRun"
      @click="reinstall"
    >开始重装</a-button>
  </section>

  <!-- 微信 ③ 发起 -->
  <section v-if="step === 2" class="qt-card box">
    <div class="qt-section-title">发起</div>
    <p v-if="holderBusy">
      将登出当前 {{ resources.slots?.holder }},其消息采集会停止;队列里已受理的写指令跑完(≤60s)后登出;运行中的工作流会挂起。
    </p>
    <a-button type="primary" danger :loading="busy" :data-testid="T.wxSwitchConfirm" @click="startWechatFlow">
      确认发起
    </a-button>
  </section>

  <!-- 微信 ④ 讲述人仪式 -->
  <section v-if="step === 3" class="qt-card box">
    <div class="qt-section-title">{{ ['WAIT_NARRATOR', 'WAIT_UI_TREE'].includes(stateCode) ? '检查微信窗口' : '正在启动微信登录' }}</div>
    <p>正在由本地服务确认微信进程和取钥环境。微信已打开时保持窗口可用；后续步骤以服务返回的进度为准。</p>
    <PromptCard :prompt="prompt" :state-code="stateCode" :testid="T.promptCard" :timer-testid="T.wxNarratorTimer" />
    <div class="qt-row">
      <a-button type="primary" :loading="wxNarratorChecking" :data-testid="T.wxNarratorOpen" @click="checkNarrator">刷新登录进度</a-button>
      <a-button v-if="stateCode === 'WAIT_UI_TREE'" :data-testid="T.wxNarratorRedo" :loading="busy" @click="keyRetry">再做一次仪式</a-button>
      <a-button danger :data-testid="T.wxCancel" @click="cancelWechatLogin">取消</a-button>
    </div>
    <p class="qt-small qt-muted" :data-testid="T.wxSessionHint">
      正在登录 {{ createdId }}(本次尝试 {{ loginSessionId ?? '—' }})
    </p>
  </section>

  <!-- 微信 ⑤ 首次登录 -->
  <section v-if="step === 4" class="qt-card box">
    <div class="qt-section-title">首次登录(扫码 / 快捷登录均可)</div>
    <!-- R6-94:不再拉微信窗口截图 —— 窗口就在本机桌面,直接在微信里扫码 / 快捷登录 -->
    <p>请在本机的微信 PC 窗口完成登录(扫码或快捷登录均可);登录成功后这里会自动进入下一步。</p>
    <div class="qt-row">
      <a-button :data-testid="T.wxRelaunch" @click="startWechatFlow">重新发起</a-button>
      <a-button danger :data-testid="T.wxCancel" @click="cancelWechatLogin">取消</a-button>
    </div>
  </section>

  <!-- 微信 ⑥ 取钥三段 -->
  <section v-if="step === 5" class="qt-card box">
    <div class="qt-section-title">{{ wxReadUnavailable ? '微信消息读取未就绪' : wxFailed ? '微信登录未完成' : '取钥(三段固定顺序)' }}</div>
    <ol v-if="!wxFailed" class="keysteps" :data-testid="T.wxKeyProgress">
      <li>
        ⑥a 起 hook —— 已进入取钥流程
      </li>
      <li :class="{ active: stateCode === 'WAIT_KEY_IMG' }">
        ⑥b 请在微信里<b>随便打开一张图片</b>(任意聊天里的图都行)取 img_key
      </li>
      <li :class="{ active: stateCode === 'WAIT_KEY_RELOGIN' }">
        ⑥c 请<b>退出微信后重新登录</b>(扫码或快捷登录均可)—— 这一步不能省,不重登就取不到钥
      </li>
    </ol>
    <PromptCard
      v-if="!wxFailed && ['WAIT_KEY_IMG', 'WAIT_KEY_RELOGIN'].includes(stateCode)"
      :key="stateCode"
      :prompt="prompt"
      :state-code="stateCode"
      :testid="T.promptCard"
      :timer-testid="stateCode === 'WAIT_KEY_IMG' ? T.wxKeyImgTimer : T.wxKeyReloginTimer"
    />
    <div v-if="wxFailed" class="fail" role="status">
      <p class="qt-danger" :data-testid="T.wxKeyResult">
        {{ wxFailureReason }}
      </p>
      <p class="qt-warn" :data-testid="T.wxKeyFailHint">
        消息读取与发送尚未就绪。请先处理上述原因，再对当前账号重试；无需重复创建账号。
      </p>
      <div class="qt-row">
        <a-button v-if="!wxReadUnavailable && account?.state !== 'disabled'" type="primary" :loading="busy" :data-testid="T.wxKeyRetry" @click="keyRetry">重新取钥</a-button>
        <a-button v-if="!wxReadUnavailable && stateCode === 'KEY_FAIL'" :data-testid="T.wxKeyReinstall" @click="step = 1.5">用随包版本重装</a-button>
        <a-button v-if="wxReadUnavailable" data-testid="qt-wechat-read-recheck" :loading="busy" @click="recheckRead">重新检查读取服务</a-button>
        <a-button @click="go('/env')">去环境页导日志</a-button>
      </div>
    </div>
  </section>
</template>

<style scoped src="./AcctNewPage.css"></style>
