import { beforeEach, expect, it, vi } from 'vitest'
import type { RefObject } from 'react'
import type { useWorkspaceNavigationGuard as RegisterGuard } from '~/lib/workspaceNavigation'

type Guard = Parameters<typeof RegisterGuard>[0]
const state = vi.hoisted(() => ({
  refs: [] as unknown[], cursor: 0, effects: [] as (() => void | (() => void))[],
  guards: new Set<RefObject<Guard>>(), shouldBlock: undefined as (() => boolean) | undefined,
  beforeUnload: undefined as ((event: BeforeUnloadEvent) => void) | undefined,
  blocker: { state: 'unblocked', location: undefined as unknown, proceed: vi.fn(), reset: vi.fn() }
}))
vi.mock('react', async original => ({
  ...await original<typeof import('react')>(),
  useRef: (initial: unknown) => state.refs[state.cursor++] ??= { current: initial },
  useContext: () => state.guards,
  useEffect: (effect: () => void | (() => void)) => { state.effects.push(effect) },
  useLayoutEffect: (effect: () => void | (() => void)) => { state.effects.push(effect) }
}))
vi.mock('react-router', () => ({
  useBlocker: (shouldBlock: () => boolean) => { state.shouldBlock = shouldBlock; return state.blocker },
  useBeforeUnload: (callback: (event: BeforeUnloadEvent) => void) => { state.beforeUnload = callback }
}))
import { WorkspaceNavigationProvider, useWorkspaceNavigationGuard } from '~/lib/workspaceNavigation'

function render() {
  state.cursor = 0
  state.effects = []
  state.guards = WorkspaceNavigationProvider({ children: null }).props.value
  return state.effects[0]
}
function editor(dirty = true) {
  let proceed!: () => void
  let cancel!: () => void
  const dismiss = vi.fn()
  const guard = { dirty: () => dirty, confirm: vi.fn((yes: () => void, no: () => void) => {
    proceed = yes
    cancel = no
    return dismiss
  }) }
  useWorkspaceNavigationGuard(guard)
  const unregister = state.effects.at(-1)!() as () => void
  return { guard, dismiss, unregister, proceed: () => proceed(), cancel: () => cancel(), clean: () => { dirty = false } }
}
function block() {
  state.blocker.state = 'blocked'
  state.blocker.location = { pathname: '/other' }
  return render()() as () => void
}
beforeEach(() => {
  state.refs = []
  state.cursor = 0
  state.effects = []
  state.blocker.state = 'unblocked'
  state.blocker.location = undefined
})

it('does not let a clean hidden editor override a dirty editor, and unregisters departed editors', () => {
  render()
  const dirty = editor()
  editor(false)
  expect(state.shouldBlock!()).toBe(true)
  dirty.unregister()
  expect(state.shouldBlock!()).toBe(false)
})

it('confirms every dirty editor before proceeding, without asking clean editors', () => {
  render()
  const first = editor()
  const hidden = editor(false)
  const second = editor()
  const cleanup = block()
  expect(first.guard.confirm).toHaveBeenCalledOnce()
  expect(second.guard.confirm).not.toHaveBeenCalled()
  first.proceed()
  expect(first.dismiss).toHaveBeenCalledOnce()
  expect(second.guard.confirm).toHaveBeenCalledOnce()
  expect(state.blocker.proceed).not.toHaveBeenCalled()
  second.proceed()
  expect(state.blocker.proceed).toHaveBeenCalledOnce()
  expect(hidden.guard.confirm).not.toHaveBeenCalled()
  cleanup()
})

it('cancels navigation and ignores an old save completion after a new navigation attempt', () => {
  render()
  const current = editor()
  const cleanup = block()
  const staleProceed = current.guard.confirm.mock.calls[0][0]
  current.cancel()
  expect(state.blocker.reset).toHaveBeenCalledOnce()
  cleanup()
  const cleanupNext = block()
  staleProceed()
  expect(state.blocker.proceed).not.toHaveBeenCalled()
  current.proceed()
  expect(state.blocker.proceed).toHaveBeenCalledOnce()
  cleanupNext()
})

it('warns on document unload only while an editor has unsaved changes', () => {
  render()
  const current = editor()
  const event = { preventDefault: vi.fn(), returnValue: undefined } as unknown as BeforeUnloadEvent
  state.beforeUnload!(event)
  expect(event.preventDefault).toHaveBeenCalledOnce()
  expect(event.returnValue).toBe('')
  current.clean()
  state.beforeUnload!(event)
  expect(event.preventDefault).toHaveBeenCalledOnce()
  expect(state.shouldBlock!()).toBe(false)
})
