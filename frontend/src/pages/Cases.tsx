import { useQuery } from '@tanstack/react-query'
import { useRef } from 'react'
import { Link, useSearchParams } from 'react-router'
import { ApiError, get, type User } from '../api/client.ts'
import { PRIORITY, STATUS, type StaffCase, type Status } from '../cases/words.ts'
import { Heading } from '../Heading.tsx'
import { When } from '../When.tsx'

const PAGE_SIZE = 50
// The API takes no offset beyond 10,000.
const LAST_PAGE = 201

const VIEWS = {
  mine: { assigned: 'me', name: 'Mine', empty: 'No case is assigned to you.' },
  unassigned: {
    assigned: 'none',
    name: 'Unassigned in my teams',
    empty: 'No case of your teams is unassigned.',
  },
  all: { assigned: undefined, name: 'All', empty: 'There are no cases.' },
} as const
type View = keyof typeof VIEWS

/**
 * The cases that the API lets this person see. The filters stand in the address, so that
 * links and the back button work. They hold no text of a case.
 */
export function Cases({ user }: { user: User }) {
  const [search, setSearch] = useSearchParams()
  const list = useRef<HTMLElement>(null)
  const statusField = useRef<HTMLSelectElement>(null)
  const isAgent = user.roles.includes('support_agent')
  const { view, status, page } = readAddress(search, isAgent)
  const seesAll = user.roles.some((role) => role !== 'support_agent')

  const cases = useQuery({
    queryKey: ['cases', view, status, page],
    queryFn: ({ signal }) =>
      get('/api/v1/cases', {
        query: {
          assigned: VIEWS[view].assigned,
          status,
          limit: PAGE_SIZE,
          offset: (page - 1) * PAGE_SIZE,
        },
        signal,
      }),
  })
  // Only customers get the other shape, and they never come here.
  const rows = cases.data?.items as StaffCase[] | undefined
  const total = cases.data?.total ?? 0

  function address(change: { view?: View; status?: Status | null; page?: number }) {
    const next = { view, status, page: 1, ...change }
    const params = new URLSearchParams({ view: next.view })
    if (next.status) params.set('status', next.status)
    if (next.page > 1) params.set('page', String(next.page))
    return params
  }

  function turnTo(next: number) {
    setSearch(address({ page: next }))
    list.current?.focus()
  }

  return (
    <>
      <Heading title="Cases" />
      <div className="filters">
        {isAgent && (
          <nav aria-label="Which cases">
            {(Object.keys(VIEWS) as View[]).map((key) => (
              <Link
                key={key}
                to={{ search: `?${address({ view: key })}` }}
                aria-current={key === view ? 'page' : undefined}
              >
                {key === 'unassigned' && seesAll ? 'Unassigned' : VIEWS[key].name}
              </Link>
            ))}
          </nav>
        )}
        <label>
          Status{' '}
          <select
            ref={statusField}
            value={status ?? ''}
            onChange={(event) => setSearch(address({ status: event.target.value as Status }))}
          >
            <option value="">Any</option>
            {Object.entries(STATUS).map(([value, name]) => (
              <option key={value} value={value}>
                {name}
              </option>
            ))}
          </select>
        </label>
      </div>

      <section ref={list} tabIndex={-1} aria-label={`List of cases, page ${page}`}>
        <p role="status" className="for-readers">
          {cases.isPending ? 'Loading cases' : rows && `${total} ${total === 1 ? 'case' : 'cases'}`}
        </p>
        {cases.isError && (
          <Problem
            error={cases.error}
            isBusy={cases.isFetching}
            tryAgain={() => void cases.refetch().then(() => list.current?.focus())}
          />
        )}
        {cases.isPending && <GreyRows />}
        {rows && rows.length > 0 && <Table rows={rows} now={cases.dataUpdatedAt} from={`?${search}`} />}
        {rows?.length === 0 && total > 0 && (
          <p>
            This page is empty by now.{' '}
            <Link to={{ search: `?${address({})}` }}>Go to the first page</Link>
          </p>
        )}
        {rows && total === 0 && !status && <p>{emptyText(view, seesAll)}</p>}
        {rows && total === 0 && status && (
          <p>
            No case matches.{' '}
            <button
              type="button"
              onClick={() => {
                setSearch(address({ status: null }))
                statusField.current?.focus()
              }}
            >
              Show every status
            </button>
          </p>
        )}
      </section>

      {rows && total > 0 && (
        <nav className="pages" aria-label="Pages">
          <span>
            {rows.length > 0 &&
              `${(page - 1) * PAGE_SIZE + 1} to ${(page - 1) * PAGE_SIZE + rows.length} of ${total}`}
          </span>
          <button type="button" disabled={page === 1} onClick={() => turnTo(page - 1)}>
            Back
          </button>
          <button
            type="button"
            disabled={page * PAGE_SIZE >= total || page >= LAST_PAGE}
            onClick={() => turnTo(page + 1)}
          >
            Next
          </button>
        </nav>
      )}
    </>
  )
}

/** Whatever somebody writes into the address, only known values are used. */
function readAddress(search: URLSearchParams, isAgent: boolean) {
  const view = search.get('view') ?? ''
  const status = search.get('status') ?? ''
  const page = Number(search.get('page') ?? 1)
  return {
    view: (isAgent && Object.hasOwn(VIEWS, view) ? view : isAgent ? 'mine' : 'all') as View,
    status: Object.hasOwn(STATUS, status) ? (status as Status) : undefined,
    page: Number.isInteger(page) && page >= 1 && page <= LAST_PAGE ? page : 1,
  }
}

function emptyText(view: View, seesAll: boolean) {
  return view === 'unassigned' && seesAll ? 'No case is unassigned.' : VIEWS[view].empty
}

function Problem(props: { error: Error; isBusy: boolean; tryAgain: () => void }) {
  const { error } = props
  if (error instanceof ApiError && error.code === 'role_conflict') {
    return (
      <p className="problem" role="alert">
        Your account has roles that do not go together. Ask an administrator.
      </p>
    )
  }
  return (
    <div>
      <p className="problem" role="alert">
        The cases could not be loaded.
      </p>
      <button
        type="button"
        aria-disabled={props.isBusy}
        onClick={() => !props.isBusy && props.tryAgain()}
      >
        {props.isBusy ? 'Loading' : 'Try again'}
      </button>
    </div>
  )
}

function GreyRows() {
  return (
    <div className="grey" aria-hidden="true">
      {[1, 2, 3, 4, 5].map((n) => (
        <div key={n} />
      ))}
    </div>
  )
}

/** The roles are written out, because the narrow layout would otherwise take them away. */
function Table({ rows, now, from }: { rows: StaffCase[]; now: number; from: string }) {
  return (
    <table role="table">
      <caption className="for-readers">Cases, newest first</caption>
      <thead role="rowgroup">
        <tr role="row">
          {['Number', 'Subject', 'Status', 'Priority', 'Opened'].map((name) => (
            <th key={name} role="columnheader" scope="col">
              {name}
            </th>
          ))}
        </tr>
      </thead>
      <tbody role="rowgroup">
        {rows.map((row) => (
          <tr key={row.id} role="row">
            <th role="rowheader" scope="row">
              {row.case_number}
            </th>
            <td role="cell" className="subject">
              {/* The way back keeps the filters. */}
              <Link to={`/cases/${row.id}`} state={{ from }}>
                {row.subject}
              </Link>
            </td>
            <td role="cell">{STATUS[row.status]}</td>
            <td role="cell">{PRIORITY[row.priority]}</td>
            <td role="cell">
              <When time={row.created_at} now={now} />
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}
