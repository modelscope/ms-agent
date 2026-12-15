import { readFileSync } from 'node:fs'
import ts from 'typescript'
import { describe, expect, it } from 'vitest'

const css = readFileSync(new URL('../app/app.css', import.meta.url), 'utf8')

describe('keyboard focus styles', () => {
  it('uses an inset brand outline by default instead of the foreground colour', () => {
    expect(css).toMatch(/:focus-visible\s*\{\s*outline: 2px solid var\(--msa-text-brand1\);\s*outline-offset: -2px;/)
  })

  it('only overrides non-brand button colours and separates the outline from a same-colour fill', () => {
    expect(css).toContain('.ant-btn:not(.ant-btn-color-default):not(.ant-btn-color-primary):focus-visible {\n    outline-color: var(--ant-btn-color-base, var(--msa-text-brand1));')
    expect(css).toContain('.ant-btn:not(.ant-btn-color-default).ant-btn-variant-solid:focus-visible {\n    outline-offset: -3px;\n    box-shadow: inset 0 0 0 4px currentColor;')
  })

  it('removes the outer focus frames from both tree focus targets', () => {
    const tree = readFileSync(new URL('../app/components/common/FolderTree.css', import.meta.url), 'utf8')
    expect(tree).toContain('.ft-container:focus-visible,\n.folder-tree .ant-tree-list:focus-visible {\n    outline: none;')
  })

  it('keeps slider and attachment focus indicators inset and on-theme', () => {
    const slider = readFileSync(new URL('../app/components/common/ModelSelector.css', import.meta.url), 'utf8')
    const attachment = readFileSync(new URL('../app/components/messages/UserBubble.tsx', import.meta.url), 'utf8')
    expect(slider).toMatch(/\.msel-thinking-levels:has\(\.msel-thinking-range:focus-visible\)\s*\{[^}]*outline-offset: -2px;/)
    expect(attachment).toContain('className="group/filecard min-w-0 cursor-pointer rounded-xl"')
  })
})

describe('destructive confirmation focus', () => {
  it.each([
    ['components/session/SessionRightRail.tsx', 4],
    ['components/layout/Sidebar.tsx', 2],
    ['components/resources/SkillsFromLocalModal.tsx', 2],
    ['components/resources/McpJsonModal.tsx', 1],
    ['components/project/NewProjectModal.tsx', 1],
    ['lib/documentConflict.ts', 1]
  ] as const)('defaults confirmation dialogs to cancel in %s', (file, count) => {
    const text = readFileSync(new URL(`../app/${file}`, import.meta.url), 'utf8')
    const source = ts.createSourceFile(file, text, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
    const configurations: ts.ObjectLiteralExpression[] = []
    const visit = (node: ts.Node) => {
      if (ts.isCallExpression(node) && node.expression.getText(source) === 'modal.confirm') {
        const configuration = node.arguments[0]
        expect(configuration && ts.isObjectLiteralExpression(configuration)).toBe(true)
        configurations.push(configuration as ts.ObjectLiteralExpression)
      }
      ts.forEachChild(node, visit)
    }
    visit(source)
    expect(configurations).toHaveLength(count)
    for (const configuration of configurations) {
      const focusable = configuration.properties.find((property) => property.name?.getText(source) === 'focusable')
      expect(focusable && ts.isPropertyAssignment(focusable)).toBe(true)
      const value = (focusable as ts.PropertyAssignment).initializer
      expect(ts.isObjectLiteralExpression(value)).toBe(true)
      const autoFocus = (value as ts.ObjectLiteralExpression).properties.find((property) => property.name?.getText(source) === 'autoFocusButton')
      expect(autoFocus && ts.isPropertyAssignment(autoFocus)).toBe(true)
      const button = (autoFocus as ts.PropertyAssignment).initializer
      expect(ts.isStringLiteral(button) && button.text).toBe('cancel')
    }
  })
})
