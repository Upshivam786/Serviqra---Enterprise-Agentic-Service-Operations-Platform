import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState, type SubmitEvent } from 'react'
import { acceptClassification, ApiError, askForDraft, rejectPart, type User } from '../api/client.ts'
import { When } from '../When.tsx'
import {
  isMine,
  isWithoutAnswer,
  isWorking,
  keepDraft,
  options,
  useDecision,
  useDraft,
  wait,
  type Part,
} from './drafts.ts'
import { caseKey, draftKey, isHidden, reloadCase } from './load.ts'
import { Written } from './Messages.tsx'
import { EditedLeftOver, ReplyEditor } from './ReplyEditor.tsx'
import { unsentOf, useAskBeforeLeaving, useUnsent } from './unsent.ts'
import { nameOf } from './names.ts'
import {
  CATEGORY,
  OUTDATED,
  PRIORITY,
  REASON,
  VERDICT,
  type Citation,
  type Decision,
  type Draft,
  type Person,
  type Reason,
  type StaffCase,
} from './words.ts'

const FINISHED: Record<Draft['status'], string> = {
  queued: '',
  running: '',
  ready: 'The draft is ready.',
  handed_over: 'The AI is finished, without a reply.',
  failed: 'The draft could not be finished.',
  waiting_for_approval: '',
  stopped: 'The AI was stopped.',
}

/** What the AI suggests, for staff only. Nothing in it does anything until a person decides. */
export function DraftPanel({
  shown,
  people,
  user,
}: {
  shown: StaffCase
  people: Person[]
  user: User
}) {
  const client = useQueryClient()
  const mine = isMine(shown, user)
  const { draft, isLoading, isFetching, error } = useDraft(shown.id, mine)
  // The draft that this page saw being made, so that its end can be announced.
  const [watched, setWatched] = useState<string | null>(null)
  const isBeingMade = draft !== null && isWorking(draft)
  const { edited } = useUnsent(client, shown.id)
  useAskBeforeLeaving(edited.length > 0)
  const editable = draft && options(draft, 'reply', mine).mayAccept ? draft.id : null
  if (isBeingMade && watched !== draft.id) setWatched(draft.id)

  // Somebody else has the case by now: then the whole page says so.
  const isGone = isHidden(error)
  useEffect(() => {
    if (isGone) void client.invalidateQueries({ queryKey: caseKey(shown.id) })
  }, [client, isGone, shown.id])

  const refresh = () => {
    if (!isFetching) void client.refetchQueries({ queryKey: draftKey(shown.id) })
  }
  return (
    <section className="draft" aria-labelledby="draft">
      <h2 id="draft">AI draft</h2>
      <p className="quiet">The AI suggests. You decide.</p>
      <p role="status">
        {isLoading && !error && <span className="for-readers">Loading the draft</span>}
        {isBeingMade &&
          (mine
            ? 'Working on it. This can take up to 3 minutes. You can go on meanwhile.'
            : 'It is being made.')}
        {draft?.status === 'waiting_for_approval' &&
          'The AI asked a manager for a refund, and waits for the decision. Nothing is refunded before.'}
        {draft && !isBeingMade && watched === draft.id && FINISHED[draft.status]}
      </p>
      {error && !isGone && (
        <div>
          <p className="problem" role="alert">
            The draft could not be loaded.
          </p>
          <button type="button" aria-disabled={isFetching} onClick={refresh}>
            {isFetching ? 'Loading' : 'Load the draft again'}
          </button>
        </div>
      )}
      {!isLoading && !error && !draft && <p>No draft yet.</p>}
      {draft && !isBeingMade && <Finished key={draft.id} draft={draft} people={people} mine={mine} />}
      {!isLoading && <EditedLeftOver client={client} id={shown.id} except={editable} />}
      {mine && !isLoading && !isBeingMade && !(error && !draft) && (
        <Ask shown={shown} draft={draft} />
      )}
      {/* Each read by an administrator or auditor is recorded, so only people cause one. */}
      {!mine && !isLoading && !error && (
        <button type="button" aria-disabled={isFetching} onClick={refresh}>
          {isFetching ? 'Loading' : 'Refresh'}
        </button>
      )}
    </section>
  )
}

/** Not while there is one to decide about, because a new one replaces it. */
function isOffered(draft: Draft | null): boolean {
  if (!draft || draft.status === 'failed') return true
  if (draft.status === 'waiting_for_approval') return false
  const isUndecided = [draft.classification, draft.reply].some((part) => part && !part.decision)
  return draft.state !== 'open' || draft.outdated_reasons.length > 0 || !isUndecided
}

function Ask({ shown, draft }: { shown: StaffCase; draft: Draft | null }) {
  const client = useQueryClient()
  const [problem, setProblem] = useState<string | null>(null)
  const [isRefused, setIsRefused] = useState(false)
  const isBusy = useRef(false)
  const asking = useMutation({
    mutationFn: () => askForDraft(shown.id),
    onSuccess: (asked) => keepDraft(client, asked),
    onError: async (error) => {
      if (error instanceof ApiError && error.status === 401) return
      const code = error instanceof ApiError ? error.code : null
      if (code === 'drafts_off' || code === 'sample_data_only') {
        setIsRefused(true)
        return setProblem(error.message)
      }
      if (code === 'draft_limit_reached' || code === 'draft_budget_reached') {
        return setProblem(`${error.message}${wait(error as ApiError)}`)
      }
      // What is true now, also if the answer was lost.
      await reloadCase(client, shown.id)
      setProblem(
        isWithoutAnswer(error)
          ? 'We do not know whether it worked. If no draft is being made, try again.'
          : error.message,
      )
    },
    onSettled: () => {
      isBusy.current = false
    },
  })
  if (!isOffered(draft)) return null
  const name =
    draft === null
      ? 'Ask for a draft'
      : draft.status === 'failed'
        ? 'Ask again'
        : 'Ask for a new draft'
  return (
    <div className="ask">
      {problem && (
        <p className="problem" role="alert">
          {problem}
        </p>
      )}
      {!isRefused && (
        <button
          type="button"
          className="primary"
          aria-disabled={asking.isPending}
          onClick={() => {
            if (isBusy.current) return
            isBusy.current = true
            setProblem(null)
            asking.mutate()
          }}
        >
          {asking.isPending ? 'Asking' : name}
        </button>
      )}
    </div>
  )
}

function Finished({ draft, people, mine }: { draft: Draft; people: Person[]; mine: boolean }) {
  const [now] = useState(Date.now)
  const { state, summary, message, questions, citations, classification, reply } = draft
  const isUndecided = [classification, reply].some((part) => part && !part.decision)
  // Without an open reply, its sources do not matter any more (D79).
  const reasons = draft.outdated_reasons.filter(
    (reason) => reason !== 'source_changed' || (reply !== null && !reply.decision),
  )
  return (
    <>
      {isUndecided && state === 'open' && draft.expires_at && (
        <p>
          Expires <When time={draft.expires_at} now={now} isFuture />
        </p>
      )}
      {state === 'expired' && <p className="warning">This draft is too old to be used.</p>}
      {(state === 'outdated' || state === 'open') && reasons.length > 0 && (
        <div className="warning">
          <p>
            {state === 'outdated'
              ? 'This draft is outdated and cannot be accepted any more.'
              : 'The reply cannot be sent any more. Category and priority can still be set.'}
          </p>
          <ul>
            {reasons.map((reason) => (
              <li key={reason}>{OUTDATED[reason]}</li>
            ))}
          </ul>
        </div>
      )}
      {/* Also next to a message with the outcome of a refund: it may not fit any more (D111). */}
      {draft.case_changes && <p className="warning">{draft.case_changes.warning}</p>}
      {message && <p className="warning">{message}</p>}
      {draft.messages_left_out && (
        <p className="warning">The case is long. The AI did not read its oldest messages.</p>
      )}
      {summary && (
        <section aria-labelledby="summary">
          <h3 id="summary">Summary (only for staff)</h3>
          <Written text={summary} />
        </section>
      )}
      {classification && <Classification draft={draft} people={people} mine={mine} />}
      {reply && <Reply draft={draft} people={people} mine={mine} />}
      {!reply && questions.length > 0 && (
        <section aria-labelledby="questions">
          <h3 id="questions">Questions the AI found</h3>
          <ul>
            {questions.map(({ text, verdict }, n) => (
              <li key={n}>
                <bdi>{text}</bdi>
                {verdict && <span className="quiet"> ({VERDICT[verdict] ?? verdict})</span>}
              </li>
            ))}
          </ul>
        </section>
      )}
      {citations.length > 0 && <Sources title={reply ? 'Sources' : 'Passages found'} of={citations} />}
      <p className="quiet">
        {draft.kind === 'refund' && reply
          ? 'These are fixed words with the result of the request. No AI model wrote them.'
          : `Made by ${draft.provider}, ${draft.model}`}
      </p>
    </>
  )
}

function Classification({ draft, people, mine }: { draft: Draft; people: Person[]; mine: boolean }) {
  const client = useQueryClient()
  const suggested = draft.classification!
  const [category, setCategory] = useState(suggested.category)
  const [priority, setPriority] = useState(suggested.priority)
  const decision = useDecision(client, draft, 'classification')
  const { mayAccept, mayReject } = options(draft, 'classification', mine)
  const { decision: decided } = suggested

  return (
    <section aria-labelledby="classification">
      <h3 id="classification">Category and priority</h3>
      {mayAccept ? (
        <form
          onSubmit={(event: SubmitEvent<HTMLFormElement>) => {
            event.preventDefault()
            const body = { category, priority, version: draft.case_version }
            void decision.decide(
              () => acceptClassification(draft, body),
              'Category and priority are set.',
            )
          }}
        >
          <Choice
            id="draft-category"
            label="Category"
            words={CATEGORY}
            value={category}
            choose={setCategory}
            isDisabled={decision.isPending}
          />
          <Suggestion value={CATEGORY[suggested.category]} reason={suggested.category_reason} />
          <Choice
            id="draft-priority"
            label="Priority"
            words={PRIORITY}
            value={priority}
            choose={setPriority}
            isDisabled={decision.isPending}
          />
          <Suggestion value={PRIORITY[suggested.priority]} reason={suggested.priority_reason} />
          <button type="submit" aria-disabled={decision.isPending}>
            {decision.isPending ? 'Saving' : 'Accept category and priority'}
          </button>
        </form>
      ) : (
        <>
          <Suggestion value={CATEGORY[suggested.category]} reason={suggested.category_reason} />
          <Suggestion value={PRIORITY[suggested.priority]} reason={suggested.priority_reason} />
        </>
      )}
      {decided && (
        <Decided decision={decided} people={people}>
          {decided.category && decided.priority && (
            <>
              {' '}
              Set to {CATEGORY[decided.category]}, {PRIORITY[decided.priority]}.
            </>
          )}
        </Decided>
      )}
      <Outcome {...decision} />
      {mayReject && <Reject draft={draft} part="classification" decision={decision} />}
    </section>
  )
}

function Choice<T extends string>({
  id,
  label,
  words,
  value,
  choose,
  isDisabled,
}: {
  id: string
  label: string
  words: Record<T, string>
  value: T
  choose: (value: T) => void
  isDisabled: boolean
}) {
  return (
    <div className="field">
      <label htmlFor={id}>{label}</label>
      <select
        id={id}
        value={value}
        disabled={isDisabled}
        onChange={(event) => choose(event.target.value as T)}
      >
        {(Object.keys(words) as T[]).map((one) => (
          <option key={one} value={one}>
            {words[one]}
          </option>
        ))}
      </select>
    </div>
  )
}

function Suggestion({ value, reason }: { value: string; reason: string | null }) {
  return (
    <p className="suggestion">
      AI: <strong>{value}</strong>
      {reason && (
        <>
          . <bdi>{reason}</bdi>
        </>
      )}
    </p>
  )
}

function Reply({ draft, people, mine }: { draft: Draft; people: Person[]; mine: boolean }) {
  const client = useQueryClient()
  const decision = useDecision(client, draft, 'reply')
  const { mayAccept, mayReject } = options(draft, 'reply', mine)
  const { text, decision: decided } = draft.reply!
  const { edited } = useUnsent(client, draft.case_id)
  const isChanged = edited.some(({ draftId }) => draftId === draft.id)
  // What somebody changed before is there again, for example after signing in again.
  const [isEditing, setIsEditing] = useState(isChanged)
  const opener = useRef<HTMLButtonElement>(null)
  return (
    <section aria-labelledby="drafted-reply">
      <h3 id="drafted-reply">Reply</h3>
      {text === null ? (
        <p>The texts of this draft were deleted.</p>
      ) : (
        <ol className="sentences">
          {text.split('\n').map((sentence, n) => (
            <li key={n}>
              <bdi>{sentence}</bdi>
              <Marks citations={draft.citations} sentence={n + 1} />
            </li>
          ))}
        </ol>
      )}
      {decided && (
        <Decided decision={decided} people={people}>
          {decided.text !== null && ' What the customer got is in the messages.'}
        </Decided>
      )}
      <Outcome {...decision} />
      {mayAccept && isEditing && (
        <ReplyEditor
          draft={draft}
          decision={decision}
          close={() => {
            setIsEditing(false)
            // Once it is there again.
            setTimeout(() => opener.current?.focus())
          }}
        />
      )}
      {mayAccept && !isEditing && (
        <p className="buttons">
          <button
            ref={opener}
            type="button"
            className="to-customer"
            onClick={() => setIsEditing(true)}
          >
            {isChanged ? 'Go on editing' : 'Edit and preview'}
          </button>
          {isChanged && (
            <button
              type="button"
              onClick={() => {
                unsentOf(client).dropEdited(draft.case_id, draft.id)
                opener.current?.focus()
              }}
            >
              Discard my changes
            </button>
          )}
        </p>
      )}
      {mayReject && !(mayAccept && isEditing) && (
        <Reject draft={draft} part="reply" decision={decision} />
      )}
    </section>
  )
}

/** Which sources a sentence rests on, as in the list below it. */
function Marks({ citations, sentence }: { citations: Citation[]; sentence: number }) {
  const numbers = citations.flatMap((one, n) => (one.sentence === sentence ? [n + 1] : []))
  if (numbers.length === 0) return null
  return (
    <span className="quiet">
      {' '}
      <span className="for-readers">Source </span>({numbers.join(', ')})
    </span>
  )
}

function Sources({ title, of }: { title: string; of: Citation[] }) {
  return (
    <section aria-labelledby="sources">
      <h3 id="sources">{title}</h3>
      <ol className="sources">
        {of.map((one, n) => (
          <li key={n}>
            {one.available ? (
              <>
                <strong>
                  <bdi>{one.title}</bdi>
                </strong>
                , version {one.version}
                {one.section && (
                  <>
                    , <bdi>{one.section}</bdi>
                  </>
                )}
                {one.quotation && <Written text={`“${one.quotation}”`} />}
              </>
            ) : (
              'This source was replaced, or you may not read it.'
            )}
          </li>
        ))}
      </ol>
    </section>
  )
}

const DECIDED: Record<Decision['outcome'], string> = {
  accepted: 'Accepted as suggested',
  edited: 'Accepted with changes',
  rejected: 'Rejected',
}

function Decided({
  decision,
  people,
  children,
}: {
  decision: Decision
  people: Person[]
  children?: React.ReactNode
}) {
  const [now] = useState(Date.now)
  return (
    <p className="decided">
      <strong>{DECIDED[decision.outcome]}</strong>
      {decision.reason && ` (${REASON[decision.reason].toLowerCase()})`} by{' '}
      {nameOf(decision.decided_by_user_id, people)}, <When time={decision.decided_at} now={now} />.
      {children}
    </p>
  )
}

export type Deciding = ReturnType<typeof useDecision>

function Outcome({ problem, done, status }: Pick<Deciding, 'problem' | 'done' | 'status'>) {
  return (
    <>
      {problem && (
        <p className="problem" role="alert">
          {problem}
        </p>
      )}
      <p ref={status} role="status" tabIndex={-1}>
        {done}
      </p>
    </>
  )
}

const PARTS: Record<Part, string> = {
  classification: 'category and priority',
  reply: 'the reply',
}

/** The customer gets nothing. The reason shows later how good the drafts are. */
function Reject({ draft, part, decision }: { draft: Draft; part: Part; decision: Deciding }) {
  const [isOpen, setIsOpen] = useState(false)
  const [reason, setReason] = useState<Reason | ''>('')
  const [isMissing, setIsMissing] = useState(false)
  const opener = useRef<HTMLButtonElement>(null)
  const field = useRef<HTMLSelectElement>(null)
  const id = `reject-${part}`
  useEffect(() => {
    if (isOpen) field.current?.focus()
  }, [isOpen])

  if (!isOpen) {
    return (
      <button
        ref={opener}
        type="button"
        aria-disabled={decision.isPending}
        onClick={() => !decision.isPending && setIsOpen(true)}
      >
        Reject {PARTS[part]}
      </button>
    )
  }
  return (
    <form
      className="reject"
      onSubmit={(event: SubmitEvent<HTMLFormElement>) => {
        event.preventDefault()
        setIsMissing(reason === '')
        if (reason === '') return field.current?.focus()
        void decision.decide(() => rejectPart(draft, part, reason), 'Rejected.')
      }}
    >
      <div className="field">
        <label htmlFor={id}>Why do you reject {PARTS[part]}?</label>
        <select
          ref={field}
          id={id}
          value={reason}
          disabled={decision.isPending}
          onChange={(event) => setReason(event.target.value as Reason | '')}
          aria-invalid={isMissing}
          aria-describedby={isMissing ? `${id}-missing` : undefined}
        >
          <option value="">Choose a reason</option>
          {(Object.keys(REASON) as Reason[]).map((one) => (
            <option key={one} value={one}>
              {REASON[one]}
            </option>
          ))}
        </select>
        {isMissing && (
          <p id={`${id}-missing`} className="problem" role="alert">
            Choose a reason
          </p>
        )}
      </div>
      <button type="submit" aria-disabled={decision.isPending}>
        {decision.isPending ? 'Saving' : 'Reject'}
      </button>{' '}
      <button type="button" onClick={() => setIsOpen(false)}>
        Cancel
      </button>
    </form>
  )
}
