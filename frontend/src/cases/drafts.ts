/** Loading the newest AI draft of a case, and what may still be done with it. */
import { useMutation, useQuery, type QueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'
import { ApiError, get, type User } from '../api/client.ts'
import { reloadCase } from './load.ts'
import type { Draft, StaffCase } from './words.ts'

const newestKey = (caseId: string) => ['draft', caseId, 'newest']
const oneKey = (caseId: string, draftId: string) => ['draft', caseId, draftId]

const LIST = '/api/v1/cases/{case_id}/drafts'
const ONE = '/api/v1/cases/{case_id}/drafts/{draft_id}'

export function isWorking({ status }: Draft): boolean {
  return status === 'queued' || status === 'running'
}

/** Only to hide what would be refused. The API decides who may ask and decide. */
export function isMine(shown: StaffCase, user: User): boolean {
  return (
    user.roles.includes('support_agent') &&
    shown.assigned_to_user_id === user.id &&
    shown.status !== 'closed'
  )
}

/**
 * While it is made, `isWatching` asks again every 2 seconds, and after about 30 seconds
 * every 5. It pauses while the page is hidden, which is the default of the library.
 */
export function useDraft(caseId: string, isWatching: boolean) {
  const newest = useQuery({
    queryKey: newestKey(caseId),
    queryFn: async ({ signal }) => {
      const query = { limit: 1 }
      const { items } = await get(LIST, { params: { case_id: caseId }, query, signal })
      return items[0]?.id ?? null
    },
  })
  const id = newest.data ?? null
  const draft = useQuery({
    queryKey: oneKey(caseId, id ?? ''),
    queryFn: ({ signal }) => get(ONE, { params: { case_id: caseId, draft_id: id! }, signal }),
    enabled: id !== null,
    refetchInterval: ({ state }) => {
      const isRefused = state.error instanceof ApiError && !state.error.isUnreachable
      if (!isWatching || isRefused || !state.data || !isWorking(state.data)) return false
      return state.dataUpdateCount + state.errorUpdateCount <= 15 ? 2000 : 5000
    },
  })
  return {
    draft: id === null ? null : (draft.data ?? null),
    isLoading: newest.isPending || (id !== null && draft.isPending),
    isFetching: newest.isFetching || draft.isFetching,
    error: newest.error ?? draft.error,
  }
}

/** An answer of the API holds the whole draft, so nothing has to be asked again. */
export function keepDraft(client: QueryClient, draft: Draft) {
  client.setQueryData(oneKey(draft.case_id, draft.id), draft)
  client.setQueryData(newestKey(draft.case_id), draft.id)
}

export function knownDraft(client: QueryClient, { case_id, id }: Draft): Draft | undefined {
  return client.getQueryData<Draft>(oneKey(case_id, id))
}

export type Part = 'classification' | 'reply'

/** What the agent may still do with one part, going by what the API said last. */
export function options(draft: Draft, part: Part, mine: boolean) {
  const found = draft[part]
  const isOpen = mine && found !== null && found.decision === null
  const isCurrent =
    draft.state === 'open' && (part === 'classification' || draft.outdated_reasons.length === 0)
  return {
    mayAccept: isOpen && isCurrent,
    // Also of an outdated one: the reason still tells how good it was (D80).
    mayReject: isOpen && (draft.state === 'open' || draft.state === 'outdated'),
  }
}

/** Then it may have worked or not. */
export function isWithoutAnswer(error: Error): boolean {
  return !(error instanceof ApiError) || error.status === 0 || error.status >= 500
}

type Outcome = { done: string } | { problem: string }

/**
 * Deciding about one part of a draft. The API decides each part at most once, so a second
 * try can never set or send anything twice. After every answer, and after none, the page
 * shows what is true now. `judge` may say it in other words, going by the draft as it is
 * then.
 */
export function useDecision(client: QueryClient, draft: Draft, part: Part) {
  const [isPending, setIsPending] = useState(false)
  const [problem, setProblem] = useState<string | null>(null)
  const [done, setDone] = useState('')
  const status = useRef<HTMLParagraphElement>(null)
  // As a mutation, so that the end of the session is noticed as everywhere else.
  const { mutateAsync } = useMutation({ mutationFn: (send: () => Promise<Draft>) => send() })
  // At once, and not after the next drawing: a double click is faster than that.
  const isBusy = useRef(false)

  /** The error, if there was one and the page is still there to deal with it. */
  async function decide(
    send: () => Promise<Draft>,
    success: string,
    judge: (error: Error, now: Draft | undefined) => Outcome | null = () => null,
  ): Promise<Error | null> {
    if (isBusy.current) return null
    isBusy.current = true
    setIsPending(true)
    setProblem(null)
    setDone('')
    let isDone = true
    try {
      const answer = await mutateAsync(send)
      keepDraft(client, answer)
      setDone(success)
      void client.invalidateQueries({ queryKey: ['cases'] })
      await reloadCase(client, draft.case_id)
      return null
    } catch (caught) {
      const error = caught as Error
      if (error instanceof ApiError && error.status === 401) return null
      const isReloaded = await reloadCase(client, draft.case_id)
      const now = isReloaded ? knownDraft(client, draft) : undefined
      const outcome = judge(error, now) ?? judgeByDefault(error, now, part)
      isDone = 'done' in outcome
      if ('done' in outcome) setDone(outcome.done)
      else setProblem(outcome.problem)
      return isDone ? null : error
    } finally {
      isBusy.current = false
      setIsPending(false)
      // What had the focus may be gone by now.
      if (isDone || document.activeElement === document.body) status.current?.focus()
    }
  }
  return { decide, isPending, problem, setProblem, done, status }
}

function judgeByDefault(error: Error, now: Draft | undefined, part: Part): Outcome {
  if (!isWithoutAnswer(error)) return { problem: explain(error as ApiError) }
  if (now?.[part]?.decision) return { done: 'This part is decided now.' }
  return { problem: 'We do not know whether it was saved. Look at the draft, and try again.' }
}

export function explain(error: ApiError): string {
  switch (error.code) {
    case 'stale_version':
      return 'The case changed meanwhile, and nothing was saved. Look at it, and try again.'
    case 'concurrent_update':
      return 'Nothing was saved. Try again.'
    case 'forbidden':
      return 'You may not decide about this draft any more. Nothing was saved.'
    default:
      return `Nothing was saved. ${error.message}`.trim()
  }
}

/** When the API says how long to wait. */
export function wait({ retryAfterSeconds }: ApiError): string {
  if (retryAfterSeconds === null) return ''
  const minutes = Math.ceil(retryAfterSeconds / 60)
  if (minutes < 60) return ` Try again in ${minutes === 1 ? 'a minute' : `${minutes} minutes`}.`
  const hours = Math.ceil(minutes / 60)
  return ` Try again in ${hours === 1 ? 'an hour' : `${hours} hours`}.`
}

