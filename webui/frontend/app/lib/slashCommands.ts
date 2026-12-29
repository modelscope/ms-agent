// Only actions with WebUI-specific semantics belong here. Other input, including
// inline skill invocations and SDK commands, follows the usual chat path.
const slashCommands = [
  { name: 'branch', alias: 'fork' },
  { name: 'context' },
  { name: 'compact', alias: 'compress' },
  { name: 'new' }
] as const

export type SlashCommand = typeof slashCommands[number]['name']

export function matchCommand(text: string): SlashCommand | undefined {
  const token = /^\s*\/(\S+)/.exec(text)?.[1].toLowerCase()
  if (!token) return
  return slashCommands.find(item =>
    token === item.name || ('alias' in item && token === item.alias)
  )?.name
}

export function slashSuggestions<T extends { value: string }>(text: string, skills: T[], includeCommands: boolean) {
  // A second slash in the same word belongs to a path or URL. Never replace
  // its last component with a skill when the user presses Enter.
  const match = /(?:^|\s)\/([^\s/]*)$/.exec(text)
  if (!match) return []
  const query = match[1].toLowerCase()
  const matches = skills.filter(skill => skill.value.toLowerCase().includes(query))
  if (!includeCommands || !text.startsWith('/') || match.index !== 0) return matches
  const commands = slashCommands
    .filter(item => item.name.startsWith(query) || ('alias' in item && item.alias.startsWith(query)))
    .map(item => ({
      kind: 'command' as const, name: item.name, label: '/' + item.name,
      alias: 'alias' in item ? '/' + item.alias : undefined
    }))
  return [...commands, ...matches]
}

export function standaloneCommand(text: string, hasExtras: boolean) {
  return !hasExtras && /^[ \t]*\/\S+[ \t]*$/.test(text)
}

/** Enter submits a fully typed command unless the user chose a menu item. */
export function slashCompletion<T>(items: readonly T[], selection: number | null, command?: SlashCommand) {
  if (command && selection === null) return
  return items[selection ?? 0]
}
