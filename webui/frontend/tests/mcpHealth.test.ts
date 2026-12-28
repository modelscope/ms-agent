import { afterEach, describe, expect, it, vi } from 'vitest'
import { api } from '../app/lib/api'
import { getMcpHealthSnapshot, invalidateMcpHealth, subscribeMcpHealth, sweepMcpHealth, testMcpHealth } from '../app/lib/mcpHealth'
import type { McpHealth } from '../app/lib/types'

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((done) => { resolve = done })
  return { promise, resolve }
}
function row(deep: boolean, healthy: boolean | null): McpHealth {
  return { id: 'a', name: 'a', scope: 'global', healthy, error: healthy === false ? 'failed' : null,
    level: deep ? 'connection' : 'command', checked_at: Date.now() / 1000,
    expires_at: Date.now() / 1000 + (healthy === false ? 10 : 60) }
}

afterEach(() => {
  invalidateMcpHealth()
})

describe('MCP health', () => {
  it('late sweep preserves a deep result, and configuration changes discard pending results', async () => {
    const sweep = deferred<McpHealth[]>()
    const list = vi.spyOn(api, 'listMcpHealth').mockImplementation(() => sweep.promise)
    const check = vi.spyOn(api, 'checkMcpHealth').mockImplementation(async () => row(true, false))
    const sweeping = sweepMcpHealth(true)
    expect(sweepMcpHealth(), 'concurrent mounts share the request').toBe(sweeping)
    await testMcpHealth('a')
    sweep.resolve([row(false, null)])
    await sweeping
    expect(getMcpHealthSnapshot().rows.a.healthy).toBe(false)
    const pending = deferred<McpHealth>()
    check.mockImplementation(() => pending.promise)
    const testing = testMcpHealth('a')
    list.mockResolvedValue([])
    await sweepMcpHealth(true)
    pending.resolve(row(true, true))
    await testing
    expect(getMcpHealthSnapshot().rows).toStrictEqual({})

    const stale = deferred<McpHealth[]>()
    list.mockImplementation(() => stale.promise)
    const request = sweepMcpHealth(true)
    list.mockResolvedValue([])
    await sweepMcpHealth(true)
    stale.resolve([row(true, true)])
    await request
    expect(getMcpHealthSnapshot().rows).toStrictEqual({})
  })

  it('failed results expire according to their own expiry, not a fresh 60 seconds', async () => {
    const list = vi.spyOn(api, 'listMcpHealth').mockImplementation(async () => [{ ...row(true, false), expires_at: 1 }])
    await sweepMcpHealth(true)
    await sweepMcpHealth()
    expect(list).toHaveBeenCalledTimes(2)
  })

  it('clears invalidated verdicts on forced refresh without merging old-generation results', async () => {
    vi.spyOn(api, 'checkMcpHealth').mockResolvedValue(row(true, true))
    await testMcpHealth('a')
    const pending = deferred<McpHealth[]>()
    vi.spyOn(api, 'listMcpHealth').mockImplementation(() => pending.promise)
    const forced = sweepMcpHealth(true)
    try {
      expect(getMcpHealthSnapshot().rows.a).toBe(undefined)
      // Without the forced clear, prefer() would keep the unexpired connection-level verdict.
      pending.resolve([row(false, false)])
      await forced
      expect(getMcpHealthSnapshot().rows.a.healthy).toBe(false)
    } finally {
      pending.resolve([])
      await forced
    }
  })

  it('keeps failed and unmounted invalidations empty and retryable', async () => {
    const list = vi.spyOn(api, 'listMcpHealth').mockResolvedValue([row(true, true)])
    await sweepMcpHealth(true)
    list.mockRejectedValue(new Error('Simulated health request failure'))
    await sweepMcpHealth(true)
    expect(getMcpHealthSnapshot()).toStrictEqual({ rows: {}, sweeping: false })
    list.mockResolvedValue([row(true, true)])
    await sweepMcpHealth()
    expect(getMcpHealthSnapshot().rows.a.healthy).toBe(true)
    invalidateMcpHealth()
    expect(getMcpHealthSnapshot()).toStrictEqual({ rows: {}, sweeping: false })
    await sweepMcpHealth()
    expect(getMcpHealthSnapshot().rows.a.healthy).toBe(true)
  })

  it('finishes with a fresh sweep after remounting during invalidation', async () => {
    const list = vi.spyOn(api, 'listMcpHealth').mockResolvedValue([row(true, true)])
    await sweepMcpHealth()
    const stop = subscribeMcpHealth(() => {})
    const old = deferred<McpHealth[]>()
    let calls = 0
    list.mockImplementation(async () => ++calls === 1 ? old.promise : [row(true, false)])
    const beforeUnmount = sweepMcpHealth(true)
    stop()
    invalidateMcpHealth()
    const remounted = subscribeMcpHealth(() => {})
    try {
      const afterRemount = sweepMcpHealth()
      old.resolve([row(true, true)])
      await Promise.all([beforeUnmount, afterRemount])
      await sweepMcpHealth()
      expect(calls).toBe(2)
      expect(getMcpHealthSnapshot().sweeping).toBe(false)
      expect(getMcpHealthSnapshot().rows.a.healthy).toBe(false)
    } finally {
      stop()
      remounted()
      old.resolve([row(true, true)])
      await beforeUnmount
    }
  })
})
