import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import en from '~/lib/locales/en.json'

const state = vi.hoisted(() => ({
  projectId: 'project one' as string | null,
  exists: true,
  links: [] as { href?: string; onClick: (event: any) => void }[],
  buttons: [] as { onClick: () => void }[],
  images: [] as { preview?: boolean; src?: string }[]
}))
vi.mock('react/jsx-dev-runtime', async (importOriginal) => {
  const original = await importOriginal<typeof import('react/jsx-dev-runtime')>()
  return {
    ...original,
    jsxDEV: (...args: Parameters<typeof original.jsxDEV>) => {
      const props = args[1] as (typeof state.links)[number]
      if (args[0] === 'a' && typeof props?.onClick === 'function') state.links.push(props)
      return original.jsxDEV(...args)
    }
  }
})
vi.mock('~/lib/workspaceFiles', () => ({
  useWorkspaceProjectId: () => state.projectId,
  useFileExists: () => state.exists
}))
vi.mock('~/lib/theme', () => ({ useTheme: () => ({ theme: 'light' }) }))
vi.mock('~/lib/i18n', () => ({ useT: () => ({ t: en }) }))
vi.mock('~/assets/icons/copy.svg?react', () => ({ default: () => null }))
vi.mock('~/assets/icons/jump.svg?react', () => ({ default: () => null }))
vi.mock('@ant-design/x-markdown', () => import('@ant-design/x-markdown/es/index.js'))
vi.mock('@ant-design/x-markdown/es/XMarkdown/core/Renderer.js', async (importOriginal) => {
  const { default: Renderer } = await importOriginal<typeof import('@ant-design/x-markdown/es/XMarkdown/core/Renderer.js')>()
  const { createRequire } = await import('node:module')
  const require = createRequire(import.meta.url)
  const { default: parseHtml } = createRequire(require.resolve('@ant-design/x-markdown'))('html-react-parser')
  // Node has no DOM for sanitization; exercise the real parser and component mapping.
  Renderer.prototype.processHtml = function (html: string) {
    const renderer = this as any
    return parseHtml(html, {
      replace: renderer.createReplaceElement(renderer.detectUnclosedTags(html), { current: 0, tagIndexes: {} })
    })
  }
  return { default: Renderer }
})
vi.mock('@ant-design/x-markdown/es/XMarkdown/hooks/index.js', () => ({ useStreaming: (content: string) => content }))
vi.mock('@ant-design/x', () => ({ CodeHighlighter: () => null, Mermaid: () => null }))
vi.mock('@ant-design/x-markdown/plugins/Latex', () => ({ default: () => [] }))
vi.mock('react-syntax-highlighter/dist/esm/styles/prism', () => ({ oneDark: {} }))
vi.mock('antd', async (importOriginal) => {
  const original = await importOriginal<typeof import('antd')>()
  return {
    ...original,
    Image: (props: any) => {
      state.images.push(props)
      return createElement('img', { src: props.src, alt: props.alt })
    },
    Button: (props: any) => {
      state.buttons.push(props)
      return createElement('button', { onClick: props.onClick, 'aria-label': props['aria-label'] })
    },
    Tooltip: ({ children }: { children: React.ReactNode }) => children
  }
})
vi.mock('~/components/common/FileCard', () => ({
  FileCard: ({ name, deleted, note }: { name: string; deleted?: boolean; note?: string }) =>
    createElement('div', { 'data-file': name, 'data-deleted': !!deleted }, name, note)
}))

import { Markdown } from '~/components/common/Markdown'
import { makeRefResolver } from '~/lib/previewRefs'

beforeEach(() => {
  state.projectId = 'project one'
  state.exists = true
  state.links = []
  state.buttons = []
  state.images = []
})

function render(content: string, props: Partial<Parameters<typeof Markdown>[0]> = {}) {
  return renderToStaticMarkup(createElement(Markdown, { content, workspace: true, ...props }))
}
function click(modifiers = {}) {
  return { button: 0, ctrlKey: false, metaKey: false, shiftKey: false, altKey: false,
    preventDefault: vi.fn(), ...modifiers }
}

describe('workspace Markdown preview', () => {
  it('renders a relative image through the current project raw route', () => {
    const onOpenFile = vi.fn()
    const html = render('![image.png](./image.png)', { onOpenFile })
    expect(html).toContain('src="/api/projects/project%20one/workspace/raw/image.png"')
    expect(html).toContain('alt="image.png"')
    expect(html).toContain('msa-md-paragraph')
    expect(html).not.toContain('<p>')
    expect(state.images).toEqual([expect.objectContaining({ preview: true })])
    state.buttons[0].onClick()
    expect(onOpenFile).toHaveBeenCalledExactlyOnceWith('image.png')
  })

  it('normalizes nested paths and preserves encoded names and URL suffixes', () => {
    const html = render('![图片](./images/../images/图片%20一.png?v=2#preview)')
    expect(html).toContain('src="/api/projects/project%20one/workspace/raw/images/%E5%9B%BE%E7%89%87%20%E4%B8%80.png?v=2#preview"')
    expect(html).toContain('alt="图片"')
  })

  it.each([['mp4', 'video'], ['mp3', 'audio']])('plays %s references with native controls', (ext, tag) => {
    const html = render(`![media](./media.${ext})`)
    expect(html).toContain(`<${tag}`)
    expect(html).toContain(`src="/api/projects/project%20one/workspace/raw/media.${ext}"`)
    expect(html).toContain('controls=""')
    expect(state.images).toHaveLength(0)
  })

  it.each([['audio', 'wav'], ['video', 'mp4']])('preserves native controls on raw %s tags', (tag, ext) => {
    const html = render(`<${tag} controls src="user_files/repo.${ext}"></${tag}>`)
    expect(html).toContain(`<${tag}`)
    expect(html).toContain(`src="/api/projects/project%20one/workspace/raw/user_files/repo.${ext}"`)
    expect(html).toContain('controls=""')
    expect(html).toContain('class="max-w-full')
  })

  it.each([
    'https://example.com/image.png', '//example.com/image.png',
    'data:image/png;base64,AA==', 'blob:preview',
    '/api/projects/other/workspace/raw/image.png'
  ])('leaves non-workspace image source %s unchanged', (src) => {
    const html = render(`![image](${src})`)
    expect(html).toContain(`src="${src}"`)
    expect(state.images).toHaveLength(0)
    expect(state.buttons).toHaveLength(0)
  })

  it.each(['../outside.png', '%2e%2e/outside.png', 'images/%2foutside.png', 'bad%zz.png'])
    ('does not send invalid local image %s to the SPA route', (src) => {
      const html = render(`![image](${src})`)
      expect(html).not.toContain('src=')
      expect(state.images).toHaveLength(0)
    })

  it('does not request a workspace URL before the project is known', () => {
    state.projectId = null
    expect(render('![image](./image.png)')).not.toContain('src=')
    expect(render('[file](./file.md)')).not.toContain('href=')
  })

  it('does not reuse another project URL after changing workspaces', () => {
    expect(render('![image](./image.png)')).toContain('/projects/project%20one/')
    state.projectId = 'project two'
    const html = render('![image](./image.png)')
    expect(html).toContain('/projects/project%20two/')
    expect(html).not.toContain('/projects/project%20one/')
  })

  it('renders a file card for non-media image syntax', () => {
    const onOpenFile = vi.fn()
    const html = render('![report](./docs/report.md)', { onOpenFile })
    expect(html).toContain('data-file="report.md"')
    expect(html).toContain('msa-md-file-card')
    expect(html).toContain('href="/api/projects/project%20one/workspace/raw/docs/report.md"')
    expect(state.images).toHaveLength(0)
    const event = click()
    state.links[0].onClick(event)
    expect(event.preventDefault).toHaveBeenCalledOnce()
    expect(onOpenFile).toHaveBeenCalledExactlyOnceWith('docs/report.md')
  })

  it('opens ordinary local file links in the workspace rail', () => {
    const onOpenFile = vi.fn()
    const html = render('[report](./docs/report.md#summary)', { onOpenFile })
    expect(html).toContain('href="/api/projects/project%20one/workspace/raw/docs/report.md#summary"')
    const event = click()
    state.links[0].onClick(event)
    expect(onOpenFile).toHaveBeenCalledExactlyOnceWith('docs/report.md')
    expect(event.preventDefault).toHaveBeenCalledOnce()
  })

  it.each([{ ctrlKey: true }, { metaKey: true }, { shiftKey: true }, { altKey: true }, { button: 1 }])
    ('preserves browser modified-click navigation %j', (modifiers) => {
      const onOpenFile = vi.fn()
      render('[report](./report.md)', { onOpenFile })
      const event = click(modifiers)
      state.links[0].onClick(event)
      expect(onOpenFile).not.toHaveBeenCalled()
      expect(event.preventDefault).not.toHaveBeenCalled()
    })

  it('preserves external links and does not intercept their clicks', () => {
    const onOpenFile = vi.fn()
    const html = render('[external](https://example.com/docs)', { onOpenFile })
    expect(html).toContain('href="https://example.com/docs"')
    expect(html).toContain('target="_blank"')
    expect(html).toContain('rel="noopener noreferrer"')
    const event = click()
    state.links[0].onClick(event)
    expect(onOpenFile).not.toHaveBeenCalled()
    expect(event.preventDefault).not.toHaveBeenCalled()
  })

  it('does not nest links or workspace controls inside a linked image', () => {
    const onOpenFile = vi.fn()
    const html = render('[![image](./image.png)](./report.md)', { onOpenFile })
    expect(html.match(/<a /g)).toHaveLength(1)
    expect(state.images).toEqual([expect.objectContaining({ preview: false })])
    expect(state.buttons).toHaveLength(0)
  })

  it('does not nest links for a linked file card', () => {
    const html = render('[![report](./report.md)](./report.md)')
    expect(html.match(/<a /g)).toHaveLength(1)
    expect(html).toContain('data-file="report.md"')
  })

  it('uses the existing deleted-file card instead of fetching missing media', () => {
    state.exists = false
    const html = render('![image](./image.png)', { onOpenFile: vi.fn() })
    expect(html).toContain('data-deleted="true"')
    expect(html).toContain(en.home.fileDeleted)
    expect(html).not.toContain('src=')
    expect(state.buttons).toHaveLength(0)
  })

  it('maps completed image syntax when streaming is enabled', () => {
    expect(render('![image](./image.png)', { streaming: true })).toContain('/workspace/raw/image.png')
  })

  it('preserves document-relative rendering outside conversation mode', () => {
    const html = render('![image](./image.png)', { workspace: false,
      resolveRef: makeRefResolver('docs/readme.md', path => `/skill/raw/${path}`) })
    expect(html).toContain('<p>')
    expect(html).toContain('src="/skill/raw/docs/image.png"')
    expect(state.images).toHaveLength(0)
  })
})
