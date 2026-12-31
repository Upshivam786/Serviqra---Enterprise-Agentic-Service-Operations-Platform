import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useRef, useState } from 'react'
import { Link, useLocation } from 'react-router'
import { ApiError, claimCase, type User } from '../api/client.ts'
import { DraftPanel } from '../cases/Draft.tsx'
import { History } from '../cases/History.tsx'
import { caseKey, draftKey, isHidden, notesKey, useCase } from '../cases/load.ts'
import { Messages, Written } from '../cases/Messages.tsx'
import { EditedLeftOver } from '../cases/ReplyEditor.tsx'
import { LeftOver, Write } from '../cases/Write.tsx'
import { StatusChanges, SummaryLeftOver } from '../cases/StatusChanges.tsx'
import { nameOf } from '../cases/names.ts'
import { CATEGORY, PRIORITY, STATUS, type CasePage as Page } from '../cases/words.ts'
import { Heading } from '../Heading.tsx'
import { When } from '../When.tsx'

// Those in which the API lets an agent take a case. It decides, this only hides the button.
const CLAIMABLE: readonly string[] = ['open', 'in_progress', 'waiting_for_customer']

/** One case. Its number may stand in the title of the tab, which browsers keep. Its text may not. */
export function CasePage({ id, user }: { id: string; user: User }) {
  const found = useCase(id)
  const { data } = found

  if (isHidden(found.error)) return <Hidden id={id} wasShown={data !== undefined} />
  if (!data) {
    return (
      <>
        <BackToCases />
        <Heading title="Case" />
        {found.isError ? (
          <Problem isBusy={found.isFetching} tryAgain={() => void found.refetch()} />
        ) : (
          <>
            <p role="status" className="for-readers">
              Loading the case
            </p>
            <div className="grey" aria-hidden="true">
              <div />
              <div />
              <div />
            </div>
          </>
        )}
      </>
    )
  }
  const { case: shown, events, people } = data
  return (
    <article className="case">
      <BackToCases />
      <Heading title={shown.case_number}>
        <span className="number">{shown.case_number}</span> <bdi>{shown.subject}</bdi>
      </Heading>
      {found.isError && (
        <Problem isBusy={found.isFetching} tryAgain={() => void found.refetch()} />
      )}
      <Facts page={data} user={user} now={found.dataUpdatedAt} />
      <Claim page={data} user={user} />
      <StatusChanges page={data} user={user} />
      <div className="columns">
        <div>
          <section aria-labelledby="description">
            <h2 id="description">Description</h2>
            <Written text={shown.description} />
          </section>
          <Messages id={id} />
          <Write shown={shown} user={user} />
        </div>
        <DraftPanel shown={shown} people={people} user={user} />
      </div>
      <History events={events} people={people} now={found.dataUpdatedAt} />
    </article>
  )
}

function BackToCases() {
  const from: unknown = useLocation().state?.from
  const search = typeof from === 'string' && from.startsWith('?') ? from : ''
  return (
    <p className="back">
      <Link to={{ pathname: '/cases', search }}>Back to the cases</Link>
    </p>
  )
}

function Hidden({ id, wasShown }: { id: string; wasShown: boolean }) {
  const client = useQueryClient()
  return (
    <>
      <BackToCases />
      <Heading title={wasShown ? 'You can no longer see this case' : 'Case not found'} />
      <p>
        {wasShown
          ? 'It changed meanwhile. A colleague may have it now.'
          : 'This case does not exist, or you may not see it.'}
      </p>
      <LeftOver client={client} id={id} />
      <EditedLeftOver client={client} id={id} />
      <SummaryLeftOver client={client} id={id} />
    </>
  )
}

function Problem({ isBusy, tryAgain }: { isBusy: boolean; tryAgain: () => void }) {
  return (
    <div>
      <p className="problem" role="alert">
        The case could not be loaded.
      </p>
      <button type="button" aria-disabled={isBusy} onClick={() => !isBusy && tryAgain()}>
        {isBusy ? 'Loading' : 'Try again'}
      </button>
    </div>
  )
}

function Facts({ page, user, now }: { page: Page; user: User; now: number }) {
  const { case: shown, people } = page
  const customer = people.find(({ kind }) => kind === 'customer')
  const assignee = shown.assigned_to_user_id
  return (
    <dl className="facts">
      <Fact name="Status">{STATUS[shown.status]}</Fact>
      <Fact name="Priority">{PRIORITY[shown.priority]}</Fact>
      <Fact name="Category">{CATEGORY[shown.category]}</Fact>
      <Fact name="Customer">{customer?.name ?? 'Not shown to you'}</Fact>
      <Fact name="Assigned to">
        {assignee === null ? 'Nobody' : assignee === user.id ? 'You' : nameOf(assignee, people)}
      </Fact>
      <Fact name="Opened">
        <When time={shown.created_at} now={now} />
      </Fact>
    </dl>
  )
}

function Fact({ name, children }: { name: string; children: React.ReactNode }) {
  return (
    <div>
      <dt>{name}</dt>
      <dd>{children}</dd>
    </div>
  )
}

/** Taking a case that nobody has (D86). Of two people at the same moment, the API lets one. */
function Claim({ page, user }: { page: Page; user: User }) {
  const client = useQueryClient()
  const { case: shown } = page
  const [message, setMessage] = useState('')
  const status = useRef<HTMLParagraphElement>(null)
  // At once, and not after the next drawing: a double click is faster than that.
  const isBusy = useRef(false)
  const claim = useMutation({
    mutationFn: () => claimCase(shown.id),
    onSettled: async (_data, error) => {
      if (error instanceof ApiError && error.status === 401) return
      void client.invalidateQueries({ queryKey: ['cases'] })
      // Who has the case may ask for a draft.
      void client.invalidateQueries({ queryKey: draftKey(shown.id) })
      // The name of the customer may be shown by now (D37).
      void client.invalidateQueries({ queryKey: notesKey(shown.id) })
      // What is true now, also if the answer was lost. If the case is hidden by now, the
      // page says so.
      await client.refetchQueries({ queryKey: caseKey(shown.id) })
      const now = client.getQueryData<Page>(caseKey(shown.id))?.case.assigned_to_user_id ?? null
      isBusy.current = false
      setMessage(outcome(error, now, user.id))
      status.current?.focus()
    },
  })
  const isOffered =
    user.roles.includes('support_agent') &&
    shown.assigned_to_user_id === null &&
    shown.team_id !== null &&
    CLAIMABLE.includes(shown.status)

  return (
    <div className="claim">
      <p ref={status} role="status" tabIndex={-1}>
        {message}
      </p>
      {isOffered && (
        <button
          type="button"
          className="primary"
          aria-disabled={claim.isPending}
          onClick={() => {
            if (isBusy.current || claim.isPending) return
            isBusy.current = true
            setMessage('')
            claim.mutate()
          }}
        >
          {claim.isPending ? 'Taking the case' : 'Take this case'}
        </button>
      )}
    </div>
  )
}

function outcome(error: Error | null, assignee: string | null, me: string): string {
  if (assignee === me) return 'You have this case now.'
  if (assignee !== null) return 'A colleague was faster. The case is theirs now.'
  if (!(error instanceof ApiError) || error.isUnreachable || error.status === 500) {
    return 'Serviqra cannot be reached, so we do not know whether it worked. Try again.'
  }
  if (error.code === 'stale_version' || error.code === 'concurrent_update') {
    return 'The case changed at the same moment. Try again.'
  }
  return error.message || 'You cannot take this case.'
}
