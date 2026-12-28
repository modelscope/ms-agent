import { createElement, type ComponentProps, type ReactElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { beforeEach, expect, it, vi } from 'vitest'

const ui = vi.hoisted(() => ({ href: '1.md', anchor: undefined as ReactElement<ComponentProps<'a'>> | undefined }))
vi.mock('react/jsx-dev-runtime', async original => {
  const runtime = await original<typeof import('react/jsx-dev-runtime')>()
  return { ...runtime, jsxDEV: (...args: Parameters<typeof runtime.jsxDEV>) => {
    const node = runtime.jsxDEV(...args)
    if (args[0] === 'a') ui.anchor = node as ReactElement<ComponentProps<'a'>>
    return node
  } }
})
vi.mock('@ant-design/x-markdown', () => ({ XMarkdown: ({ components }: {
  components: { a: React.ComponentType<{ href: string; children: string }> }
}) => createElement(components.a, { href: ui.href, children: '1.md' }) }))
vi.mock('@ant-design/x-markdown/plugins/Latex', () => ({ default: () => [] }))
vi.mock('@ant-design/x', () => ({ CodeHighlighter: () => null, Mermaid: () => null }))
vi.mock('~/lib/theme', () => ({ useTheme: () => ({ theme: 'light' }) }))
vi.mock('~/lib/workspaceFiles', () => ({ useWorkspaceProjectId: () => 'chat-project' }))
vi.mock('~/components/common/WorkspaceFilePreview', () => ({ WorkspaceFilePreview: () => null }))
vi.mock('~/assets/icons/copy.svg?react', () => ({ default: () => null }))
import { Markdown } from '~/components/common/Markdown'

function render(props: Partial<ComponentProps<typeof Markdown>> = {}) {
  const onOpenFile = vi.fn()
  renderToStaticMarkup(createElement(Markdown, { content: '', onOpenFile, ...props }))
  const event = { button: 0, ctrlKey: false, metaKey: false, altKey: false, shiftKey: false,
    preventDefault: vi.fn() }
  return { onOpenFile, event, anchor: ui.anchor! }
}
beforeEach(() => { ui.href = '1.md'; ui.anchor = undefined })

it('opens document-relative links inside the workspace and follows a moved document base', () => {
  for (const path of ['2.md', 'docs/2.md', 'moved/docs/2.md']) {
    const test = render({ file: { projectId: 'preview-project', path } })
    const target = path.replace('2.md', '1.md')
    expect(test.anchor.props.href).toBe(`/api/projects/preview-project/workspace/raw/${target}`)
    test.anchor.props.onClick!(test.event as never)
    expect(test.event.preventDefault).toHaveBeenCalledOnce()
    expect(test.onOpenFile).toHaveBeenCalledExactlyOnceWith(target)
  }
})

it('resolves an api directory in documents but leaves API links in chat alone', () => {
  ui.href = '/api/reference.md'
  const doc = render({ file: { projectId: 'p', path: 'docs/index.md' } })
  expect(doc.anchor.props.href).toBe('/api/projects/p/workspace/raw/api/reference.md')
  doc.anchor.props.onClick!(doc.event as never)
  expect(doc.onOpenFile).toHaveBeenCalledWith('api/reference.md')
  expect(render({ workspace: true }).anchor.props.href).toBe(ui.href)
})

it('keeps chat references workspace-root relative', () => {
  ui.href = './docs/1.md'
  const test = render({ workspace: true })
  expect(test.anchor.props.href).toBe('/api/projects/chat-project/workspace/raw/docs/1.md')
  test.anchor.props.onClick!(test.event as never)
  expect(test.onOpenFile).toHaveBeenCalledExactlyOnceWith('docs/1.md')
})

it('does not intercept external links, invalid paths, or modified clicks', () => {
  for (const href of ['https://example.com/1.md', '../../1.md']) {
    ui.href = href
    const test = render({ file: { projectId: 'preview-project', path: 'docs/2.md' } })
    test.anchor.props.onClick!(test.event as never)
    expect(test.event.preventDefault).not.toHaveBeenCalled()
    expect(test.onOpenFile).not.toHaveBeenCalled()
  }
  ui.href = '1.md'
  const test = render({ file: { projectId: 'preview-project', path: 'docs/2.md' } })
  for (const modifiers of [{ ctrlKey: true }, { metaKey: true }, { altKey: true }, { shiftKey: true }, { button: 1 }]) {
    test.anchor.props.onClick!({ ...test.event, ...modifiers } as never)
  }
  expect(test.event.preventDefault).not.toHaveBeenCalled()
  expect(test.onOpenFile).not.toHaveBeenCalled()
})
