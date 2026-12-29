import type { AgentPart } from '~/lib/agentProvider'
import type { ChatMessageItem } from './MessageList'

export type TextPart = Extract<AgentPart, { kind: 'text' }>

type StepPart = Extract<AgentPart, { kind: 'step' }>

export interface TurnSplit {
  /** The user stopped the turn or compression prevented it from finishing. */
  interrupted: boolean
  /** The tool-call loop closed (SDK `loop_end`) → the turn has a final summary
   * and its process history folds into a collapsible card. An interrupted turn
   * never reaches this state: its partial work stays flat and visible. */
  loopDone: boolean
  /** Ordered work for this turn, including its automatic compactions. */
  processParts: AgentPart[]
  /** The turn's final answer: its trailing text block, once the loop is done. */
  summary: TextPart | null
  /** Separate actions after the reply, including legacy post-answer notices. */
  trailingNotices: StepPart[]
}

export function isCompaction(part: AgentPart): part is StepPart {
  return part.kind === 'step' && part.step.kind === 'context_compaction'
}

export function isAutoCompactionStop(part: AgentPart): boolean {
  return isCompaction(part) && part.step.meta.trigger === 'auto' && part.step.meta.status === 'cancelled'
}

/** /branch must not silently fall back to an older reply after an interruption. */
export function latestForkPoint(items: readonly ChatMessageItem[]): number | undefined {
  for (let i = items.length - 1; i >= 0; i--) {
    const { message, status } = items[i]
    if (message.role !== 'assistant') continue
    if (status === 'loading' || status === 'updating' || isTurnInterrupted(message.parts ?? [])) return
    return message.forkAfterSeq
  }
}

// A failed automatic attempt is terminal only if the agent did not continue.
// Manual actions may share its history row and never alter the turn's outcome.
export function isTurnInterrupted(parts: AgentPart[]): boolean {
  if (parts.some(p => p.kind === 'interrupted')) return true
  for (let i = parts.length - 1; i >= 0; i--) {
    const part = parts[i]
    if (part.kind === 'error' || part.kind === 'notice' ||
      (part.kind === 'step' && part.step.kind === 'decision')) continue
    if (!isCompaction(part)) return false
    const { trigger, status } = part.step.meta
    if (trigger === 'manual') continue
    return status === 'blocked' || status === 'failed' || status === 'cancelled'
  }
  return false
}

/**
 * Split one assistant turn into its process history and its final summary.
 *
 * The summary is the turn's TRAILING text block — the reply the tool-call loop
 * ended on (`loop_end` fires right after it). It is only split out once the
 * loop is done. During streaming or after interruption, partial work stays
 * visible and there is no final answer to copy.
 */
export function splitTurn(source: AgentPart[], streaming: boolean): TurnSplit {
  const parts = source.filter(p => p.kind !== 'notice' || p.code !== 'mcp_unavailable')
  if (streaming) {
    const interrupted = parts.some(p => p.kind === 'interrupted')
    return { interrupted, loopDone: false, processParts: parts, summary: null, trailingNotices: [] }
  }

  const interrupted = isTurnInterrupted(parts)
  let summaryIdx = parts.length - 1
  // A finish check can be emitted after the last text (e.g. a fallback).
  while (summaryIdx >= 0) {
    const part = parts[summaryIdx]
    if (!(part.kind === 'step' && part.step.kind === 'decision') && !isCompaction(part)) break
    summaryIdx--
  }
  const last = parts[summaryIdx]
  const summary = !interrupted && last?.kind === 'text' && last.text ? last : null
  const processParts: AgentPart[] = []
  const trailingNotices: StepPart[] = []
  for (const [index, part] of parts.entries()) {
    if (summary && index === summaryIdx) continue
    if (isCompaction(part)) {
      const { trigger } = part.step.meta
      // Older logs omit the trigger. Keep their post-answer notices visible.
      if (trigger === 'manual' || (!trigger && summary && index > summaryIdx)) {
        trailingNotices.push(part)
        continue
      }
    }
    processParts.push(part)
  }
  return { interrupted, loopDone: !interrupted, processParts, summary, trailingNotices }
}
