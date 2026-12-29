import { useMutation, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import type { components } from '../api/schema.d.ts'
import { acceptReply, ApiError, previewReply } from '../api/client.ts'
import type { Deciding } from './Draft.tsx'
import { explain, isWithoutAnswer } from './drafts.ts'
import { reloadCase } from './load.ts'
import { Written } from './Messages.tsx'
import { problemOf, unsentOf, useUnsent } from './unsent.ts'
import type { Draft } from './words.ts'

type Answer = components['schemas']['ReplyPreviewResponse']
type Unproven = Answer['sentences_without_source'][number]
/** What the API said, and about which text and version of the case. */
type Preview = { answer: Answer; text: string; version: number }

const UNCLEAR =
  'We do not know whether it was sent. Look at the messages of the case. If your reply is not ' +
  'there, preview it and send it again: the reply of a draft is sent only once.'

/**
 * Changing the drafted reply, seeing exactly what the customer would get, and sending it.
 * It can be sent only as it was previewed, and only once the agent confirmed what no
 * source proves. The API checks all of this again.
 */
export function ReplyEditor({
  draft,
  decision,
  close,
}: {
  draft: Draft
  decision: Deciding
  close: () => void
}) {
  const client = useQueryClient()
  const texts = unsentOf(client)
  const { case_id: caseId, id: draftId } = draft
  const text =
    useUnsent(client, caseId).edited.find((one) => one.draftId === draftId)?.text ??
    draft.reply!.text!
  const [preview, setPreview] = useState<Preview | null>(null)
  // Also after a change that was taken back: every change needs a new preview.
  const [isOld, setIsOld] = useState(false)
  const [isConfirmed, setIsConfirmed] = useState(false)
  const [problem, setProblem] = useState<string | null>(null)
  const previewing = useMutation({ mutationFn: () => previewReply(draft, text) })
  const field = useRef<HTMLTextAreaElement>(null)
  const warnings = useRef<HTMLHeadingElement>(null)
  // Both at once, and not after the next drawing: a double click is faster than that.
  const isBusy = useRef(false)
  const changes = useRef(0)

  useEffect(() => field.current?.focus(), [])
  useEffect(() => {
    // After a preview with something to confirm (design, section 7).
    // Not while the person is already typing again.
    if (preview && !isOld) warnings.current?.focus()
  }, [preview, isOld])

  const isCurrent =
    preview !== null && !isOld && preview.text === text && preview.version === draft.case_version
  const unproven = preview?.answer.sentences_without_source ?? []
  const isReady = isCurrent && (unproven.length === 0 || isConfirmed)
  const isSending = decision.isPending

  function change(value: string) {
    changes.current++
    texts.setEdited(caseId, { draftId, text: value })
    setIsOld(true)
    setIsConfirmed(false)
    setProblem(null)
    decision.setProblem(null)
  }

  async function show() {
    if (isBusy.current) return
    const wrong = problemOf(text)
    setProblem(wrong)
    if (wrong) return field.current?.focus()
    isBusy.current = true
    setIsConfirmed(false)
    const before = changes.current
    try {
      const answer = await previewing.mutateAsync()
      setIsOld(changes.current !== before)
      setPreview({ answer, text, version: draft.case_version })
    } catch (error) {
      setIsOld(true)
      if (error instanceof ApiError && error.status === 401) return
      if (error instanceof ApiError && error.code === 'sources_not_editable') {
        setProblem('Remove the line with the sources. The app adds it.')
        return field.current?.focus()
      }
      // A preview changes nothing, so a lost one can simply be asked for again.
      if (isWithoutAnswer(error as Error)) setProblem('The preview could not be loaded. Try again.')
      else {
        decision.setProblem(explain(error as ApiError))
        await reloadCase(client, caseId)
      }
    } finally {
      isBusy.current = false
    }
  }

  async function send() {
    if (isBusy.current || !preview || !isReady) return
    isBusy.current = true
    setProblem(null)
    const { answer, version } = preview
    const body = { text: preview.text, version, confirmation: answer.confirmation }
    const error = await decision.decide(
      () =>
        acceptReply(draft, body).then((sent) => {
          texts.dropEdited(caseId, draftId)
          return sent
        }),
      'Sent to the customer.',
      (failure, now) => {
        // Exactly this text was sent. Only the answer had been lost, now or at an earlier try.
        if (now?.reply?.decision?.text === answer.text) {
          texts.dropEdited(caseId, draftId)
          return { done: 'Sent to the customer.' }
        }
        if (isWithoutAnswer(failure)) {
          texts.setEdited(caseId, { draftId, text: preview.text, isUnclear: true })
          return { problem: UNCLEAR }
        }
        texts.setEdited(caseId, { draftId, text: preview.text })
        const { code } = failure as ApiError
        return code === 'source_loss_not_confirmed'
          ? { problem: 'The text changed. Check these sentences again.' }
          : null
      },
    )
    isBusy.current = false
    if (!error) return
    setIsOld(true)
    setIsConfirmed(false)
    if (error instanceof ApiError && error.code === 'source_loss_not_confirmed') await show()
  }

  return (
    <div className="editor">
      <div className="sides">
        <div className="field">
          <label htmlFor="edited-reply">Your reply</label>
          <p id="edited-hint">
            The customer gets this text. The app adds the line with the sources by itself.
          </p>
          <textarea
            ref={field}
            id="edited-reply"
            rows={8}
            autoComplete="off"
            dir="auto"
            value={text}
            readOnly={isSending}
            onChange={(event) => change(event.target.value)}
            aria-invalid={problem !== null}
            aria-describedby={problem ? 'edited-hint edited-problem' : 'edited-hint'}
          />
          {problem && (
            <p id="edited-problem" className="problem" role="alert">
              {problem}
            </p>
          )}
          <button
            type="button"
            className="to-customer"
            aria-disabled={previewing.isPending || isSending}
            onClick={() => void show()}
          >
            {previewing.isPending ? 'Loading the preview' : preview ? 'Preview again' : 'Preview'}
          </button>
        </div>
        <section aria-labelledby="preview" className={isCurrent ? undefined : 'old'}>
          <h4 id="preview">What the customer will get</h4>
          <p role="status">
            {!preview
              ? 'Preview your reply to see it.'
              : isCurrent
                ? 'The preview is ready.'
                : 'This preview is old. Preview your reply again before you send it.'}
          </p>
          {preview && <Written text={preview.answer.text} />}
        </section>
      </div>
      {preview && unproven.length > 0 && (
        <section aria-labelledby="unproven" className="warning">
          <h4 id="unproven" ref={warnings} tabIndex={-1}>
            {unproven.length === 1
              ? '1 sentence has no source'
              : `${unproven.length} sentences have no source`}
          </h4>
          <p>{preview.answer.warning}</p>
          <ul className="unproven">
            {unproven.map((one, n) => (
              <Sentence key={n} of={one} />
            ))}
          </ul>
          <label>
            <input
              type="checkbox"
              checked={isConfirmed}
              disabled={!isCurrent || isSending}
              onChange={(event) => setIsConfirmed(event.target.checked)}
            />{' '}
            {unproven.length === 1
              ? 'I checked this sentence, and it is right.'
              : `I checked these ${unproven.length} sentences, and they are right.`}
          </label>
        </section>
      )}
      <p id="before-sending" className="quiet">
        {!isCurrent
          ? 'You can send your reply after a preview.'
          : isReady
            ? 'It is sent exactly as in the preview.'
            : 'Confirm the sentences above before you send your reply.'}
      </p>
      <p className="buttons">
        <button type="button" aria-disabled={isSending} onClick={() => !isSending && close()}>
          Back to the draft
        </button>
        <button
          type="button"
          className="to-customer full"
          aria-disabled={!isReady || isSending}
          aria-describedby="before-sending"
          onClick={() => void send()}
        >
          {isSending ? 'Sending to the customer' : 'Send to customer'}
        </button>
      </p>
    </div>
  )
}

/** The label is that of the API, word for word. The sign is only for the eyes. */
function Sentence({ of: one }: { of: Unproven }) {
  const isNew = one.drafted_sentence === null
  return (
    <li>
      <p>
        <strong className="tag">
          <span aria-hidden="true">{isNew ? '+' : '≠'} </span>
          {one.label}
        </strong>{' '}
        {one.position === null
          ? `sentence ${one.drafted_sentence} of the draft`
          : `sentence ${one.position} of your reply`}
      </p>
      <dl>
        <dt>Now</dt>
        <dd>{one.text === null ? <em>left out</em> : <bdi>{one.text}</bdi>}</dd>
        {one.drafted_text !== null && (
          <>
            <dt>Before</dt>
            <dd>
              <bdi>{one.drafted_text}</bdi>
            </dd>
          </>
        )}
        {one.documents.length > 0 && (
          <>
            <dt>Source before</dt>
            <dd>
              <bdi>{one.documents.join('; ')}</bdi>
            </dd>
          </>
        )}
      </dl>
    </li>
  )
}

/** Changed replies of drafts that cannot be sent any more. They can still be copied. */
export function EditedLeftOver({
  client,
  id,
  except = null,
}: {
  client: QueryClient
  id: string
  except?: string | null
}) {
  const { edited } = useUnsent(client, id)
  return edited
    .filter(({ draftId }) => draftId !== except)
    .map(({ draftId, text, isUnclear }) => (
      <div key={draftId} className="field left-over">
        <label htmlFor={`edited-${draftId}`}>Your changed reply, to copy</label>
        <p id={`edited-hint-${draftId}`}>
          {isUnclear ? 'We do not know whether it was sent.' : 'It was not sent.'} Its draft cannot be
          used any more.
        </p>
        <textarea
          id={`edited-${draftId}`}
          rows={5}
          autoComplete="off"
          dir="auto"
          readOnly
          value={text}
          aria-describedby={`edited-hint-${draftId}`}
        />
        <button type="button" onClick={() => unsentOf(client).dropEdited(id, draftId)}>
          Remove this text
        </button>
      </div>
    ))
}
