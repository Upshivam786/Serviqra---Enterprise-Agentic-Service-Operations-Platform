import { useMutation, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import { ApiError, changeStatus, type User } from '../api/client.ts'
import { isWithoutAnswer } from './drafts.ts'
import { caseKey, reloadCase } from './load.ts'
import { Written } from './Messages.tsx'
import { problemOf, unsentOf, useAskBeforeLeaving, useUnsent } from './unsent.ts'
import { STATUS, type CasePage, type Status } from './words.ts'

/** What is on its way: the version and the history of the case that the person saw. */
type Change = { status: Status; version: number; summary?: string; known: Set<string> }
/** Resolving is written, then read again as the customer will. Closing is asked once more. */
type Step = null | { at: 'writing' } | { at: 'checking' | 'closing'; version: number }

/** The API says which changes it would accept now, and decides again when one is sent. */
export function StatusChanges({ page, user }: { page: CasePage; user: User }) {
  const client = useQueryClient()
  const texts = unsentOf(client)
  const { case: shown, status_changes: offered } = page
  const { id } = shown
  const { summary } = useUnsent(client, id)
  // A text from before, for example from before the session ended, is shown at once.
  const [step, setStep] = useState<Step>(summary ? { at: 'writing' } : null)
  const [wrong, setWrong] = useState<string | null>(null)
  const [outcome, setOutcome] = useState({ text: '', isProblem: false })
  const message = useRef<HTMLParagraphElement>(null)
  const field = useRef<HTMLTextAreaElement>(null)
  const question = useRef<HTMLHeadingElement>(null)
  // At once, and not after the next drawing: a double click is faster than that.
  const isBusy = useRef(false)
  useAskBeforeLeaving(summary !== '')

  const changing = useMutation({
    mutationFn: (change: Change) =>
      changeStatus(id, {
        status: change.status,
        version: change.version,
        ...(change.summary === undefined ? {} : { resolution_summary: change.summary }),
      }),
    onSettled: async (_data, error, change) => {
      if (error instanceof ApiError && error.status === 401) {
        isBusy.current = false
        return
      }
      void client.invalidateQueries({ queryKey: ['cases'] })
      const isReloaded = await reloadCase(client, id)
      const now = client.getQueryData<CasePage>(caseKey(id))
      // Also if only the answer was lost.
      const isDone =
        !error ||
        (isWithoutAnswer(error) &&
          (now?.events ?? []).some(
            (event) =>
              !change.known.has(event.id) &&
              event.actor_user_id === user.id &&
              event.to_status === change.status &&
              (event.resolution_summary ?? undefined) === change.summary,
          ))
      if (isDone) {
        if (change.summary !== undefined) texts.setSummary(id, '')
        setOutcome({ text: `The status is now: ${STATUS[change.status]}.`, isProblem: false })
      } else {
        const kept = change.summary === undefined ? '' : ' Your text is still here.'
        setOutcome({ text: `${explain(error, isReloaded)}${kept}`, isProblem: true })
      }
      setStep(!isDone && change.summary !== undefined ? { at: 'writing' } : null)
      isBusy.current = false
      message.current?.focus()
    },
  })
  const isSending = changing.isPending

  const at = step?.at
  // What the person asked for by a button takes the focus, but not what was here before.
  const isAsked = useRef(false)
  useEffect(() => {
    if (!isAsked.current) return
    isAsked.current = false
    if (at === 'writing') field.current?.focus()
    else if (at) question.current?.focus()
  }, [at])

  function go(next: Step) {
    if (isBusy.current) return
    isAsked.current = true
    setWrong(null)
    setOutcome({ text: '', isProblem: false })
    setStep(next)
    // The button that was pressed is gone.
    if (!next) message.current?.focus()
  }

  function send(change: Omit<Change, 'known'>) {
    if (isBusy.current) return
    isBusy.current = true
    setOutcome({ text: '', isProblem: false })
    changing.mutate({ ...change, known: new Set(page.events.map((event) => event.id)) })
  }

  function check() {
    const problem = problemOf(summary)
    if (!problem) return go({ at: 'checking', version: shown.version })
    setWrong(problem)
    field.current?.focus()
  }

  const canResolve = offered.includes('resolved')
  const canClose = offered.includes('closed')
  const isWriting = at === 'writing' && canResolve
  const isChecking = step?.at === 'checking' && canResolve
  const isClosing = step?.at === 'closing' && canClose
  const isChoosing = offered.length > 0 && !isWriting && !isChecking && !isClosing

  return (
    <section className="status-changes" aria-labelledby={offered.length > 0 ? 'change' : undefined}>
      {offered.length > 0 && <h2 id="change">Change the status</h2>}
      <p
        ref={message}
        role="status"
        tabIndex={-1}
        className={outcome.isProblem ? 'problem' : undefined}
      >
        {outcome.text}
      </p>
      {isChoosing && (
        <>
          <p className="quiet">The customer sees the status.</p>
          <p className="buttons">
            {offered.map((status) => (
              <button
                key={status}
                type="button"
                aria-disabled={isSending}
                onClick={() => {
                  if (status === 'resolved') go({ at: 'writing' })
                  else if (status === 'closed') go({ at: 'closing', version: shown.version })
                  else send({ status, version: shown.version })
                }}
              >
                {status === 'resolved'
                  ? 'Resolve the case'
                  : status === 'closed'
                    ? 'Close the case'
                    : `Set to: ${STATUS[status]}`}
              </button>
            ))}
          </p>
        </>
      )}
      {isWriting && (
        <div className="resolving field">
          <label htmlFor="summary">How was it solved?</label>
          <p id="summary-hint">
            <strong>The customer can read this text.</strong> Write nothing that is only for
            colleagues.
          </p>
          {/* Without `autoComplete`, a browser may keep the text on the disk. */}
          <textarea
            ref={field}
            id="summary"
            rows={4}
            autoComplete="off"
            dir="auto"
            value={summary}
            onChange={(event) => {
              setWrong(null)
              texts.setSummary(id, event.target.value)
            }}
            aria-invalid={wrong !== null}
            aria-describedby={wrong ? 'summary-hint summary-problem' : 'summary-hint'}
          />
          {wrong && (
            <p id="summary-problem" className="problem" role="alert">
              {wrong}
            </p>
          )}
          <p className="buttons">
            <button type="button" className="to-customer" onClick={check}>
              Preview the summary
            </button>
            <button type="button" onClick={() => go(null)}>
              Do not resolve now
            </button>
          </p>
        </div>
      )}
      {isChecking && (
        <div className="resolving">
          <h3 ref={question} tabIndex={-1}>
            The customer will read this. Resolve the case?
          </h3>
          <Written text={summary} />
          <p className="buttons">
            <button
              type="button"
              aria-disabled={isSending}
              onClick={() => go({ at: 'writing' })}
            >
              Change the text
            </button>
            <button
              type="button"
              className="to-customer full"
              aria-disabled={isSending}
              onClick={() => send({ status: 'resolved', version: step.version, summary })}
            >
              {isSending ? 'Resolving the case' : 'Yes, resolve and show it to the customer'}
            </button>
          </p>
        </div>
      )}
      {isClosing && (
        <div className="resolving">
          <h3 ref={question} tabIndex={-1}>
            Close the case?
          </h3>
          <p>
            Then nobody can write on it any more, not even the customer. Opening it again is not
            possible in this app yet.
          </p>
          <p className="buttons">
            <button type="button" aria-disabled={isSending} onClick={() => go(null)}>
              Do not close it
            </button>
            <button
              type="button"
              className="primary"
              aria-disabled={isSending}
              onClick={() => send({ status: 'closed', version: step.version })}
            >
              {isSending ? 'Closing the case' : 'Yes, close the case'}
            </button>
          </p>
        </div>
      )}
      {!canResolve && <SummaryLeftOver client={client} id={id} />}
    </section>
  )
}

/** A summary that cannot be saved any more, but can still be copied. */
export function SummaryLeftOver({ client, id }: { client: QueryClient; id: string }) {
  const { summary } = useUnsent(client, id)
  if (!summary) return null
  return (
    <div className="field left-over">
      <label htmlFor="summary-left-over">Your summary of the solution, to copy</label>
      <p id="summary-left-over-hint">The case cannot be resolved with it now.</p>
      <textarea
        id="summary-left-over"
        rows={4}
        autoComplete="off"
        dir="auto"
        readOnly
        value={summary}
        aria-describedby="summary-left-over-hint"
      />
      <button type="button" onClick={() => unsentOf(client).setSummary(id, '')}>
        Remove this summary
      </button>
    </div>
  )
}

function explain(error: Error, isReloaded: boolean): string {
  if (isWithoutAnswer(error)) {
    return isReloaded
      ? 'We do not know whether it was saved. Look at the status above. If it is not what you chose, try again.'
      : 'We do not know whether it was saved, and the case could not be loaded again. Reload it before you try again.'
  }
  const { code, message } = error as ApiError
  switch (code) {
    case 'stale_version':
    case 'concurrent_update':
      return 'The case changed meanwhile, so nothing was saved. Read it again before you decide.'
    case 'case_closed':
      return 'The case was closed meanwhile. Nothing was saved.'
    case 'forbidden':
      return 'You may not change the status of this case any more. Nothing was saved.'
    default:
      return `Nothing was saved. ${message}`.trim()
  }
}
