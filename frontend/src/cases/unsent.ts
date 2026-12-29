/**
 * What somebody typed and has not sent yet, by case. It is kept in memory only, so that an
 * error, another page or the end of a session loses nothing. It belongs to one person:
 * signing out, or another person signing in, removes it.
 */
import type { QueryClient } from '@tanstack/react-query'
import { useSyncExternalStore } from 'react'

export type Kind = 'reply' | 'internal'

/** One text on its way. Sent again with the same key, the API saves it only once. */
export type Attempt = { key: string; kind: Kind; text: string; isUnclear?: boolean }
export type Unsent = { text: string; attempts: Attempt[] }

const NOTHING: Unsent = { text: '', attempts: [] }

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
    const { text, attempts } = this.get(caseId)
    const earlier = attempts.find((one) => one.kind === kind && one.text === text)
    if (earlier) return earlier
    const attempt = { key: crypto.randomUUID(), kind, text }
    this.#set(caseId, { text, attempts: [...attempts, attempt] })
    return attempt
  }

  markUnclear(caseId: string, { key }: Attempt) {
    const { text, attempts } = this.get(caseId)
    const marked = attempts.map((one) => (one.key === key ? { ...one, isUnclear: true } : one))
    this.#set(caseId, { text, attempts: marked })
  }

  /** The API says that its key belongs to something else, so another one is needed. */
  forgetAttempt(caseId: string, { key }: Attempt) {
    const { text, attempts } = this.get(caseId)
    this.#set(caseId, { text, attempts: attempts.filter((one) => one.key !== key) })
  }

  /** It is saved. What was typed since then stays. */
  finish(caseId: string, sent: Attempt) {
    const { text } = this.get(caseId)
    this.#set(caseId, { text: text === sent.text ? '' : text, attempts: [] })
  }

  keepOnlyFor(userId: string | null) {
    if (userId === null || userId !== this.#owner) this.#texts.clear()
    this.#owner = userId
    this.#tell()
  }

  #set(caseId: string, value: Unsent) {
    if (value.text || value.attempts.length) this.#texts.set(caseId, value)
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
