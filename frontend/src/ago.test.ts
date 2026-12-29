import { expect, test } from 'vitest'
import { ago, until } from './ago.ts'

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

test.each([
  [-5, 'in less than a minute'],
  [59, 'in less than a minute'],
  [3599, 'in 59 minutes'],
  [86_400 - 1, 'in 23 hours'],
  [86_400, 'tomorrow'],
])('in %i seconds: %s', (seconds, text) => {
  expect(until(new Date(now + seconds * 1000), now)).toBe(text)
})

test.each([
  ['right after it was made', [29, 14, 0, 5], 'in 7 days'],
  ['late on the same day', [29, 23, 59, 59], 'in 7 days'],
  ['the next day', [30, 0, 0, 0], 'in 6 days'],
  ['the day before', [35, 9, 0, 0], 'tomorrow'],
  ['the last night', [35, 23, 0, 0], 'in 15 hours'],
] as const)('a draft that lasts 7 days, %s: %s', (_when, [day, ...time], text) => {
  const end = new Date(2026, 11, 29 + 7, 14, 0, 0)
  expect(until(end, new Date(2026, 11, day, ...time).getTime())).toBe(text)
})

test('the day on which the clocks change counts as one day', () => {
  for (const month of [2, 9]) {
    const start = new Date(2026, month, 20, 12)
    expect(until(new Date(2026, month, 30, 12), start.getTime())).toBe('in 10 days')
  }
})
