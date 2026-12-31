/**
 * What somebody typed and has not sent yet, by case. It is kept in memory only, so that an
 * error, another page or the end of a session loses nothing. It belongs to one person:
 * signing out, or another person signing in, removes it.
 */
import type { QueryClient } from '@tanstack/react-query'
import { useEffect, useSyncExternalStore } from 'react'

export type Kind = 'reply' | 'internal'

/** One text on its way. Sent again with the same key, the API saves it only once. */
export type Attempt = { key: string; kind: Kind; text: string; isUnclear?: boolean }
/** The reply of an AI draft, as somebody changed it. */
export type Edited = { draftId: string; text: string; isUnclear?: boolean }
/** `summary`: how the case was solved, for resolving it. */
export type Unsent = { text: string; attempts: Attempt[]; edited: Edited[]; summary: string }

const NOTHING: Unsent = { text: '', attempts: [], edited: [], summary: '' }

class UnsentTexts {
  #owner: string | null = null
  #texts = new Map<string, Unsent>()
  #listeners = new Set<() => void>()

  subscribe = (listener: () => void) => {
    this.#listeners.add(listener)
    return () => void this.#listeners.delete(listener)
  }

  get(caseId: string): Unsent {
    return this.#texts.get(caseId) ?? NOTHING
  }

  setText(caseId: string, text: string) {
    this.#set(caseId, { ...this.get(caseId), text })
  }

  /** The earlier attempt with exactly this text, or a new one with a key of its own. */
  startAttempt(caseId: string, kind: Kind): Attempt {
    const now = this.get(caseId)
    const { text, attempts } = now
    const earlier = attempts.find((one) => one.kind === kind && one.text === text)
    if (earlier) return earlier
    const attempt = { key: crypto.randomUUID(), kind, text }
    this.#set(caseId, { ...now, attempts: [...attempts, attempt] })
    return attempt
  }

  markUnclear(caseId: string, { key }: Attempt) {
    const now = this.get(caseId)
    const attempts = now.attempts.map((one) => (one.key === key ? { ...one, isUnclear: true } : one))
    this.#set(caseId, { ...now, attempts })
  }

  /** The API says that its key belongs to something else, so another one is needed. */
  forgetAttempt(caseId: string, { key }: Attempt) {
    const now = this.get(caseId)
    this.#set(caseId, { ...now, attempts: now.attempts.filter((one) => one.key !== key) })
  }

  /** It is saved. What was typed since then stays. */
  finish(caseId: string, sent: Attempt) {
    const now = this.get(caseId)
    this.#set(caseId, { ...now, text: now.text === sent.text ? '' : now.text, attempts: [] })
  }

  setSummary(caseId: string, summary: string) {
    this.#set(caseId, { ...this.get(caseId), summary })
  }

  setEdited(caseId: string, changed: Edited) {
    const now = this.get(caseId)
    const others = now.edited.filter((one) => one.draftId !== changed.draftId)
    this.#set(caseId, { ...now, edited: [...others, changed] })
  }

  dropEdited(caseId: string, draftId: string) {
    const now = this.get(caseId)
    this.#set(caseId, { ...now, edited: now.edited.filter((one) => one.draftId !== draftId) })
  }

  keepOnlyFor(userId: string | null) {
    if (userId === null || userId !== this.#owner) this.#texts.clear()
    this.#owner = userId
    this.#tell()
  }

  #set(caseId: string, value: Unsent) {
    const { text, attempts, edited, summary } = value
    if (text || attempts.length || edited.length || summary) this.#texts.set(caseId, value)
    else this.#texts.delete(caseId)
    this.#tell()
  }

  #tell() {
    for (const listener of this.#listeners) listener()
  }
}

const all = new WeakMap<QueryClient, UnsentTexts>()

export function unsentOf(client: QueryClient): UnsentTexts {
  let texts = all.get(client)
  if (!texts) all.set(client, (texts = new UnsentTexts()))
  return texts
}

export function useUnsent(client: QueryClient, caseId: string): Unsent {
  const texts = unsentOf(client)
  return useSyncExternalStore(texts.subscribe, () => texts.get(caseId))
}

/** The browser asks before it closes or reloads the page, because the text is stored nowhere. */
export function useAskBeforeLeaving(hasText: boolean) {
  useEffect(() => {
    if (!hasText) return
    const ask = (event: BeforeUnloadEvent) => event.preventDefault()
    addEventListener('beforeunload', ask)
    return () => removeEventListener('beforeunload', ask)
  }, [hasText])
}

// Counted as the API does: by characters, not by the units of JavaScript.
const MAX_LENGTH = 5000
const count = new Intl.NumberFormat('en-GB')

/** What the API would refuse, said before anything is sent. */
export function problemOf(text: string): string | null {
  const length = [...text].length
  if (!text.trim()) return 'Write something first.'
  if (length <= MAX_LENGTH) return null
  return `The text is too long: ${count.format(length)} of ${count.format(MAX_LENGTH)} characters.`
}
