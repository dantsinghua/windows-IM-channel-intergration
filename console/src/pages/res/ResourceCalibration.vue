<script setup lang="ts">
import { computed, ref } from 'vue'
import { message } from 'ant-design-vue'
import JobProgress from '@/components/JobProgress.vue'
import { resourcesApi } from '@/api/client'
import type { Job, ResourcePool } from '@/api/types'
import { CHANNELS, CHANNEL_TEXT, type Channel } from '@/i18n/zh-CN/codes'
import { useJobsStore } from '@/stores/jobs'
import { errorMessage } from '@/stores/load-state'
import { useResourcesStore } from '@/stores/resources'
import { res as T } from '@/testids'

type Limits = { total_mb?: number; reserved_mb?: number }
type Quotas = Partial<Record<Channel, number>>
type Measurement = { wsl?: Limits; windows?: Limits; quota_mb?: Quotas; suggestions?: Quotas }

const store = useResourcesStore()
const jobs = useJobsStore()
const observed = ref<{ id: string; pool: ResourcePool } | null>(null)
const current = computed(() => store.calibration)
const job = computed(() => current.value && jobs.byId[current.value.id])
function values(data?: Measurement): Record<string, number | undefined> {
  return {
    'WSL 总预算': data?.wsl?.total_mb, 'WSL 预留': data?.wsl?.reserved_mb,
    'Windows 总预算': data?.windows?.total_mb, 'Windows 预留': data?.windows?.reserved_mb,
    ...Object.fromEntries(CHANNELS.map(ch => [CHANNEL_TEXT[ch] + '单账号配额', (data?.quota_mb ?? data?.suggestions)?.[ch]])),
  }
}
function poolValues(pool?: ResourcePool | null) {
  return values(pool ? { ...pool.pools, quota_mb: pool.quota_mb } : undefined)
}
const rows = computed(() => {
  const before = poolValues(current.value?.before)
  const after = poolValues(observed.value?.id === current.value?.id ? observed.value?.pool : null)
  return Object.entries(values(job.value?.result as Measurement | undefined)).flatMap(([label, value]) =>
    typeof value === 'number' && Number.isFinite(value) ? [{ label, before: before[label], value, after: after[label] }] : [])
})
const canApply = computed(() => job.value?.state === 'succeeded' && !current.value?.apply && rows.value.length > 0)
async function start(apply: boolean) {
  if (apply && !canApply.value) return
  try { await store.startCalibration(apply) }
  catch (error) { message.error(errorMessage(error)) }
}
async function done(finished: Job) {
  if (finished.job_id !== current.value?.id || !current.value.apply || finished.state !== 'succeeded') return
  try {
    const pool = await resourcesApi.get()
    if (current.value?.id !== finished.job_id) return
    observed.value = { id: finished.job_id, pool }
    store.pool = pool
    void store.loadMetrics()
  } catch (error) { message.error('读取生效预算失败，' + errorMessage(error)) }
}
</script>

<template>
  <div class="qt-stack">
    <div class="qt-row">
      <h2 class="qt-grow">资源校准</h2>
      <a-button :data-testid="T.actionCalibrate" :disabled="store.calibrationBusy" @click="start(false)">查看校准建议</a-button>
    </div>
    <JobProgress v-if="current" :job-id="current.id" :testid="T.actionCalibrateProgress" retain-on-unmount @done="done" />
    <div v-if="job?.state === 'succeeded'" :data-testid="T.actionCalibrateResult">
      <table v-if="rows.length" class="qt-table">
        <thead><tr><th>项目</th><th>校准前（MB）</th><th>建议（MB）</th><th v-if="current?.apply">生效（MB）</th></tr></thead>
        <tbody><tr v-for="row in rows" :key="row.label"><td>{{ row.label }}</td><td>{{ row.before ?? '—' }}</td><td>{{ row.value }}</td><td v-if="current?.apply">{{ row.after ?? '—' }}</td></tr></tbody>
      </table>
      <p v-else>本次没有可用的校准建议。</p>
      <a-popconfirm v-if="canApply" title="重新测量并按当前校准策略写回资源池预算？" @confirm="start(true)">
        <a-button>重新测量并应用</a-button>
      </a-popconfirm>
    </div>
  </div>
</template>

<style scoped>
h2 { font-size: 20px; margin: 0; }
table { width: 100%; margin-bottom: 12px; border-collapse: collapse; }
th, td { padding: 8px; border-bottom: 1px solid var(--qt-border); text-align: right; }
th:first-child, td:first-child { text-align: left; }
</style>
