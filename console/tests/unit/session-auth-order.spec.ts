import { afterEach, expect, it, vi } from 'vitest'
import { createPinia } from 'pinia'
import { useSessionStore } from '@/stores/session'

afterEach(() => vi.unstubAllGlobals())

it.each([['ok', 'no_token'], ['no_token', 'ok']] as const)(
  'keeps the newer %s -> %s decision when an earlier auth read finishes last',
  async (previous, current) => {
    let release!: () => void
    const delayed = new Promise(resolve => { release = () => resolve(previous) })
    const state = vi.fn().mockReturnValueOnce(delayed).mockResolvedValueOnce(current)
    vi.stubGlobal('qt', { auth: { state } })
    const session = useSessionStore(createPinia())

    const pending = session.refreshAuth()
    await session.refreshAuth()
    release()
    await pending

    expect(session.authState).toBe(current)
    expect(session.gateVisible).toBe(current === 'no_token')
  },
)
