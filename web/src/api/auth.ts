import { apiJson, ApiError } from './client'

// POST /auth/login, POST /auth/logout, GET /auth/me (repo root src/api/auth.py).
// The session lives in an HttpOnly cookie the browser sends on its own; this
// module never sees it.

export interface LoginRequest {
  username: string
  password: string
}

export interface AccountResponse {
  username: string
}

/** Why a login was refused, as the sign-in form explains it. */
export type LoginRefusal =
  | { kind: 'invalid' }
  | { kind: 'locked'; retryAfterSeconds: number }
  | { kind: 'busy' }
  | { kind: 'unavailable' }
  | { kind: 'other'; message: string }

/** The `detail.reason` of an API refusal, when the body carries one. */
export function errorReason(err: unknown): string | undefined {
  if (!(err instanceof ApiError)) return undefined
  const value = (err.body as { detail?: { reason?: unknown } } | undefined)?.detail?.reason
  return typeof value === 'string' ? value : undefined
}

export async function getMe(signal?: AbortSignal): Promise<AccountResponse> {
  return apiJson<AccountResponse>('/auth/me', { signal })
}

export async function login(req: LoginRequest): Promise<AccountResponse> {
  return apiJson<AccountResponse>('/auth/login', {
    method: 'POST',
    body: { ...req },
  })
}

export async function logout(): Promise<void> {
  return apiJson<void>('/auth/logout', { method: 'POST' })
}

/** Turn a failed `login` call into what the form shows. */
export function loginRefusal(err: unknown): LoginRefusal {
  const reason = errorReason(err)
  if (reason === 'invalid') return { kind: 'invalid' }
  if (reason === 'busy') return { kind: 'busy' }
  if (reason === 'auth_unavailable') return { kind: 'unavailable' }
  if (reason === 'locked') {
    const detail = (err as ApiError).body as { detail?: { retry_after?: unknown } }
    const seconds = Number(detail.detail?.retry_after)
    return { kind: 'locked', retryAfterSeconds: Number.isFinite(seconds) && seconds > 0 ? seconds : 60 }
  }
  return { kind: 'other', message: err instanceof Error ? err.message : String(err) }
}
