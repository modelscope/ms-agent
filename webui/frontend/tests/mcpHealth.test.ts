import { afterEach, describe, expect, it, vi } from 'vitest'
import { api } from '../app/lib/api'
import { getMcpHealthSnapshot, invalidateMcpHealth, sweepMcpHealth, testMcpHealth } from '../app/lib/mcpHealth'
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
})
