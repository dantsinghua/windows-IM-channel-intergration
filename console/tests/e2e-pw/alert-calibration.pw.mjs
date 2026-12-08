import { expect, test } from '@playwright/test'
import { installQtStub } from './helpers.mjs'

// The browser receives only synthetic WS frames, job results and calibration responses.
async function openDrawer(page) {
  let socket
  let seq = 0
  await installQtStub(page)
  await page.routeWebSocket('**/api/v1/events*', ws => { socket = ws })
  await page.goto('/#/log?tab=alerts')
  await expect.poll(() => Boolean(socket)).toBe(true)
  await page.getByTestId('qt-shell-alert-bell').click()
  const drawer = page.locator('.ant-drawer-content:visible')
  await expect(drawer).toBeVisible()
  return {
    drawer,
    publish(event, payload) {
      const ts = new Date().toISOString()
      socket.send(JSON.stringify({ event, seq: ++seq, ts, payload: {
        first_seen_at: ts, last_seen_at: ts, count: 1, ...payload,
      } }))
    },
  }
}

const adb = {
  code: 'ADB_SELFHEAL_EXHAUSTED', subject: 'adb:16000', severity: 'warn',
  title: '共享恢复额度待检查', message: '共享恢复额度待检查', hint_actions: ['open_logs'],
}
const drift = {
  code: 'POOL_CALIBRATION_DRIFT', subject: 'pool', severity: 'info', title: '资源配额偏差',
  message: '本次测量偏差较大', hint_actions: ['calibrate'],
  evidence: { budget_mb: 2560, actual_mb: 469, drift_pct: 81.7, threshold_pct: 30 },
}

async function mockCalibration(page, error) {
  const calls = []
  await page.route('**/api/v1/resources/calibrate', async route => {
    expect(route.request().method()).toBe('POST')
    const apply = route.request().postDataJSON().apply
    calls.push(apply)
    if (error === 'denied') {
      return route.fulfill({ status: 403, json: { ok: false, code: 'FORBIDDEN', error: { message: '当前用户没有校准权限' } } })
    }
    return route.fulfill({ status: 202, json: { ok: true, job_id: apply ? 'cal-apply' : 'cal-preview' } })
  })
  await page.route('**/api/v1/jobs/cal-*', route => {
    const job_id = route.request().url().split('/').pop()
    const failed = error === 'job' && job_id === 'cal-apply'
    const job = {
      job_id, kind: 'resources_calibrate', progress: 100, state: failed ? 'failed' : 'succeeded',
      result: failed ? null : { scope: 'global', quota_mb: error === 'empty' ? {} : { qidian: 2347 }, wsl: {}, windows: {}, evidence: {}, skipped: {} },
      error: failed ? { code: 'WRITE_FAILED', message: '配额写入失败' } : null,
    }
    return route.fulfill({ json: { ok: true, data: job } })
  })
  return calls
}

test('共享 ADB 告警文案只显示一次，收到对应解除事件后移除', async ({ page }) => {
  const { drawer, publish } = await openDrawer(page)
  publish('alert', { ...adb, state: 'firing' })
  await expect(drawer.getByText(adb.title, { exact: true })).toHaveCount(1)
  publish('alert', { ...adb, state: 'resolved' })
  await expect(drawer.getByText(adb.title, { exact: true })).toHaveCount(0)
})

test('已在日志页时，告警抽屉的查看日志仍能切到系统日志', async ({ page }) => {
  const { drawer, publish } = await openDrawer(page)
  publish('alert', { ...adb, state: 'firing' })
  await drawer.getByRole('button', { name: '查看系统日志' }).click()
  await expect(page).toHaveURL(/#\/log\?tab=system$/)
  await expect(page.getByTestId('qt-log-tab-system')).toBeVisible()
  await expect(drawer).toBeHidden()
})

test('回放和实时漂移都不进入告警计数、抽屉或日志，磁盘和内存告警仍显示', async ({ page }) => {
  const connections = []
  await installQtStub(page)
  await page.routeWebSocket('**/api/v1/events*', ws => {
    ws.onMessage(raw => {
      const start = JSON.parse(raw.toString()).subscribe
      if (start) connections.push({ ws, since: start.since_seq })
    })
  })
  await page.goto('/#/log?tab=alerts')
  await expect.poll(() => connections.length).toBe(1)
  const publish = (seq, event, alert) => {
    const ts = new Date().toISOString()
    connections.at(-1).ws.send(JSON.stringify({ seq, event, ts, payload: {
      first_seen_at: ts, last_seen_at: ts, count: 1, state: 'firing', ...alert,
    } }))
  }
  const disk = { code: 'H12_DISK_LOW', subject: 'host', severity: 'warn', title: '合成磁盘告警', message: '' }
  const memory = { code: 'MEM_PRESSURE', subject: 'wsl', severity: 'warn', title: '合成内存告警', message: '' }
  const log = page.locator('.log-surface')
  publish(1, 'alert', disk)
  await expect(log.getByText(disk.title)).toBeVisible()
  connections[0].ws.close({ code: 1012, reason: 'test reconnect' })
  await expect.poll(() => connections.length).toBe(2)
  expect(connections[1].since).toBe(1)
  publish(2, 'resource', { ...drift, title: '重连补收的资源漂移' })
  publish(3, 'alert', { ...drift, title: '实时通知的资源漂移' })
  publish(4, 'resource', memory)
  await expect(log.getByText(memory.title)).toBeVisible()
  await expect(log.getByText(disk.title)).toBeVisible()
  await expect(log).not.toContainText('资源漂移')
  await expect(page.getByTestId('qt-log-tab-alerts')).toContainText('2')
  await page.getByTestId('qt-shell-alert-bell').click()
  const drawer = page.locator('.ant-drawer-content:visible')
  await expect(drawer.getByText(memory.title, { exact: true })).toBeVisible()
  await expect(drawer.getByText(disk.title, { exact: true })).toBeVisible()
  await expect(drawer).not.toContainText('资源漂移')
  await expect(drawer.getByRole('button', { name: '去资源页校准' })).toHaveCount(0)
})

test('资源页可主动预览校准建议，取消及确认写回分别生效', async ({ page }) => {
  const calls = await mockCalibration(page)
  await installQtStub(page)
  await page.goto('/#/res')
  const preview = page.getByRole('button', { name: '查看校准建议' })
  const apply = page.getByRole('button', { name: '重新测量并应用' })
  await expect(preview).toBeVisible()
  await expect(apply.and(page.locator(':enabled'))).toHaveCount(0)
  expect(calls).toEqual([])
  await preview.click()
  await expect(page.getByText(/2,?347/).first()).toBeVisible()
  await expect(apply).toBeEnabled()
  expect(calls).toEqual([false])
  await apply.click()
  const confirm = page.getByRole('tooltip').filter({ hasText: '写回资源池预算' })
  await expect(confirm).toBeVisible()
  expect(calls).toEqual([false])
  await confirm.getByRole('button', { name: /取\s*消/ }).click()
  expect(calls).toEqual([false])
  await apply.click()
  await confirm.getByRole('button', { name: /确\s*(定|认)|应\s*用/ }).click()
  await expect.poll(() => calls).toEqual([false, true])
  const result = page.getByTestId('qt-res-action-calibrate-result')
  await expect(result).toContainText(/2,?347/)
  await expect(result).toContainText(/2,?560/) // Re-read effective quota under the current policy.
})

test('校准权限拒绝时显示错误且无应用请求', async ({ page }) => {
  const calls = await mockCalibration(page, 'denied')
  await installQtStub(page)
  await page.goto('/#/res?section=calibrate')
  await page.getByRole('button', { name: '查看校准建议' }).click()
  await expect(page.getByText(/没有校准权限|权限不足/).first()).toBeVisible()
  expect(calls).toEqual([false])
})

test('写回作业失败时保留错误，不提供成功回执', async ({ page }) => {
  const calls = await mockCalibration(page, 'job')
  await installQtStub(page)
  await page.goto('/#/res?section=calibrate')
  await page.getByRole('button', { name: '查看校准建议' }).click()
  await page.getByRole('button', { name: '重新测量并应用' }).click()
  await page.getByRole('tooltip').getByRole('button', { name: /确\s*(定|认)|应\s*用/ }).click()
  await expect(page.getByText('配额写入失败', { exact: true }).first()).toBeVisible()
  await expect(page.getByText(/校准已生效|应用成功|已应用校准建议/)).toHaveCount(0)
  expect(calls).toEqual([false, true])
})

test('作业成功但没有数值建议时不能触发写回', async ({ page }) => {
  const calls = await mockCalibration(page, 'empty')
  await installQtStub(page)
  await page.goto('/#/res?section=calibrate')
  await page.getByRole('button', { name: '查看校准建议' }).click()
  await expect(page.getByTestId('qt-res-action-calibrate-result')).toBeVisible()
  await expect(page.getByRole('button', { name: '重新测量并应用' }).and(page.locator(':enabled'))).toHaveCount(0)
  expect(calls).toEqual([false])
})
