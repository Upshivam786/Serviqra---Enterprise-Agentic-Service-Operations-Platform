import { useState } from 'react'
import { When } from '../When.tsx'
import { Written } from './Messages.tsx'
import { nameOf } from './names.ts'
import { CATEGORY, PRIORITY, STATUS, type CaseEvent, type Person } from './words.ts'

/** While it is closed there is no list: Firefox would copy one of empty lines with the page. */
export function History(props: { events: CaseEvent[]; people: Person[]; now: number }) {
  const [isOpen, setIsOpen] = useState(false)
  return (
    <details className="history" onToggle={(change) => setIsOpen(change.currentTarget.open)}>
      <summary>History</summary>
      {isOpen && (
        <ol>
          {props.events.map((event) => (
            <li key={event.id}>
              <p>
                {nameOf(event.actor_user_id, props.people)} {whatHappened(event, props.people)}{' '}
                <When time={event.occurred_at} now={props.now} />
              </p>
              {event.reason && <Written text={event.reason} />}
              {event.resolution_summary && <Written text={event.resolution_summary} />}
            </li>
          ))}
        </ol>
      )}
    </details>
  )
}

function whatHappened(event: CaseEvent, people: Person[]): string {
  const { from, to, status, run_id: byAi } = event.details as Record<string, string | null | undefined>
  switch (event.event_type) {
    case 'created':
      return 'opened the case'
    case 'status_changed':
      return `changed the status${change(STATUS, event.from_status, event.to_status)}`
    case 'closure_confirmed':
      return 'confirmed that the case is done'
    case 'reopened':
      return 'opened the case again'
    case 'team_assigned':
      return to ? 'gave the case to a team' : 'took the case out of its team'
    case 'assigned':
      return `gave the case to ${nameOf(to ?? null, people)}`
    case 'claimed':
      return 'took the case'
    case 'unassigned':
      return `took the case away from ${nameOf(from ?? null, people)}`
    case 'priority_changed':
      return `changed the priority${change(PRIORITY, from, to)}`
    case 'category_changed':
      return `changed the category${change(CATEGORY, from, to)}`
    case 'customer_note_added':
      return 'wrote a message'
    case 'internal_note_added':
      return 'wrote an internal note'
    case 'approval_requested':
      return `asked for the approval of a refund${byAi ? ', through the AI' : ''}`
    case 'approval_decided':
    case 'approval_finished':
      return `changed the request for a refund${status ? ` to: ${status.replaceAll('_', ' ')}` : ''}`
  }
}

function change(words: Record<string, string>, from?: string | null, to?: string | null): string {
  const before = from ? ` from ${words[from] ?? from}` : ''
  return `${before}${to ? ` to ${words[to] ?? to}` : ''}`
}
