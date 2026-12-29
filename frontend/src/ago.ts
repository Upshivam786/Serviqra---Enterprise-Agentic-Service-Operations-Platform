const relative = new Intl.RelativeTimeFormat('en', { numeric: 'auto' })
const day = new Intl.DateTimeFormat('en-GB', { dateStyle: 'medium' })
const UNITS = [
  ['day', 86_400],
  ['hour', 3_600],
  ['minute', 60],
] as const

export function ago(date: Date, now: number): string {
  const seconds = Math.max(0, (now - date.getTime()) / 1000)
  if (seconds >= 30 * 86_400) return day.format(date)
  for (const [unit, length] of UNITS) {
    if (seconds >= length) return relative.format(-Math.floor(seconds / length), unit)
  }
  return 'Just now'
}

/**
 * How long is left. From a day on, by the calendar: what ends next Tuesday ends "in 7 days"
 * all of this Tuesday. Below that rounded down, so nobody counts on time that is not there.
 */
export function until(date: Date, now: number): string {
  const seconds = (date.getTime() - now) / 1000
  if (seconds >= 86_400) {
    return relative.format(Math.round((midnight(date) - midnight(new Date(now))) / 86_400_000), 'day')
  }
  for (const [unit, length] of UNITS) {
    if (seconds >= length) return relative.format(Math.floor(seconds / length), unit)
  }
  return 'in less than a minute'
}

function midnight(date: Date): number {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime()
}
