/**
 * Who is signed in. The session itself is a cookie that this code cannot read: it only
 * asks the API who it belongs to. Everything is kept in memory and nowhere else.
 */
import { MutationCache, QueryCache, QueryClient, useQuery } from '@tanstack/react-query'
import { ApiError, endSession, get, startSession, type User } from './api/client.ts'
import { unsentOf } from './cases/unsent.ts'

export type Session =
  | { state: 'in'; user: User }
  | { state: 'out'; why?: 'ended' | 'not-staff' }

const KEY = ['session']
const STAFF: readonly User['roles'][number][] = [
  'support_agent',
  'manager',
  'administrator',
  'auditor',
]

// Tells the other tabs of this browser, which share the cookie. It carries no data.
const tabs = new BroadcastChannel('serviqra-session')

export function createQueryClient(retryDelay = 1000): QueryClient {
  const client = new QueryClient({
    mutationCache: new MutationCache({
      onError: (error) => {
        if (error instanceof ApiError && error.status === 401) {
          forget(client, { state: 'out', why: 'ended' })
        }
      },
    }),
    queryCache: new QueryCache({
      onError: (error, query) => {
        if (error instanceof ApiError && error.status === 401 && query.queryKey[0] !== KEY[0]) {
          forget(client, { state: 'out', why: 'ended' })
        }
      },
    }),
    defaultOptions: {
      queries: {
        retry: (count, error) => count < 2 && error instanceof ApiError && error.isUnreachable,
        retryDelay,
        // Each read by an administrator or auditor is recorded, so only people cause one.
        refetchOnWindowFocus: false,
        refetchOnReconnect: false,
        // Without a network, fail and say so, instead of waiting silently.
        networkMode: 'always',
      },
      mutations: { retry: false, networkMode: 'always' },
    },
  })
  return client
}

/** Follow what other tabs do: somebody signed out there, or somebody else signed in. */
export function followOtherTabs(client: QueryClient): () => void {
  const reload = () => {
    dropData(client)
    void client.resetQueries({ queryKey: KEY })
  }
  tabs.addEventListener('message', reload)
  return () => tabs.removeEventListener('message', reload)
}

export function useSession() {
  return useQuery({
    queryKey: KEY,
    queryFn: async ({ client, signal }) => {
      const session = await read(signal)
      keepUnsent(client, session)
      return session
    },
    staleTime: Infinity,
    gcTime: Infinity,
  })
}

async function read(signal: AbortSignal): Promise<Session> {
  try {
    return await staffOnly(await get('/api/v1/auth/me', { signal }))
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) return { state: 'out' }
    throw error
  }
}

/** Not a protection, which is the task of the API: customers have no screens here. */
async function staffOnly(user: User): Promise<Session> {
  if (user.roles.some((role) => STAFF.includes(role))) return { state: 'in', user }
  await endSession()
  return { state: 'out', why: 'not-staff' }
}

export async function signIn(client: QueryClient, email: string, password: string) {
  const session = await staffOnly(await startSession(email, password))
  forget(client, session)
  tabs.postMessage('changed')
}

/** Fails if the API did not confirm it: then the person is still signed in. */
export async function signOut(client: QueryClient) {
  // An answer that is still on its way could otherwise renew the cookie afterwards.
  await client.cancelQueries()
  await endSession()
  forget(client, { state: 'out' })
  tabs.postMessage('changed')
}

function forget(client: QueryClient, session: Session) {
  dropData(client)
  keepUnsent(client, session)
  client.setQueryData<Session>(KEY, session)
}

/** Unsent texts wait for the same person only, after a session that ended by itself. */
function keepUnsent(client: QueryClient, session: Session) {
  if (session.state === 'out' && session.why === 'ended') return
  unsentOf(client).keepOnlyFor(session.state === 'in' ? session.user.id : null)
}

/** Everything but the session. Also called once no page is left that could ask again. */
export function dropData(client: QueryClient) {
  const data = { predicate: (query: { queryKey: readonly unknown[] }) => query.queryKey[0] !== KEY[0] }
  void client.cancelQueries(data)
  client.removeQueries(data)
  client.getMutationCache().clear()
}
