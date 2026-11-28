import { onScopeDispose, ref, watch, type Ref, type ComputedRef } from 'vue'
import { commandsApi } from '@/api/client'
import type { CommandResult, Message } from '@/api/types'

const RESULT_CONCURRENCY = 2
const RESULT_WAIT_LIMIT = 256

interface ResultSubscriber {
  id: string
  signal?: AbortSignal
  promise: Promise<void>
  finish: () => void
  cancel: () => void
}
interface ResultRequest {
  key: string
  account: string
  trace: string
  subscribers: Set<ResultSubscriber>
  controller?: AbortController
  again: boolean
  generation: number
}

export function traceKey(m: Pick<Message, 'account_id' | 'trace_id'>): string {
  return `${m.account_id}\u0000${m.trace_id ?? ''}`
}

export function useMessageResults(items: Ref<Message[]>, selectedId: Ref<string | null>, selected: ComputedRef<Message | null>) {
  const messageResults = ref<Record<string, CommandResult>>({})
  const resultRequests = new Map<string, ResultRequest>()
  // A null entry also records a completed attempt; it must not immediately requeue.
  const resultCache = new Map<string, CommandResult | null>()
  let resultGeneration = 0
  let activeResults = 0
  let resultRescan = false
  let resultScanIndex = 0
  let pumpingResults = false
  let disposed = false

  function clearResults(): void {
    resultGeneration += 1
    resultRescan = false
    resultScanIndex = 0
    resultCache.clear()
    messageResults.value = {}
    for (const request of resultRequests.values()) {
      request.controller?.abort()
      for (const subscriber of request.subscribers) subscriber.finish()
    }
    resultRequests.clear()
  }

  function invalidateResult(key: string): void {
    resultCache.delete(key)
    const request = resultRequests.get(key)
    if (request?.controller) request.again = true
    for (const m of items.value) if (traceKey(m) === key) delete messageResults.value[m.id]
  }

  function loadResult(m: Message, options: { signal?: AbortSignal; force?: boolean } = {}): Promise<void> {
    if (disposed || !m.trace_id || m.dir !== 'out' || options.signal?.aborted) return Promise.resolve()
    const key = traceKey(m)
    if (options.force) invalidateResult(key)
    if (resultCache.has(key)) {
      const result = resultCache.get(key)
      if (result) messageResults.value[m.id] = result
      return Promise.resolve()
    }
    let request = resultRequests.get(key)
    if (!request) {
      const queued = [...resultRequests.values()].filter(r => !r.controller)
      if (queued.length >= RESULT_WAIT_LIMIT) {
        resultRescan = true
        if (m.id !== selectedId.value) return Promise.resolve()
        // The selected detail replaces one queued background key. Recover the
        // displaced row from items, rather than retaining an overflow queue.
        const displaced = queued[queued.length - 1]
        resultRequests.delete(displaced.key)
        for (const subscriber of displaced.subscribers) subscriber.finish()
      }
      request = { key, account: m.account_id, trace: m.trace_id, subscribers: new Set(), again: false, generation: resultGeneration }
      resultRequests.set(key, request)
    }
    // A new subscriber may arrive just after the previous last subscriber left.
    // Wait for that aborted transport to settle before starting its replacement.
    if (request.controller?.signal.aborted) request.again = true
    for (const subscriber of request.subscribers) {
      if (subscriber.id === m.id && subscriber.signal === options.signal) return subscriber.promise
    }
    const owner = request
    let resolve!: () => void
    const promise = new Promise<void>(done => { resolve = done })
    const subscriber: ResultSubscriber = {
      id: m.id, signal: options.signal, promise,
      finish: () => {
        options.signal?.removeEventListener('abort', cancel)
        owner.subscribers.delete(subscriber)
        resolve()
      },
      cancel: () => cancel(),
    }
    const cancel = () => {
      subscriber.finish()
      if (owner.subscribers.size) return
      owner.again = false
      if (owner.controller) owner.controller.abort()
      else {
        resultRequests.delete(key)
        if (items.value.some(row => traceKey(row) === key)) resultCache.set(key, null)
        pumpResults()
      }
    }
    owner.subscribers.add(subscriber)
    options.signal?.addEventListener('abort', cancel, { once: true })
    pumpResults()
    return promise
  }

  function pumpResults(): void {
    if (pumpingResults || disposed) return
    pumpingResults = true
    try {
      while (activeResults < RESULT_CONCURRENCY) {
        const queued = [...resultRequests.values()].filter(r => !r.controller)
        const chosen = selected.value
        const request = queued.find(r => chosen && r.key === traceKey(chosen)) ?? queued[0]
        if (!request) break
        void runResult(request)
      }
      if (resultRescan) {
        // Only a cursor and a coalesced flag survive overload; attempts and
        // results are indexed only for rows still present in items.
        while (resultScanIndex < items.value.length
            && resultRequests.size < RESULT_WAIT_LIMIT + activeResults) {
          const m = items.value[resultScanIndex++]
          if (!resultCache.has(traceKey(m))) void loadResult(m)
        }
        if (resultScanIndex >= items.value.length) {
          resultRescan = false
          resultScanIndex = 0
        }
      }
    } finally {
      pumpingResults = false
    }
    if (activeResults < RESULT_CONCURRENCY && [...resultRequests.values()].some(r => !r.controller)) pumpResults()
  }

  async function runResult(request: ResultRequest): Promise<void> {
    const controller = new AbortController()
    request.controller = controller
    activeResults += 1
    const timer = setTimeout(() => controller.abort(new DOMException('Receipt timed out', 'TimeoutError')), 15_000)
    let result: CommandResult | null = null
    try {
      const response = await commandsApi.get(request.account, request.trace, { signal: controller.signal })
      if (!controller.signal.aborted) result = response.result ?? null
    } catch {
      // A missing command result is not evidence of delivery or failure.
    } finally {
      clearTimeout(timer)
      activeResults -= 1
      if (request.generation === resultGeneration && resultRequests.get(request.key) === request) {
        request.controller = undefined
        if (request.again && request.subscribers.size) {
          request.again = false
        } else {
          resultRequests.delete(request.key)
          if (items.value.some(m => traceKey(m) === request.key)) resultCache.set(request.key, result)
          for (const subscriber of request.subscribers) {
            if (result && !subscriber.signal?.aborted) messageResults.value[subscriber.id] = result
            subscriber.finish()
          }
        }
      }
      pumpResults()
    }
  }

  watch(() => items.value.map(m => [m.id, traceKey(m)]), () => {
    const keys = new Set(items.value.map(traceKey))
    const ids = new Set(items.value.map(m => m.id))
    for (const key of resultCache.keys()) if (!keys.has(key)) resultCache.delete(key)
    for (const id of Object.keys(messageResults.value)) if (!ids.has(id)) delete messageResults.value[id]
    for (const request of resultRequests.values()) {
      for (const subscriber of request.subscribers) {
        if (!items.value.some(m => m.id === subscriber.id && traceKey(m) === request.key)) subscriber.cancel()
      }
    }
    if (resultRescan) resultScanIndex = 0
  })
  onScopeDispose(() => { disposed = true; clearResults() })

  return { messageResults, clearResults, invalidateResult, loadResult }
}
