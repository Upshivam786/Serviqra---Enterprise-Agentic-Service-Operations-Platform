import type {
  CaseEvent,
  CasePage,
  Draft,
  Note,
  NoteList,
  Person,
  StaffCase,
} from '../cases/words.ts'

const id = (n: number) => `00000000-0000-0000-0000-${String(n).padStart(12, '0')}`

// The user IDs. The agent of setup.tsx is number 1.
export const ME = id(1)
export const COLLEAGUE = id(2)
export const CUSTOMER = id(12)
export const TEAM = id(500)

export function sample(n: number, changes: Partial<StaffCase> = {}): StaffCase {
  return {
    id: id(n),
    case_number: `CASE-${String(n).padStart(6, '0')}`,
    order_id: null,
    subject: `Sample ${n}`,
    description: 'The text of the case',
    category: 'refunds_returns',
    status: 'open',
    version: 1,
    created_at: '2026-01-05T10:00:00Z',
    updated_at: '2026-01-05T10:00:00Z',
    resolved_at: null,
    closed_at: null,
    customer_id: id(900),
    created_by_user_id: CUSTOMER,
    team_id: null,
    assigned_to_user_id: null,
    priority: 'medium',
    ...changes,
  }
}

export const people: Person[] = [
  { id: ME, kind: 'staff', name: 'Synthetic Agent' },
  { id: COLLEAGUE, kind: 'staff', name: 'Carl Colleague' },
  { id: CUSTOMER, kind: 'customer', name: 'Cleo Customer' },
]

export function event(changes: Partial<CaseEvent>): CaseEvent {
  return {
    id: crypto.randomUUID(),
    occurred_at: '2026-01-05T10:00:00Z',
    event_type: 'created',
    from_status: null,
    to_status: null,
    visibility: 'internal',
    actor_user_id: ME,
    details: {},
    reason: null,
    resolution_summary: null,
    ...changes,
  }
}

export function page(changes: Partial<StaffCase> = {}, more: Partial<CasePage> = {}): CasePage {
  return { case: sample(7, changes), events: [], people, status_changes: [], ...more }
}

export function note(n: number, changes: Partial<Note> = {}): Note {
  return {
    id: id(1000 + n),
    created_at: '2026-01-05T11:00:00Z',
    visibility: 'customer',
    author_user_id: CUSTOMER,
    body: `Message ${n}`,
    ...changes,
  }
}

export function noteList(items: Note[], more: Partial<NoteList> = {}): NoteList {
  return { items, total: items.length, people, ...more }
}

export const DRAFT = id(3000)

/** A finished draft of case 7: one sentence without a source, and one with. */
export function draft(changes: Partial<Draft> = {}): Draft {
  return {
    id: DRAFT,
    case_id: id(7),
    kind: 'draft',
    status: 'ready',
    requested_by_user_id: ME,
    created_at: '2026-01-05T12:00:00Z',
    finished_at: '2026-01-05T12:01:00Z',
    message: null,
    handover_reason: null,
    failure_code: null,
    approval_request_id: null,
    case_changes: null,
    provider: 'fake',
    model: 'fake-model',
    prompt_version: 1,
    case_version: 4,
    state: 'open',
    expires_at: new Date(Date.now() + 7 * 86_400_000 - 5_000).toISOString(),
    outdated_reasons: [],
    messages_left_out: false,
    summary: 'The kettle leaks.',
    questions: [{ text: 'Can I return it?', verdict: 'answered' }],
    classification: {
      category: 'refunds_returns',
      category_reason: 'It is about a return.',
      priority: 'high',
      priority_reason: 'It leaks.',
      decision: null,
    },
    reply: { text: 'Thank you.\nYou can return it within 30 days.', decision: null },
    citations: [
      {
        question: 1,
        sentence: 2,
        available: true,
        title: 'Returns policy',
        version: 3,
        section: 'Part 1',
        quotation: 'Items may be returned within 30 days.',
      },
    ],
    ...changes,
  }
}

export const working: Partial<Draft> = {
  status: 'running',
  finished_at: null,
  state: null,
  expires_at: null,
  summary: null,
  questions: [],
  classification: null,
  reply: null,
  citations: [],
}

export const decision = {
  outcome: 'rejected',
  reason: 'wrong_tone',
  changed_share: null,
  decided_by_user_id: ME,
  decided_at: '2026-01-05T13:00:00Z',
} as const
