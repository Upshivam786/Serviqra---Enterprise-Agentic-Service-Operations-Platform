import type { components } from '../api/schema.d.ts'

export type StaffCase = components['schemas']['StaffCaseResponse']
export type Status = StaffCase['status']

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
