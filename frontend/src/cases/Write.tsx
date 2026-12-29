import { useMutation, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState, type SubmitEvent } from 'react'
import { addNote, ApiError, type User } from '../api/client.ts'
import { caseKey, notesKey } from './load.ts'
import { unsentOf, useUnsent, type Attempt, type Kind } from './unsent.ts'
import type { StaffCase } from './words.ts'

// Counted as the API does: by characters, not by the units of JavaScript.
const MAX_LENGTH = 5000
const count = new Intl.NumberFormat('en-GB')

const KINDS = {
  reply: {
    option: 'Reply to customer',
    label: 'Your reply to the customer',
    hint: 'The customer gets this text.',
    button: 'Send to customer',
    busy: 'Sending to the customer',
    done: 'Sent to the customer.',
  },
  internal: {
    option: 'Internal note',
    label: 'Your note for colleagues',
    hint: 'Only staff can read this, never the customer.',
    button: 'Save for colleagues',
    busy: 'Saving for colleagues',
    done: 'Saved for colleagues.',
  },
} as const satisfies Record<Kind, unknown>

const UNCLEAR =
  'We do not know whether it was saved. Look at the messages above. If your text is not there, ' +
  'send it again without changes: the same text is saved only once.'

/** Only to hide what would be refused. The API decides who may write. */
function mayWrite(shown: StaffCase, user: User): boolean {
  if (shown.status === 'closed') return false
  if (user.roles.includes('manager')) return true
  return user.roles.includes('support_agent') && shown.assigned_to_user_id === user.id
}

/** Writing a reply or an internal note. A new page always starts with the harmless one. */
export function Write({ shown, user }: { shown: StaffCase; user: User }) {
  const client = useQueryClient()
  const texts = unsentOf(client)
  const { id } = shown
  const { text, attempts } = useUnsent(client, id)
  const [kind, setKind] = useState<Kind>('internal')
  const [problem, setProblem] = useState<string | null>(null)
  const [done, setDone] = useState('')
  // What was here when the page opened.
  const [isLeftOver, setIsLeftOver] = useState(text !== '')
  const field = useRef<HTMLTextAreaElement>(null)
  // At once, and not after the next drawing: a double click is faster than that.
  const isBusy = useRef(false)
  const words = KINDS[kind]

  // These also run if the person has left this page meanwhile.
  const sending = useMutation({
    mutationFn: (attempt: Attempt) => addNote(id, attempt),
    onSuccess: async (_data, attempt) => {
      texts.finish(id, attempt)
      void client.invalidateQueries({ queryKey: ['cases'] })
      setDone(KINDS[attempt.kind].done)
      setIsLeftOver(false)
      setKind('internal')
      await reload(client, id)
    },
    onError: async (error, attempt) => {
      if (error instanceof ApiError && error.status === 401) return
      const isUnclear = !(error instanceof ApiError) || isWithoutAnswer(error)
      if (isUnclear) texts.markUnclear(id, attempt)
      if (error instanceof ApiError && error.code === 'request_id_reused') {
        texts.forgetAttempt(id, attempt)
      }
      // Before anybody can send it a second time.
      const isReloaded = await reload(client, id)
      setProblem(
        isUnclear
          ? isReloaded
            ? UNCLEAR
            : `${UNCLEAR} The messages above could not be loaded again.`
          : explain(error),
      )
    },
    onSettled: () => {
      isBusy.current = false
    },
  })

  useEffect(() => {
    if (!text) return
    // The browser asks before it closes or reloads the page. The text is stored nowhere.
    const ask = (event: BeforeUnloadEvent) => event.preventDefault()
    addEventListener('beforeunload', ask)
    return () => removeEventListener('beforeunload', ask)
  }, [text])

  function submit(event: SubmitEvent<HTMLFormElement>) {
    event.preventDefault()
    if (isBusy.current || sending.isPending) return
    setDone('')
    const length = [...text].length
    if (!text.trim() || length > MAX_LENGTH) {
      setProblem(
        text.trim()
          ? `The text is too long: ${count.format(length)} of ${count.format(MAX_LENGTH)} characters.`
          : 'Write something first.',
      )
      return field.current?.focus()
    }
    isBusy.current = true
    setProblem(null)
    sending.mutate(texts.startAttempt(id, kind))
  }

  const isAllowed = mayWrite(shown, user)
  const isUnclear = attempts.some((one) => one.isUnclear)
  if (!isAllowed) {
    return (
      <>
        {problem && (
          <p className="problem" role="alert">
            {problem}
          </p>
        )}
        <LeftOver client={client} id={id} />
      </>
    )
  }
  return (
    <form className={`write ${kind}`} onSubmit={submit} noValidate aria-labelledby="write">
      <h2 id="write">Write</h2>
      <fieldset disabled={sending.isPending}>
        <legend className="for-readers">Who is it for?</legend>
        {(['reply', 'internal'] as const).map((one) => (
          <label key={one}>
            <input
              type="radio"
              name="kind"
              value={one}
              checked={kind === one}
              onChange={() => setKind(one)}
            />{' '}
            {KINDS[one].option}
          </label>
        ))}
      </fieldset>
      <div className="field">
        <label htmlFor="text">{words.label}</label>
        <p id="hint">{words.hint}</p>
        {isLeftOver && text && !problem && !sending.isPending && (
          <p role="status">
            {isUnclear
              ? UNCLEAR
              : 'This is what you had not sent yet. Check who it is for before you send it.'}
          </p>
        )}
        {/* Without `autoComplete`, a browser may keep the text on the disk. */}
        <textarea
          ref={field}
          id="text"
          rows={5}
          autoComplete="off"
          dir="auto"
          value={text}
          readOnly={sending.isPending}
          onChange={(event) => {
            setDone('')
            texts.setText(id, event.target.value)
          }}
          aria-invalid={problem !== null}
          aria-describedby={problem ? 'hint write-problem' : 'hint'}
        />
        {problem && (
          <p id="write-problem" className="problem" role="alert">
            {problem}
          </p>
        )}
      </div>
      <button type="submit" className="primary" aria-disabled={sending.isPending}>
        {sending.isPending ? words.busy : words.button}
      </button>
      <p role="status">{done}</p>
    </form>
  )
}

/** What cannot be sent any more, but can still be copied. */
export function LeftOver({ client, id }: { client: QueryClient; id: string }) {
  const { text, attempts } = useUnsent(client, id)
  if (!text) return null
  return (
    <div className="field write">
      <label htmlFor="left-over">Your text, to copy</label>
      <p id="left-over-hint">
        {attempts.some((one) => one.isUnclear)
          ? 'We do not know whether it was saved.'
          : 'It was not saved.'}
      </p>
      <textarea
        id="left-over"
        rows={5}
        autoComplete="off"
        dir="auto"
        readOnly
        value={text}
        aria-describedby="left-over-hint"
      />
    </div>
  )
}

/** Whether both could be loaded, so that what the page shows is true again. */
async function reload(client: QueryClient, id: string): Promise<boolean> {
  try {
    const options = { throwOnError: true }
    await Promise.all([
      client.refetchQueries({ queryKey: notesKey(id), type: 'active' }, options),
      client.refetchQueries({ queryKey: caseKey(id), type: 'active' }, options),
    ])
    return true
  } catch {
    return false
  }
}

/** Then it may be saved or not. Of 503 the API says that it did nothing, or cannot tell. */
function isWithoutAnswer({ status, code }: ApiError): boolean {
  return status === 0 || status >= 500 || code === 'request_id_reused'
}

function explain(error: ApiError): string {
  switch (error.code) {
    case 'case_closed':
      return 'The case was closed meanwhile. Nothing was saved.'
    case 'concurrent_update':
      return 'Nothing was saved. Try again.'
    case 'forbidden':
      return 'You may not write on this case any more. Nothing was saved.'
    default:
      return `Nothing was saved. ${error.message}`.trim()
  }
}
