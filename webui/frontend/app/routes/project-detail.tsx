import { useLoaderData, useRevalidator, type ShouldRevalidateFunctionArgs } from 'react-router'
import { useState } from 'react'
import { ProjectOverviewView } from '~/components/project/ProjectOverviewView'
import { NewProjectModal } from '~/components/project/NewProjectModal'
import { api, orThrow } from '~/lib/api'
import type { Project } from '~/lib/types'
import { metaDict, pageTitle } from '~/lib/pageTitle'
import type { Route } from './+types/project-detail'

/** "<project name> · <brand>". */
export function meta({ loaderData, matches }: Route.MetaArgs) {
  const t = metaDict(matches)
  return [
    { title: pageTitle(t, loaderData?.project?.name || t.pageTitle.project) }
  ]
}

export async function loader({ params }: Route.LoaderArgs) {
  const projectId = params.projectId as string
  // Both calls go through `orThrow`. A raw ApiError does not survive the SSR
  // boundary: React Router serializes it to the client as a plain Error, so the
  // error page rendered the real status on the server and "Error" after
  // hydration — a text mismatch that threw the whole tree away. A thrown
  // Response carries its status across intact.
  const [project, sessions] = await Promise.all([
    // An unknown id must surface as a 404 page, not "unexpected error".
    orThrow(api.getProject(projectId)),
    orThrow(api.listSessions(projectId))
  ])
  return { project, sessions }
}

export function shouldRevalidate({
  currentUrl,
  nextUrl,
  formMethod,
  defaultShouldRevalidate
}: ShouldRevalidateFunctionArgs) {
  if ((!formMethod || formMethod === 'GET')
    && currentUrl.pathname === nextUrl.pathname
    && currentUrl.search !== nextUrl.search) return false
  return defaultShouldRevalidate
}

export default function ProjectDetailPage() {
  const { project, sessions } = useLoaderData<typeof loader>()
  const revalidator = useRevalidator()
  const [editingProject, setEditingProject] = useState<Project | null>(null)

  return (
    <>
      <ProjectOverviewView
        project={project}
        sessions={sessions}
        onEditProject={(p) => setEditingProject(p)}
      />
      <NewProjectModal
        open={!!editingProject}
        project={editingProject ?? undefined}
        onClose={() => setEditingProject(null)}
        onCreated={() => {
          setEditingProject(null)
          revalidator.revalidate()
        }}
        onUpdated={() => {
          setEditingProject(null)
          revalidator.revalidate()
        }}
      />
    </>
  )
}
