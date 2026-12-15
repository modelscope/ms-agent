import { describe, expect, it, vi } from 'vitest'
import { RouterContextProvider } from 'react-router'
import { api } from '../app/lib/api'
import { loginDestination, redirectIfSignedOut } from '../app/lib/auth'
import { authMiddleware, requestAuth, requestCookie } from '../app/lib/auth.server'

const runRequest = (cookie: string, next: () => Promise<Response>, href = 'http://localhost/') => authMiddleware({
  request: new Request(href, { headers: { Cookie: cookie } }),
  url: new URL(href),
  pattern: '/',
  params: {},
  context: new RouterContextProvider()
}, next)

function mockRequests(authenticated: boolean, concurrent = false) {
  const calls: { path: string; cookie: string | null; contentType: string | null; body: BodyInit | null | undefined }[] = []
  let releaseAuth!: () => void
  const authGate = new Promise<void>((resolve) => { releaseAuth = resolve })
  let authCalls = 0
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const path = new URL(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url).pathname
    const headers = new Headers(init?.headers)
    const cookie = headers.get('Cookie')
    calls.push({ path, cookie, contentType: headers.get('Content-Type'), body: init?.body })
    if (path === '/api/auth/status') {
      if (++authCalls === 2) releaseAuth()
      if (concurrent) await authGate
    }
    return Response.json({
      code: 0,
      message: 'success',
      data: path === '/api/auth/status'
        ? { enabled: true, authenticated, username: cookie }
        : null
    })
  })
  return { calls, get authCalls() { return authCalls } }
}

describe('authentication redirects', () => {
  it.each([
    null, '', 'https://evil.example', '//evil.example', '/\\evil.example',
    '/\t/evil.example', '/\n/evil.example', '/\r/evil.example',
    '/login', '/login/', '/login.data', '/a/../login'
  ])('rejects unsafe or recursive login destination %j', (next) => {
    expect(loginDestination(next)).toBe('/')
  })

  it('preserves an in-app destination with query and fragment', () => {
    expect(loginDestination('/projects/123?tab=files#preview')).toBe('/projects/123?tab=files#preview')
  })

  it('only redirects browser requests with the application authentication marker', () => {
    const redirects: string[] = []
    vi.stubGlobal('window', { location: {
      pathname: '/settings/models', search: '',
      replace: (url: string) => redirects.push(url)
    } })
    redirectIfSignedOut(new Response(null, { status: 401 }))
    expect(redirects).toStrictEqual([])
    redirectIfSignedOut(new Response(null, {
      status: 401, headers: { 'X-MS-Agent-Auth-Required': '1' }
    }))
    expect(redirects).toStrictEqual(['/login?next=%2Fsettings%2Fmodels'])
  })

  it('isolates concurrent SSR cookies and does not forward them from the browser', async () => {
    const control = mockRequests(true, true)
    await api.getRecoveryStatus()
    expect(control.calls.at(-1)?.cookie).toBe(null)
    const responses = await Promise.all(['visitor=A', 'visitor=B'].map(cookie => runRequest(cookie, async () => {
      expect(requestCookie()).toBe(cookie)
      expect(requestAuth().username).toBe(cookie)
      await api.getProject(cookie)
      await Promise.resolve()
      expect(requestCookie()).toBe(cookie)
      await api.uploadWorkspaceFile(cookie, new File(['test'], 'test.txt'))
      return new Response('ok')
    })))
    expect(control.authCalls).toBe(2)
    for (const response of responses) expect(response?.headers.get('Cache-Control')).toBe('no-store')
    for (const cookie of ['visitor=A', 'visitor=B']) {
      const projectCalls = control.calls.filter(call => call.path.startsWith(`/api/projects/${encodeURIComponent(cookie)}`))
      expect(projectCalls).toHaveLength(2)
      expect(projectCalls.every(call => call.cookie === cookie)).toBe(true)
      expect(projectCalls[0].contentType).toBe('application/json')
      expect(projectCalls[1].contentType).toBe(null)
      expect(projectCalls[1].body).toBeInstanceOf(FormData)
      expect(((projectCalls[1].body as FormData).get('file') as File).name).toBe('test.txt')
    }

    expect(requestCookie()).toBe('')
    await api.getRecoveryStatus()
    expect(control.calls.at(-1)?.cookie).toBe(null)
    await runRequest('visitor=server-only', async () => {
      vi.stubGlobal('window', {})
      try {
        expect(requestCookie()).toBe('visitor=server-only')
        await api.getRecoveryStatus()
        expect(control.calls.at(-1)?.cookie).toBe(null)
      } finally {
        vi.unstubAllGlobals()
      }
      return new Response('ok')
    })
  })

  it('redirects an expired session before the loader but still serves the login page', async () => {
    mockRequests(false)
    const unreachable = async () => { throw new Error('loader ran while signed out') }
    const expired = await Promise.resolve(runRequest('visitor=expired', unreachable,
      'http://localhost/settings/models.data?tab=providers')).catch((error: unknown) => error)
    expect(expired).toBeInstanceOf(Response)
    expect((expired as Response).headers.get('Location')).toBe('/login?next=%2Fsettings%2Fmodels%3Ftab%3Dproviders')
    const onLogin = await runRequest('visitor=expired', async () => new Response('ok'),
      'http://localhost/login?next=%2Fsettings')
    expect(onLogin).toBeInstanceOf(Response)
    expect(onLogin?.status).toBe(200)
  })
})
