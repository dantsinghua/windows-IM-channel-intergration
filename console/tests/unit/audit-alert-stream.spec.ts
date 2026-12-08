import { expect, it, vi, afterEach } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { useEventsStore } from '@/stores/events'
import type { AlertPayload } from '@/api/types'
import { streamUrl } from '@/codec/stream'

afterEach(()=>vi.unstubAllGlobals())
it.each(['resource', 'alert'] as const)('资源漂移经 %s 到达时不计作告警，磁盘与内存告警保持正常', (event) => {
  setActivePinia(createPinia())
  const store = useEventsStore()
  const at = '2026-12-02T18:42:07+08:00'
  const drift: AlertPayload = {
    code: 'POOL_CALIBRATION_DRIFT', severity: 'info', state: 'firing', subject: 'pool',
    title: '合成偏差', message: '', hint_actions: ['calibrate'], first_seen_at: at, last_seen_at: at, count: 1,
  }
  const publish = (seq: number, payload: AlertPayload) => store.injectForTest({ seq, ts: at, event, payload })
  publish(1, drift)
  publish(2, { ...drift, state: 'resolved' })
  expect(store.unreadCount).toBe(0)
  expect(store.alerts.size).toBe(0)
  publish(3, { ...drift, code: 'MEM_PRESSURE', subject: 'wsl', severity: 'crit' })
  publish(4, { ...drift, code: 'H12_DISK_LOW', subject: 'host', severity: 'warn' })
  expect(store.firing.map(a => a.code)).toEqual(['MEM_PRESSURE', 'H12_DISK_LOW'])
  expect(store.unreadCount).toBe(2)
})
it('screen stream uses trusted Agent origin rather than Vite origin',()=>{
  vi.stubGlobal('qt',{endpoint:{agent:'http://127.0.0.1:17650'}})
  const url=streamUrl('qd01','thumb')
  expect(url).toContain('ws://127.0.0.1:17650/')
  expect(url).not.toContain(':5313/')
})
