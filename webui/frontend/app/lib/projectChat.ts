import type { AgentInput } from './agentProvider'
import type { Project } from './types'

let pendingChat: { project: Project; inputs: AgentInput[] } | undefined

export function prepareProjectChat(project: Project, inputs: AgentInput[]) {
  const chat = { project, inputs }
  pendingChat = chat
  return () => { if (pendingChat === chat) pendingChat = undefined }
}

export function readProjectChat(projectId: string | undefined) {
  return pendingChat?.project.id === projectId ? pendingChat : undefined
}
