import { dictFor, type Dict } from '~/lib/i18n'
import type { Session } from '~/lib/types'

export function sessionTitle(dict: Dict, session?: Pick<Session, 'id' | 'title'> | null): string {
  return !session?.title || session.title === `Session ${session.id.slice(0, 6)}`
    ? dict.pageTitle.session
    : session.title
}

/**
 * Localized document titles, resolved inside route `meta` functions.
 *
 * `meta` runs outside React (no LangProvider), so the language comes from the
 * ROOT match's loader data (`initialLang` — the cookie, else the browser's
 * Accept-Language), the very same value the UI renders with, so the title and
 * the page never disagree.
 *
 * Typed loosely on purpose: every route's generated `Route.MetaArgs["matches"]`
 * is a different tuple, and all we need from it is the root match's
 * `initialLang`.
 */
export function metaDict(
  matches: readonly ({ id?: string; loaderData?: unknown } | undefined)[]
): Dict {
  const root = matches.find((m) => m?.id === 'root')
  const lang = (root?.loaderData as { initialLang?: string } | undefined)
    ?.initialLang
  return dictFor(lang)
}

/**
 * Build a document title: context-specific parts first (most specific →
 * least), always suffixed with the product name, e.g.
 * `Fix login bug · My project · MS Agent`. Blank parts are dropped, so a
 * missing project/session name just shortens the title.
 */
export function pageTitle(dict: Dict, ...parts: (string | undefined)[]): string {
  return [...parts.map((p) => p?.trim()).filter(Boolean), dict.brand].join(' · ')
}
