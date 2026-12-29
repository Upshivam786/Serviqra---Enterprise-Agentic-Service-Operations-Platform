/** The app in a real browser, with an API that answers what the test says. */
import { cleanup, render } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, vi } from 'vitest'
import { App } from '../App.tsx'
import type { User } from '../api/client.ts'
import '../index.css'
import { createQueryClient } from '../session.ts'

afterEach(cleanup)

export const agent: User = {
  id: '00000000-0000-0000-0000-000000000001',
  email: 'agent@example.com',
  full_name: 'Synthetic Agent',
  roles: ['support_agent'],
}

export type Reply = Response | Error | Promise<Response>
type Handler = (url: URL, options: RequestInit) => Reply

export function json(body: unknown, status = 200, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), { status, headers })
}

export const refusal = (status: number, code: string, detail = '', headers = {}) =>
  json({ detail, code }, status, headers)

export const signedOut = () => json({ detail: 'Invalid or missing credentials' }, 401)

/** A case has no draft, unless the test says so. */
function withoutDrafts(method: string, url: URL): Handler | undefined {
  const isList = method === 'GET' && /^\/api\/v1\/cases\/[^/]+\/drafts$/.test(url.pathname)
  return isList ? () => json({ items: [], total: 0 }) : undefined
}

/** Answers by `METHOD /path`. A request without an answer fails the test by its message. */
export function fakeApi(handlers: Record<string, Handler>) {
  const requests: { method: string; url: URL; options: RequestInit }[] = []
  vi.stubGlobal('fetch', async (path: string, options: RequestInit) => {
    const url = new URL(path, location.origin)
    const method = options.method ?? 'GET'
    requests.push({ method, url, options })
    const handler = handlers[`${method} ${url.pathname}`] ?? withoutDrafts(method, url)
    if (!handler) throw new Error(`no answer for ${method} ${url.pathname}`)
    const reply = await handler(url, options)
    if (reply instanceof Error) throw reply
    return reply
  })
  return requests
}

export function open(path: string) {
  const client = createQueryClient(1)
  render(
    <MemoryRouter initialEntries={[path]}>
      <App client={client} />
    </MemoryRouter>,
  )
  return client
}
