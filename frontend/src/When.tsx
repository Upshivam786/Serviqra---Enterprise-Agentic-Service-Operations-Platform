import { ago } from './ago.ts'

const full = new Intl.DateTimeFormat('en-GB', { dateStyle: 'long', timeStyle: 'short' })

/** How long ago, for the eyes. Screen readers get the full date, in the person's zone. */
export function When({ time, now }: { time: string; now: number }) {
  const date = new Date(time)
  return (
    <time dateTime={time} title={full.format(date)}>
      <span aria-hidden="true">{ago(date, now)}</span>
      <span className="for-readers">{full.format(date)}</span>
    </time>
  )
}
