import { createContext, useContext, useEffect, useLayoutEffect, useRef } from 'react'
import type { ReactNode, RefObject } from 'react'
import { useBeforeUnload, useBlocker } from 'react-router'

interface Guard {
  dirty: () => boolean
  confirm: (proceed: () => void, cancel: () => void) => () => void
}

const WorkspaceNavigationContext = createContext<Set<RefObject<Guard>> | null>(null)

export function WorkspaceNavigationProvider({ children }: { children: ReactNode }) {
  const guards = useRef(new Set<RefObject<Guard>>()).current
  // React Router supports one blocker, but desktop and drawer editors can coexist.
  const blocker = useBlocker(() => [...guards].some(guard => guard.current.dirty()))
  useBeforeUnload(event => {
    if (![...guards].some(guard => guard.current.dirty())) return
    event.preventDefault()
    event.returnValue = ''
  })

  useEffect(() => {
    if (blocker.state !== 'blocked') return
    let active = true
    let dismiss: (() => void) | undefined
    const accepted = new Set<RefObject<Guard>>()
    const next = () => {
      if (!active) return
      dismiss?.()
      dismiss = undefined
      const guard = [...guards].find(guard => !accepted.has(guard) && guard.current.dirty())
      if (!guard) {
        blocker.proceed()
        return
      }
      dismiss = guard.current.confirm(() => {
        accepted.add(guard)
        next()
      }, () => {
        if (active) blocker.reset()
      })
    }
    next()
    return () => {
      active = false
      dismiss?.()
    }
  }, [blocker.state, blocker.location, guards])

  return <WorkspaceNavigationContext.Provider value={guards}>{children}</WorkspaceNavigationContext.Provider>
}

export function useWorkspaceNavigationGuard(guard: Guard) {
  const guards = useContext(WorkspaceNavigationContext)
  if (!guards) throw new Error('WorkspaceNavigationProvider is required')
  const current = useRef(guard)
  current.current = guard
  useLayoutEffect(() => {
    guards.add(current)
    return () => { guards.delete(current) }
  }, [guards])
}
