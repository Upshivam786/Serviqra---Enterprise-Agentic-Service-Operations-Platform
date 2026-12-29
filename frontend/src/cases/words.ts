import type { components } from '../api/schema.d.ts'

export type StaffCase = components['schemas']['StaffCaseResponse']
export type CasePage = components['schemas']['StaffCasePageResponse']
export type CaseEvent = CasePage['events'][number]
export type Person = CasePage['people'][number]
export type NoteList = components['schemas']['StaffNoteListResponse']
export type Note = NoteList['items'][number]
export type Status = StaffCase['status']
export type Draft = components['schemas']['DraftResponse']
export type Citation = Draft['citations'][number]
export type Decision = NonNullable<NonNullable<Draft['classification' | 'reply']>['decision']>
export type Reason = components['schemas']['RejectionReason']

// A value that the API adds breaks the build here, and not the screen.
export const STATUS: Record<Status, string> = {
  open: 'Open',
  in_progress: 'In progress',
  waiting_for_approval: 'Waiting for approval',
  waiting_for_customer: 'Waiting for customer',
  escalated: 'Escalated',
  resolved: 'Resolved',
  closed: 'Closed',
}

export const PRIORITY: Record<StaffCase['priority'], string> = {
  low: 'Low',
  medium: 'Medium',
  high: 'High',
  critical: 'Critical',
}

export const CATEGORY: Record<StaffCase['category'], string> = {
  account_access: 'Account and access',
  billing_payments: 'Billing and payments',
  orders_delivery: 'Orders and delivery',
  refunds_returns: 'Refunds and returns',
  technical_support: 'Technical support',
  general_inquiry: 'General question',
}

export const REASON: Record<Reason, string> = {
  wrong_facts: 'Wrong facts',
  wrong_source: 'Wrong or missing source',
  misses_question: 'Misses the question',
  wrong_tone: 'Wrong tone',
  not_needed: 'Not needed',
}

export const OUTDATED: Record<Draft['outdated_reasons'][number], string> = {
  case_closed: 'The case was closed.',
  reassigned: 'The case has changed hands since.',
  new_message: 'There is a new message on the case.',
  order_changed: 'The order of the case changed.',
  source_changed: 'A source of the reply was replaced or removed.',
}

// The API keeps these as plain words.
export const VERDICT: Record<string, string> = {
  answered: 'answered by the documents',
  partly: 'only partly answered by the documents',
  not_answered: 'not answered by the documents',
  contradictory: 'the documents contradict each other',
}
