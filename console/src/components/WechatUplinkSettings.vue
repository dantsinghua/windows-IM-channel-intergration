<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { accountsApi } from '@/api/client'
import { ApiFailure } from '@/api/http'
import { useSessionStore } from '@/stores/session'

const props = defineProps<{ accountId: string }>()
const session = useSessionStore()
const enabled = ref<boolean | null>(null)
const busy = ref(false)
const errorText = ref('')
const locked = computed(() => busy.value || enabled.value === null || !!errorText.value || session.gateVisible || session.draining)
let active: AbortController | undefined

async function sync(desired?: boolean): Promise<void> {
  const saving = desired !== undefined
  if (busy.value || session.gateVisible || (saving && locked.value)) return
  const accountId = props.accountId
  const controller = new AbortController()
  active = controller
  busy.value = true
  const timeout = setTimeout(() => controller.abort(), 15_000)
  try {
    const result = saving
      ? await accountsApi.setWechatUplink(accountId, desired, controller.signal)
      : await accountsApi.getWechatUplink(accountId, controller.signal)
    if (active !== controller) return
    if (controller.signal.aborted || result.account_id !== accountId || typeof result.enabled !== 'boolean' || (saving && result.enabled !== desired)) {
      throw new Error('unconfirmed_wechat_uplink')
    }
    enabled.value = result.enabled
    errorText.value = ''
  } catch (error) {
    if (active !== controller) return
    if (!saving) enabled.value = null
    if (error instanceof ApiFailure && error.status === 403) {
      errorText.value = saving ? '当前会话无权修改这个账号的设置。' : '当前会话无权读取这个账号的设置。'
    } else if (saving && error instanceof ApiFailure && error.status === 409 && error.reason === 'wechat_uplink_owner_paused') {
      errorText.value = '同一微信身份的原账号已暂停上行，请先由有权管理原账号的管理员解除暂停。'
    } else {
      errorText.value = saving ? '保存结果待核实，请重新读取状态。' : '无法读取设置，请检查采集端连接后重试。'
    }
  } finally {
    clearTimeout(timeout)
    if (active === controller) {
      active = undefined
      busy.value = false
    }
  }
}

function change(value: boolean | string | number): void {
  if (typeof value === 'boolean') void sync(value)
}

onMounted(() => { void sync() })
onBeforeUnmount(() => { active?.abort(); active = undefined })
</script>

<template>
  <section class="qt-card uplink-card" data-testid="wechat-uplink" aria-live="polite">
    <header>
      <h2>微信消息上行</h2>
      <a-switch v-if="enabled !== null" :checked="enabled" :disabled="locked"
        checked-children="开" un-checked-children="关" aria-label="微信消息上行" data-testid="wechat-uplink-switch" @change="change" />
    </header>
    <p class="qt-small qt-muted">关闭后，此账号暂停向机构文件网关上报微信消息和附件。本地采集和下行指令继续运行。重新开启后，积压的消息和附件可按原规则续传。</p>
    <p v-if="enabled === null">{{ busy ? '正在读取…' : '状态未知' }}</p>
    <p v-else-if="errorText">上次确认：{{ enabled ? '已开启' : '已关闭' }}</p>
    <p v-if="errorText" role="alert">{{ errorText }}</p>
    <a-button size="small" :loading="busy" :disabled="session.gateVisible" @click="sync()">重新读取状态</a-button>
  </section>
</template>

<style scoped>
.uplink-card { padding: 22px; }
.uplink-card header { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 12px; }
.uplink-card h2 { margin: 0; font-size: 17px; }
</style>
