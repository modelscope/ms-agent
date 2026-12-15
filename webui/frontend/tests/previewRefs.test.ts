import { describe, expect, it } from 'vitest'
import { api } from '~/lib/api'
import { makeRefResolver, resolveFileRef, resolveRef } from '~/lib/previewRefs'

const rawUrl = (path: string) => api.workspaceFileRawUrl('project one', path)

describe('workspace file references', () => {
  it.each([
    ['./image.png', 'image.png'],
    ['images/image.png', 'images/image.png'],
    ['/images/image.png', 'images/image.png'],
    ['images/../image.png', 'image.png'],
    ['images/%2e%2e/image.png', 'image.png'],
    ['./图片%20一.png', '图片 一.png'],
    ['./image%23one.png', 'image#one.png'],
    ['./image%3Fone.png', 'image?one.png'],
    ['./100%25.png', '100%.png']
  ])('resolves %s from the workspace root', (ref, path) => {
    expect(resolveFileRef('', ref)).toEqual({ path, suffix: '' })
    expect(makeRefResolver('', rawUrl)(ref)).toBe(rawUrl(path))
  })

  it.each([
    '', '#heading', '?download=1', 'https://example.com/image.png',
    '//example.com/image.png', 'data:image/png;base64,AA==', 'blob:preview',
    'file:///tmp/image.png', '../image.png', '%2e%2e/image.png',
    'images/../../image.png', 'images/%2fimage.png', 'images/%5cimage.png',
    'images\\image.png', 'image%00.png', 'image%0a.png', 'bad%zz.png'
  ])('does not resolve external or invalid reference %s', (ref) => {
    expect(resolveFileRef('', ref)).toBeNull()
    expect(makeRefResolver('', rawUrl)(ref)).toBeUndefined()
  })

  it('preserves query and fragment outside the encoded filename', () => {
    expect(resolveFileRef('', './images/image%20one.png?v=2#preview')).toEqual({
      path: 'images/image one.png', suffix: '?v=2#preview'
    })
    expect(makeRefResolver('', rawUrl)('./images/image%20one.png?v=2#preview'))
      .toBe('/api/projects/project%20one/workspace/raw/images/image%20one.png?v=2#preview')
  })

  it('retains document-relative resolution for existing file previews', () => {
    expect(resolveRef('docs/readme.md', '../images/one.png')).toBe('images/one.png')
    expect(makeRefResolver('docs/readme.md', rawUrl)('./one.png#preview'))
      .toBe('/api/projects/project%20one/workspace/raw/docs/one.png#preview')
    expect(resolveFileRef('docs/readme.md', '../../one.png')).toBeNull()
  })
})
