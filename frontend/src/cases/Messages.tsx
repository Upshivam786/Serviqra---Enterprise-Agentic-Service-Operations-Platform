import { useRef, useState } from 'react'
import { When } from '../When.tsx'
import { NOTES_AT_ONCE, useNotes } from './load.ts'
import { nameOf } from './names.ts'
import type { Note, Person } from './words.ts'

/** What was written on the case. The API gives only what this person may read. */
export function Messages({ id }: { id: string }) {
  const [pages, setPages] = useState(1)
  const notes = useNotes(id, pages, true)
  const list = useRef<HTMLElement>(null)
  const data = notes.data

  return (
    <section ref={list} tabIndex={-1} aria-labelledby="messages">
      <h2 id="messages">Messages and notes</h2>
      <p role="status" className="for-readers">
        {notes.isPending || notes.isPlaceholderData ? 'Loading messages' : ''}
      </p>
      {notes.isError && (
        <div>
          <p className="problem" role="alert">
            The messages could not be loaded.
          </p>
          <button
            type="button"
            aria-disabled={notes.isFetching}
            onClick={() => {
              if (!notes.isFetching) void notes.refetch().then(() => list.current?.focus())
            }}
          >
            {notes.isFetching ? 'Loading' : 'Load the messages again'}
          </button>
        </div>
      )}
      {notes.isPending && (
        <div className="grey" aria-hidden="true">
          <div />
          <div />
        </div>
      )}
      {data && data.earlier > 0 && (
        <button
          type="button"
          aria-disabled={notes.isFetching}
          onClick={() => {
            if (notes.isFetching) return
            setPages(pages + 1)
            list.current?.focus()
          }}
        >
          {`Show earlier (${Math.min(data.earlier, NOTES_AT_ONCE)} of ${data.earlier})`}
        </button>
      )}
      {data?.items.length === 0 && <p>No messages yet.</p>}
      {data && data.items.length > 0 && (
        <ol className="messages">
          {data.items.map((note) => (
            <Message key={note.id} note={note} people={data.people} now={notes.dataUpdatedAt} />
          ))}
        </ol>
      )}
    </section>
  )
}

function Message({ note, people, now }: { note: Note; people: Person[]; now: number }) {
  const isInternal = note.visibility === 'internal'
  const isFromCustomer = people.some(
    ({ id, kind }) => id === note.author_user_id && kind === 'customer',
  )
  const label = isInternal ? 'Internal note' : isFromCustomer ? 'From the customer' : 'Reply to customer'
  return (
    <li className={isInternal ? 'internal' : isFromCustomer ? 'from-customer' : 'reply'}>
      <p className="by">
        <span className="tag">{label}</span> <strong>{nameOf(note.author_user_id, people)}</strong>{' '}
        <When time={note.created_at} now={now} />
      </p>
      <Written text={note.body} />
    </li>
  )
}

/** What a person wrote: always plain text. `dir` keeps odd characters from turning the page. */
export function Written({ text }: { text: string }) {
  return (
    <p className="written" dir="auto">
      {text}
    </p>
  )
}
