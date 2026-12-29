import { useQuery, type QueryClient } from '@tanstack/react-query'
import { ApiError, get } from '../api/client.ts'
import type { CasePage, Note, NoteList, Person } from './words.ts'

// The most that the API gives at once.
export const NOTES_AT_ONCE = 100
const UUID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i

/** The API says the same about a case that does not exist and one that is hidden. */
export function isHidden(error: Error | null): boolean {
  return error instanceof ApiError && error.status === 404
}

export const caseKey = (id: string) => ['case', id]
export const notesKey = (id: string) => ['notes', id]
export const draftKey = (id: string) => ['draft', id]

/**
 * After a change, or when nobody knows whether there was one. Says whether the case and
 * its messages could be loaded, so that what the page shows of them is true again.
 */
export async function reloadCase(client: QueryClient, id: string): Promise<boolean> {
  const load = (queryKey: string[]) =>
    client.refetchQueries({ queryKey, type: 'active' }, { throwOnError: true })
  // A new message makes a draft old. If it cannot be loaded, the draft says so itself.
  const draft = load(draftKey(id)).catch(() => undefined)
  try {
    await Promise.all([load(notesKey(id)), load(caseKey(id)), draft])
    return true
  } catch {
    return false
  }
}

export function useCase(id: string) {
  return useQuery({
    queryKey: caseKey(id),
    queryFn: async ({ signal }) => {
      // Whatever stands in the address, only an ID goes into a request.
      if (!UUID.test(id)) throw new ApiError(404)
      const found = await get('/api/v1/cases/{case_id}', { params: { case_id: id }, signal })
      return found as CasePage // customers get another shape, and never come here
    },
  })
}

export type Notes = { items: Note[]; people: Person[]; earlier: number }

/** The newest notes, `pages` times 100 of them, oldest first. */
export function useNotes(id: string, pages: number, enabled: boolean) {
  return useQuery({
    queryKey: [...notesKey(id), pages],
    queryFn: ({ signal }) => loadNotes(id, pages, signal),
    enabled,
    // While earlier ones are loaded, those already shown stay.
    placeholderData: (previous) => previous,
  })
}

async function loadNotes(id: string, pages: number, signal: AbortSignal): Promise<Notes> {
  const load = async (offset: number) =>
    (await get('/api/v1/cases/{case_id}/notes', {
      params: { case_id: id },
      query: { limit: NOTES_AT_ONCE, offset },
      signal,
    })) as NoteList
  // The API counts from the oldest one. Only an answer says how many there are.
  let part = await load(0)
  const start = Math.max(0, part.total - pages * NOTES_AT_ONCE)
  if (start > 0) part = await load(start)
  const items = [...part.items]
  const people = [...part.people]
  while (part.items.length > 0 && start + items.length < part.total) {
    part = await load(start + items.length)
    items.push(...part.items)
    people.push(...part.people)
  }
  return { items, people, earlier: start }
}
