import { expect, it, vi } from 'vitest'
import { dictFor } from '~/lib/i18n'
import { meta } from '~/routes/project-session'

vi.mock('~/components/chat/ChatView', () => ({ ChatView: () => null }))

it.each(['zh', 'en'])('localizes an untitled conversation and preserves real titles in %s', lang => {
  const t = dictFor(lang)
  for (const title of ['', 'Session 4d673e', '太阳系八大行星特点简介', 'Session notes', 'Session 4d673e (2)']) {
    const result = meta({
      matches: [{ id: 'root', loaderData: { initialLang: lang } }],
      loaderData: { session: { id: '4d673eabcdef', title }, project: { name: 'Project' } }
    } as unknown as Parameters<typeof meta>[0])
    const expected = !title || title === 'Session 4d673e' ? t.pageTitle.session : title
    expect(result).toEqual([{ title: `${expected} · Project · ${t.brand}` }])
  }
})
