import type { Person } from './words.ts'

/** Names come from the API. Whoever may not know the customer reads only "Customer" (D37). */
export function nameOf(id: string | null, people: Person[]): string {
  if (id === null) return 'The system'
  const person = people.find((one) => one.id === id)
  if (person?.kind === 'customer') return person.name ? `${person.name} (customer)` : 'Customer'
  return person?.name ?? 'Somebody'
}
