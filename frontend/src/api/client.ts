import type { components, paths } from './schema.d.ts'

export type User = components['schemas']['UserResponse']
type Draft = components['schemas']['DraftResponse']

type Get<P extends keyof paths> = paths[P] extends { get: infer G } ? G : never
export type GetPath = {
  [P in keyof paths]: Get<P> extends { responses: { 200: unknown } } ? P : never
}[keyof paths]
export type Answer<P extends GetPath> =
  Get<P> extends { responses: { 200: { content: { 'application/json': infer A } } } } ? A : never
export type Query<P extends GetPath> =
  Get<P> extends { parameters: { query?: infer Q } } ? NonNullable<Q> : never

// Longer than the API waits for a free database connection.
const TIMEOUT_MS = 20_000

/** An answer that is not a success. Status 0: there was no answer at all. */
export class ApiError extends Error {
  readonly status: number
  readonly code: string | null
  readonly retryAfterSeconds: number | null

  constructor(status: number, message = '', code: string | null = null, retryAfter = '') {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.code = code
    this.retryAfterSeconds = /^\d+$/.test(retryAfter) ? Number(retryAfter) : null
  }

  /** Nobody answered, or the service says that it is busy. Trying again can help. */
  get isUnreachable(): boolean {
    return this.status === 0 || this.status >= 502
  }
}

async function request(
  method: 'GET' | 'POST' | 'DELETE',
  path: string,
  {
    body,
    signal,
    headers,
  }: { body?: unknown; signal?: AbortSignal; headers?: Record<string, string> } = {},
): Promise<unknown> {
  const timeout = AbortSignal.timeout(TIMEOUT_MS)
  try {
    const response = await fetch(path, {
      method,
      // The cookie of the session goes along by itself, and only to our own address.
      credentials: 'same-origin',
      cache: 'no-store',
      redirect: 'error',
      headers: { ...(body === undefined ? {} : { 'Content-Type': 'application/json' }), ...headers },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    })
    if (!response.ok) throw await failure(response)
    return response.status === 204 ? undefined : await response.json()
  } catch (error) {
    // Cancelled by the app itself: nothing went wrong.
    if (error instanceof ApiError || signal?.aborted) throw error
    throw new ApiError(0)
  }
}

async function failure(response: Response): Promise<ApiError> {
  const body: unknown = await response.json().catch(() => null)
  const { detail, code } = (body ?? {}) as { detail?: unknown; code?: unknown }
  return new ApiError(
    response.status,
    typeof detail === 'string' ? detail : '',
    typeof code === 'string' ? code : null,
    response.headers.get('Retry-After') ?? '',
  )
}

type Params = Record<string, string>

/** Puts IDs into an address such as `/cases/{case_id}`. */
function fill(path: string, params: Params = {}): string {
  return path.replace(/\{(\w+)\}/g, (_, name: string) => encodeURIComponent(params[name]))
}

export async function get<P extends GetPath>(
  path: P,
  options: { params?: Params; query?: Query<P>; signal?: AbortSignal } = {},
): Promise<Answer<P>> {
  const { params, query, signal } = options
  const search = new URLSearchParams()
  for (const [name, value] of Object.entries(query ?? {})) {
    if (value !== undefined && value !== null) search.set(name, String(value))
  }
  const filled = fill(path, params)
  const address = search.size ? `${filled}?${search}` : filled
  return (await request('GET', address, { signal })) as Answer<P>
}

const CLAIM = '/api/v1/cases/{case_id}/claim' satisfies keyof paths

export async function claimCase(caseId: string): Promise<void> {
  await request('POST', fill(CLAIM, { case_id: caseId }))
}

const STATUS = '/api/v1/cases/{case_id}/status' satisfies keyof paths

/** Based on one version of the case: if it changed since, the API refuses and saves nothing. */
export async function changeStatus(
  caseId: string,
  body: components['schemas']['CaseStatusRequest'],
): Promise<void> {
  await request('POST', fill(STATUS, { case_id: caseId }), { body })
}

const WRITE = {
  reply: '/api/v1/cases/{case_id}/replies',
  internal: '/api/v1/cases/{case_id}/internal-notes',
} as const satisfies Record<string, keyof paths>

/** Sent again with the same key and text, it is saved only once. */
export async function addNote(
  caseId: string,
  note: { kind: keyof typeof WRITE; text: string; key: string },
): Promise<void> {
  await request('POST', fill(WRITE[note.kind], { case_id: caseId }), {
    body: { body: note.text },
    headers: { 'Idempotency-Key': note.key },
  })
}

const DRAFTS = '/api/v1/cases/{case_id}/drafts' satisfies keyof paths

/** Asked again while one is being made, the API answers with the same one. */
export async function askForDraft(caseId: string): Promise<Draft> {
  return (await request('POST', fill(DRAFTS, { case_id: caseId }))) as Draft
}

const DECIDE = {
  classification: {
    accept: '/api/v1/cases/{case_id}/drafts/{draft_id}/classification/accept',
    reject: '/api/v1/cases/{case_id}/drafts/{draft_id}/classification/reject',
  },
  reply: {
    accept: '/api/v1/cases/{case_id}/drafts/{draft_id}/reply/accept',
    reject: '/api/v1/cases/{case_id}/drafts/{draft_id}/reply/reject',
  },
} as const satisfies Record<string, Record<string, keyof paths>>

const ids = (draft: Draft) => ({ case_id: draft.case_id, draft_id: draft.id })

export async function acceptClassification(
  draft: Draft,
  body: components['schemas']['ClassificationAcceptRequest'],
): Promise<Draft> {
  return (await request('POST', fill(DECIDE.classification.accept, ids(draft)), { body })) as Draft
}

export async function rejectPart(
  draft: Draft,
  part: keyof typeof DECIDE,
  reason: components['schemas']['RejectionReason'],
): Promise<Draft> {
  return (await request('POST', fill(DECIDE[part].reject, ids(draft)), {
    body: { reason },
  })) as Draft
}

const PREVIEW = '/api/v1/cases/{case_id}/drafts/{draft_id}/reply/preview' satisfies keyof paths

/** Changes nothing: what the customer would get, and what no source proves. */
export async function previewReply(
  draft: Draft,
  text: string,
): Promise<components['schemas']['ReplyPreviewResponse']> {
  return (await request('POST', fill(PREVIEW, ids(draft)), {
    body: { text },
  })) as components['schemas']['ReplyPreviewResponse']
}

/** Sends it to the customer. The API does so at most once for each draft. */
export async function acceptReply(
  draft: Draft,
  body: components['schemas']['ReplyAcceptRequest'],
): Promise<Draft> {
  return (await request('POST', fill(DECIDE.reply.accept, ids(draft)), { body })) as Draft
}

const SESSION = '/api/v1/auth/session' satisfies keyof paths

export async function startSession(email: string, password: string): Promise<User> {
  return (await request('POST', SESSION, { body: { email, password } })) as User
}

export async function endSession(): Promise<void> {
  await request('DELETE', SESSION)
}
