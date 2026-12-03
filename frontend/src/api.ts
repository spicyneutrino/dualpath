type CognitoConfig = {
  authority: string
  client_id: string
  domain: string
  redirect_uri?: string
  scope?: string
}

type AuthConfig = {
  auth_mode: 'local_dev' | 'cognito_jwt'
  extraction_mode: string
  cognito: CognitoConfig | null
}

type ReturnLocation = { cohort: string | null; hash: string }
type OidcUser = { expired: boolean; id_token?: string; state?: unknown }
type OidcManager = {
  getUser(): Promise<OidcUser | null>
  signinRedirect(options: { state: ReturnLocation }): Promise<void>
  signinRedirectCallback(): Promise<OidcUser>
  removeUser(): Promise<void>
}
type Oidc = {
  UserManager: new (settings: object) => OidcManager
  InMemoryWebStorage: new () => Storage
  WebStorageStateStore: new (settings: { store: Storage }) => object
}

export type Settings = {
  extraction_mode: string
  auth_mode: AuthConfig['auth_mode']
  actor: string
  display_name: string | null
  email: string | null
  school_id: string | null
  async_processing: boolean
  presigned_uploads: boolean
}

export class RequestError extends Error {
  constructor(public status: number, message: string) {
    super(message)
  }
}

export class SignInCallbackError extends Error {}

function finishCallback(state: unknown) {
  const url = new URL(location.href)
  for (const key of ['state', 'code', 'error', 'error_description', 'error_uri', 'session_state']) {
    url.searchParams.delete(key)
  }
  if (state && typeof state === 'object') {
    if ('cohort' in state && typeof state.cohort === 'string') url.searchParams.set('cohort', state.cohort)
    if ('hash' in state && typeof state.hash === 'string' && /^#\/(queue|groups|follow-ups|imports|case)(\/[^/]+)?$/.test(state.hash)) {
      url.hash = state.hash
    }
  }
  history.replaceState({}, '', url)
}

async function checked(response: Response) {
  if (response.ok) return response
  const payload: { detail?: unknown } = await response.json().catch(() => ({}))
  throw new RequestError(
    response.status,
    typeof payload.detail === 'string' ? payload.detail : `Request failed (${response.status}).`,
  )
}

async function loadOidc(): Promise<Oidc> {
  const browser = window as Window & { oidc?: Oidc }
  if (!browser.oidc) {
    await new Promise<void>((resolve, reject) => {
      const script = document.createElement('script')
      script.src = '/vendor/oidc-client-ts.min.js'
      script.onload = () => resolve()
      script.onerror = () => reject(new Error('Could not load the sign-in client.'))
      document.head.append(script)
    })
  }
  if (!browser.oidc) throw new Error('The sign-in client is unavailable.')
  return browser.oidc
}

export class Api {
  private config: AuthConfig | undefined
  private token: string | undefined
  private manager: OidcManager | undefined
  private cognito: CognitoConfig | undefined

  actor = 'counselor'

  constructor(private readonly onSessionExpired: () => void) {}

  async connect(): Promise<{ config: AuthConfig; settings: Settings | null }> {
    const config = this.config ??= await this.connectIdentity()
    if (config.auth_mode === 'cognito_jwt' && !this.token) return { config, settings: null }
    return { config, settings: await this.get<Settings>('/settings') }
  }

  private async connectIdentity(): Promise<AuthConfig> {
    const response = await checked(await fetch('/auth/config', { mode: 'same-origin' }))
    const config: AuthConfig = await response.json()
    if (config.auth_mode === 'cognito_jwt') {
      if (!config.cognito) throw new Error('Sign-in is not configured.')
      this.cognito = config.cognito
      const oidc = await loadOidc()
      this.manager = new oidc.UserManager({
        authority: this.cognito.authority,
        client_id: this.cognito.client_id,
        redirect_uri: this.redirectUri,
        post_logout_redirect_uri: this.redirectUri,
        response_type: 'code',
        scope: this.cognito.scope || 'openid email profile',
        userStore: new oidc.WebStorageStateStore({ store: new oidc.InMemoryWebStorage() }),
      })
      const params = new URLSearchParams(location.search)
      const callback = params.has('state') && (params.has('code') || params.has('error'))
      let user: OidcUser | null = null
      if (callback) {
        let returnState: unknown
        try {
          user = await this.manager.signinRedirectCallback()
          returnState = user.state
        } catch (failure) {
          if (failure instanceof Error && 'state' in failure) returnState = failure.state
          throw new SignInCallbackError()
        } finally {
          finishCallback(returnState)
        }
      } else {
        user = await this.manager.getUser()
      }
      if (user && !user.expired) this.token = user.id_token
    }
    return config
  }

  private get redirectUri() {
    return this.cognito?.redirect_uri || new URL('/', location.origin).href
  }

  async signIn() {
    if (!this.manager) throw new Error('Sign-in is unavailable.')
    if (new URL(this.redirectUri).pathname !== location.pathname) {
      throw new Error('Sign in from the main app while this workspace is in local preview.')
    }
    return this.manager.signinRedirect({
      state: { cohort: new URLSearchParams(location.search).get('cohort'), hash: location.hash },
    })
  }

  async signOut() {
    if (!this.cognito || !this.manager) throw new Error('Sign-out is unavailable.')
    await this.clearIdentity()
    const url = new URL('logout', this.cognito.domain)
    url.searchParams.set('client_id', this.cognito.client_id)
    url.searchParams.set('logout_uri', this.redirectUri)
    location.assign(url)
  }

  private clearIdentity() {
    this.token = undefined
    return this.manager?.removeUser()
  }

  async response(path: string, init: RequestInit = {}) {
    const headers = new Headers(init.headers)
    const token = this.token
    if (token) headers.set('Authorization', `Bearer ${token}`)
    else if (!this.cognito) headers.set('X-Actor', this.actor.trim() || 'counselor')
    const response = await fetch(path, { ...init, headers, mode: 'same-origin' })
    if (response.status === 401 && token && token === this.token && !init.signal?.aborted) {
      void this.clearIdentity()?.catch(() => {})
      this.onSessionExpired()
    }
    return checked(response)
  }

  async get<T>(path: string, signal?: AbortSignal): Promise<T> {
    return (await this.response(path, { signal })).json()
  }

  async post<T>(path: string, data?: FormData | object): Promise<T> {
    const payload = data instanceof FormData || data === undefined
      ? { body: data }
      : { body: JSON.stringify(data), headers: { 'Content-Type': 'application/json' } }
    return (await this.response(path, { method: 'POST', ...payload })).json()
  }

  async blob(path: string, signal?: AbortSignal) {
    return (await this.response(path, { signal })).blob()
  }

  async studentPages<T>(path: string, signal?: AbortSignal): Promise<T[]> {
    const url = new URL(path, location.origin)
    url.searchParams.set('limit', '200')
    const students: T[] = []
    const cursors = new Set<string>()
    while (true) {
      const response = await this.response(url.pathname + url.search, { signal })
      students.push(...await response.json() as T[])
      const cursor = response.headers.get('X-Next-Cursor')
      if (!cursor) return students
      if (cursors.has(cursor)) throw new Error('The student list returned a repeated page.')
      cursors.add(cursor)
      url.searchParams.set('cursor', cursor)
    }
  }
}

export const cohortPath = (id: string) => `/cohorts/${encodeURIComponent(id)}`
export const casePath = (id: string) => `/cases/${encodeURIComponent(id)}`
