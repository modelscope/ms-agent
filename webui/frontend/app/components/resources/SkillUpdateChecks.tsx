import { useEffect } from 'react'
import { useLocation } from 'react-router'
import { api } from '~/lib/api'
import type { Scope } from '~/lib/types'

/** Low-frequency checks belong to the open app, independent of the Skills page. */
export function SkillUpdateChecks() {
  const location = useLocation()
  const project = location.pathname.match(/^\/projects\/([^/]+)/)?.[1]
  const scope: Scope = project ? `project:${decodeURIComponent(project)}` : 'global'

  useEffect(() => {
    let disposed = false
    async function check() {
      if (document.visibilityState !== 'visible') return
      try {
        const settings = await api.skillManagementSettings()
        if (disposed || !settings.auto_check) return
        for (const target of new Set<Scope>(['global', scope])) {
          await api.checkSkillUpdates(target, false)
          if (disposed) return
        }
      } catch {}
    }
    const timer = setTimeout(check, 1500)
    document.addEventListener('visibilitychange', check)
    return () => {
      disposed = true
      clearTimeout(timer)
      document.removeEventListener('visibilitychange', check)
    }
  }, [scope])
  return null
}
