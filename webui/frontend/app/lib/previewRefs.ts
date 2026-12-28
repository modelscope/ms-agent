/**
 * Rewriting the relative references inside a previewed document.
 *
 * A markdown file is rendered by us, so its `![](./img/a.png)` would resolve
 * against the SPA route the user happens to be on and 404. Each reference is
 * resolved against the document's OWN path instead, then handed to a URL
 * builder for the raw-bytes route it really lives at.
 *
 * HTML previews need none of this: they run inside an iframe pointed at that
 * same raw route, so the browser resolves their references itself.
 */

/** References that must be left exactly as written: absolute URLs, protocol
 * relative URLs, data/blob payloads, in-page anchors and empty values. */
export function isExternalRef(ref: string): boolean {
  return (
    ref === '' ||
    ref.startsWith('#') ||
    ref.startsWith('//') ||
    /^[a-z][a-z0-9+.-]*:/i.test(ref)
  )
}

/**
 * Resolve `ref` as written inside the file at `base` into a path relative to
 * the file tree's root. Returns null when the reference is not ours to rewrite
 * (external, or climbing out of the root).
 *
 * A leading `/` counts as root-relative: inside a previewed document the site
 * root means nothing, so it is the file tree the author meant.
 */
export function resolveFileRef(base: string, ref: string): { path: string; suffix: string } | null {
  if (isExternalRef(ref)) return null
  const cut = ref.search(/[?#]/)
  const suffix = cut === -1 ? '' : ref.slice(cut)
  const rawPath = cut === -1 ? ref : ref.slice(0, cut)
  if (!rawPath) return null

  const out = rawPath.startsWith('/') ? [] : base.split('/').slice(0, -1)
  for (const rawSegment of rawPath.split('/')) {
    let segment: string
    try {
      segment = decodeURIComponent(rawSegment)
    } catch {
      return null
    }
    if (/[/\\\u0000-\u001f\u007f]/.test(segment)) return null
    if (segment === '' || segment === '.') continue
    if (segment === '..') {
      if (!out.length) return null
      out.pop()
      continue
    }
    out.push(segment)
  }
  return out.length ? { path: out.join('/'), suffix } : null
}

export function resolveRef(base: string, ref: string): string | null {
  const file = resolveFileRef(base, ref)
  return file ? file.path + file.suffix : null
}

/**
 * `(ref) => url` for the document at `base`, mapping every in-tree reference
 * through `rawUrl`. Undefined for references to leave untouched.
 */
export function makeRefResolver(
  base: string,
  rawUrl: (path: string) => string
): (ref: string) => string | undefined {
  return (ref) => {
    const file = resolveFileRef(base, ref)
    return file ? rawUrl(file.path) + file.suffix : undefined
  }
}
