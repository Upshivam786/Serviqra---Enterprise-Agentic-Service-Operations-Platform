import { expect, test } from 'vitest'
import { ago } from './ago.ts'

const now = Date.UTC(2026, 11, 28, 12)
test.each([
  [-30, 'Just now'], // the clock of this computer is behind
  [59, 'Just now'],
  [60, '1 minute ago'],
  [3599, '59 minutes ago'],
  [7200, '2 hours ago'],
  [86_400, 'yesterday'],
  [29 * 86_400, '29 days ago'],
  [30 * 86_400, '28 Nov 2026'],
])('%i seconds: %s', (seconds, text) => {
  expect(ago(new Date(now - seconds * 1000), now)).toBe(text)
})
