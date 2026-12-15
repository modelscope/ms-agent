import { readdirSync, readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import ts from 'typescript'
import { describe, expect, it, vi } from 'vitest'
import { StepDetailRail } from '~/components/messages/StepDetailRail'
import { dictFor, LangProvider } from '~/lib/i18n'
import type { Lang } from '~/lib/i18n'
import type { AgentStep } from '~/lib/agentProvider'

vi.mock('~/components/common/IconButton', () => ({ IconButton: () => null }))
vi.mock('~/assets/icons/jump.svg?react', () => ({ default: () => null }))
vi.mock('~/assets/icons/globe.svg?react', () => ({ default: () => null }))
vi.mock('~/assets/icons/close.svg?react', () => ({ default: () => null }))

const chinesePunctuation = /[：，。；！？、（）【】「」『』《》]/u

function strings(value: unknown): string[] {
  if (typeof value === 'string') return [value]
  return Object.values(value as Record<string, unknown>).flatMap(strings)
}

function renderDetail(lang: Lang, kind: AgentStep['kind'], path: string) {
  return renderToStaticMarkup(
    createElement(LangProvider, {
      initialLang: lang,
      children: createElement(StepDetailRail, {
        step: { kind, meta: { path } },
        onClose: () => {}
      })
    })
  )
}

describe('localized UI punctuation', () => {
  it('keeps Chinese punctuation out of the English dictionary', () => {
    expect(strings(dictFor('en')).filter((text) => chinesePunctuation.test(text))).toEqual([])
  })

  it('keeps UI punctuation in dictionaries rather than component literals', () => {
    const app = fileURLToPath(new URL('../app/', import.meta.url))
    const violations: string[] = []
    for (const entry of readdirSync(app, { recursive: true, withFileTypes: true })) {
      if (!entry.isFile() || !/\.tsx?$/.test(entry.name)) continue
      const path = `${entry.parentPath}/${entry.name}`
      const source = ts.createSourceFile(path, readFileSync(path, 'utf8'), ts.ScriptTarget.Latest, true)
      const visit = (node: ts.Node) => {
        if (
          (ts.isStringLiteralLike(node) ||
            ts.isTemplateHead(node) ||
            ts.isTemplateMiddle(node) ||
            ts.isTemplateTail(node) ||
            ts.isJsxText(node)) &&
          chinesePunctuation.test(node.text)
        ) {
          const { line } = source.getLineAndCharacterOfPosition(node.getStart(source))
          violations.push(`${path.slice(app.length)}:${line + 1}`)
        }
        ts.forEachChild(node, visit)
      }
      visit(source)
    }
    expect(violations).toEqual([])
  })

  for (const lang of ['en', 'zh'] as const) {
    const t = dictFor(lang)
    it.each([
      ['file_read', t.chat.stepFileRead],
      ['file_write', t.chat.stepFileWrite],
      ['file_edit', t.chat.stepFileEdit]
    ] as const)(`renders ${lang} %s detail titles`, (kind, label) => {
      const html = renderDetail(lang, kind, 'report.md')
      expect(html).toContain(`${label}${t.common.colon}report.md`)
      if (lang === 'en') expect(html).not.toMatch(chinesePunctuation)
    })
  }

  it('preserves punctuation in user paths in English mode', () => {
    const path = '目录/（草稿）：说明.md'
    expect(renderDetail('en', 'file_read', path)).toContain(`Read: ${path}`)
  })

  it('formats separators and hints for each language', () => {
    const en = dictFor('en')
    const zh = dictFor('zh')
    expect(['A', 'B'].join(en.common.listSeparator)).toBe('A, B')
    expect(['A', 'B'].join(zh.common.listSeparator)).toBe('A、B')
    expect(en.common.parenthesized.replace('{text}', en.followUp.reorderHint)).toBe('(Drag to reorder)')
    expect(zh.common.parenthesized.replace('{text}', zh.followUp.reorderHint)).toBe('（拖动调整顺序）')
  })

  it('localizes complete deletion prompts and preserves file names', () => {
    const en = dictFor('en')
    const zh = dictFor('zh')
    const name = '（草稿）$&.md'
    expect(en.workspace.deleteConfirm
      .replace('{type}', en.workspace.fileLabel)
      .replace('{name}', () => name)).toBe(`Delete file "${name}"?`)
    expect(zh.workspace.deleteConfirm
      .replace('{type}', zh.workspace.folderLabel)
      .replace('{name}', () => name)).toBe(`确认删除文件夹“${name}”？`)
    expect(en.workspace.deleteManyConfirm.replace('{count}', '2')).toBe('Delete 2 selected items?')
    expect(zh.workspace.deleteManyConfirm.replace('{count}', '2')).toBe('确认删除 2 项？')
  })
})
