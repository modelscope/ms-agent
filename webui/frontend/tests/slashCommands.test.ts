import { expect, it } from 'vitest'
import { matchCommand, slashCompletion, slashSuggestions, standaloneCommand } from '~/lib/slashCommands'

const skills = [{ kind: 'skill', value: '/new' }, { kind: 'skill', value: '/check' }]

it.each([
  ['/br', '/branch', 'branch'], ['/FORK', '/branch', 'branch'],
  ['/compress', '/compact', 'compact'], ['/context', '/context', 'context']
])('offers %s once and resolves the completed command', (query, label, name) => {
  expect(slashSuggestions(query, skills, true)).toMatchObject([{ label }])
  expect(matchCommand(query)).toBe(query === '/br' ? undefined : name)
  expect(matchCommand(label)).toBe(name)
})

it('completes a prefix but lets an explicit skill selection override an exact command on Enter', () => {
  const items = slashSuggestions('/new', skills, true)
  expect(slashCompletion(slashSuggestions('/ne', skills, true), null)).toMatchObject({ kind: 'command', name: 'new' })
  expect(slashCompletion(items, null, matchCommand('/new'))).toBeUndefined()
  expect(slashCompletion(items, 1, matchCommand('/new'))).toBe(skills[0])
})

it('limits commands to the start of a draft in an existing chat', () => {
  expect(slashSuggestions('use /new', skills, true)).toEqual([skills[0]])
  expect(slashSuggestions('/new', skills, false)).toEqual([skills[0]])
  expect(matchCommand('use /new')).toBeUndefined()
})

it.each(['/tmp/check', 'https://example.com/new', '/new/file', 'word/check'])(
  'does not turn %s into a command or a skill on Enter', text => {
    expect(slashSuggestions(text, skills, true)).toEqual([])
    expect(matchCommand(text)).toBeUndefined()
  }
)

it('recognizes mixed drafts for local rejection without consuming text, files or skill tags', () => {
  expect(matchCommand('  /new please')).toBe('new')
  expect(standaloneCommand('/new please', false)).toBe(false)
  expect(standaloneCommand('/fork\n', false)).toBe(false)
  expect(standaloneCommand('/compact', true)).toBe(false)
  expect(standaloneCommand(' /NEW ', false)).toBe(true)
  expect(matchCommand('/newspaper')).toBeUndefined()
  expect(matchCommand('/help')).toBeUndefined()
})
