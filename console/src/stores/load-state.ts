import { ref } from 'vue'

export function useLoadState() {
  const loading = ref(false)
  const error = ref<string | null>(null)

  async function runLoad<T>(request: () => Promise<T>, apply: (result: T) => void): Promise<void> {
    loading.value = true
    error.value = null
    try {
      apply(await request())
    } catch (cause) {
      error.value = errorMessage(cause)
    } finally {
      loading.value = false
    }
  }

  return { loading, error, runLoad }
}

export function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

/** 每个按钮独立防重，当前操作结束后再放开。 */
export function useExclusiveAction(onError?: (error: unknown) => void) {
  const busy = ref(false)

  async function run(action: () => Promise<unknown>): Promise<void> {
    if (busy.value) return
    busy.value = true
    try {
      await action()
    } catch (error) {
      if (!onError) throw error
      onError(error)
    } finally {
      busy.value = false
    }
  }

  return { busy, run }
}
