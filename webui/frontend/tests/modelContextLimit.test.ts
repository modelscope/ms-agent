import { createRequire } from 'node:module'
import { dirname } from 'node:path'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import type { ComponentProps } from 'react'
import type { FormItemProps, InputNumberProps } from 'antd'
import { describe, expect, it, vi } from 'vitest'
import { ModelEditModal } from '~/components/models/ModelEditModal'
import { LangProvider } from '~/lib/i18n'
import type { Lang } from '~/lib/i18n'

const captured = vi.hoisted(() => ({
  field: null as FormItemProps | null,
  input: null as InputNumberProps | null
}))

vi.mock('~/components/common/CodeEditor', () => ({ CodeEditor: () => null }))
vi.mock('~/components/models/ModelCapabilities', () => ({
  effortLabel: (value: string) => value,
  thinkingHint: () => ''
}))
vi.mock('antd', async (importOriginal) => {
  const actual = await importOriginal<typeof import('antd')>()
  return {
    ...actual,
    Modal: ({ children }: ComponentProps<typeof actual.Modal>) => children,
    Form: Object.assign(
      (props: ComponentProps<typeof actual.Form>) => createElement(actual.Form, props),
      actual.Form,
      {
        Item: (props: FormItemProps) => {
          if (props.name === 'context_limit') captured.field = props
          return createElement(actual.Form.Item, props)
        }
      }
    ),
    InputNumber: (props: InputNumberProps) => {
      captured.input = props
      return createElement(actual.InputNumber, props)
    }
  }
})

const require = createRequire(import.meta.url)
const formPath = require.resolve('@rc-component/form', {
  paths: [dirname(require.resolve('antd'))]
})
const { validateRules } = require(`${dirname(formPath)}/utils/validateUtil.js`) as {
  validateRules: (
    path: string[], value: unknown, rules: NonNullable<FormItemProps['rules']>,
    options: object, validateFirst: boolean
  ) => Promise<{ errors: string[] }[]>
}

function renderEditor(lang: Lang) {
  captured.field = null
  captured.input = null
  renderToStaticMarkup(createElement(LangProvider, {
    initialLang: lang,
    children: createElement(ModelEditModal, {
      open: true, defaultProvider: null, model: null, providers: [],
      onClose: () => {}, onSaved: () => {}
    })
  }))
  expect(captured.field).not.toBeNull()
  expect(captured.input).not.toBeNull()
}

async function errorsFor(value: number | null) {
  const result = await validateRules(
    ['context_limit'], value, captured.field!.rules!, {}, false
  ).catch((errors: { errors: string[] }[]) => errors)
  return result.flatMap((entry) => entry.errors)
}

describe('model context limit validation', () => {
  it('lets Form validate the entered number instead of retaining the last in-range value', () => {
    renderEditor('en')
    expect(captured.input!.min).toBeUndefined()
    expect(captured.input!.max).toBeUndefined()
    expect(captured.input!['aria-valuemin']).toBe(1024)
    expect(captured.input!['aria-valuemax']).toBe(100_000_000)
  })

  it.each(['en', 'zh'] as const)('reports an out-of-range draft in %s', async (lang) => {
    renderEditor(lang)
    const errors = await errorsFor(1023)
    expect(errors).toHaveLength(1)
    expect(errors[0]).toContain('1,024')
    expect(errors[0]).toContain('100,000,000')
    expect(errors[0]).toContain(lang === 'en' ? 'context token limit' : '上下文 token 限制')
  })

  it('rejects a value above the maximum', async () => {
    renderEditor('en')
    expect(await errorsFor(100_000_001)).toHaveLength(1)
  })

  it.each([1024, 200_000, 100_000_000, null])('accepts the boundary, saved budget, or default: %s', async (value) => {
    renderEditor('en')
    expect(await errorsFor(value)).toEqual([])
  })
})
