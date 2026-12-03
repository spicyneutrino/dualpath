import { useEffect, useRef, useState } from 'react'
import { ArrowRight, GitFork } from 'lucide-react'
import { Button } from './ui/button'
import './sign-in.css'

export type SignInState =
  | { kind: 'checking' }
  | { kind: 'signing-out' }
  | { kind: 'signed-out'; message?: string }
  | { kind: 'denied' }
  | { kind: 'unavailable' }

export function SignInPage({ state, onSignIn, onRetry, onSwitchAccount }: {
  state: SignInState
  onSignIn: () => Promise<void>
  onRetry: () => void
  onSwitchAccount: () => void
}) {
  const heading = useRef<HTMLHeadingElement>(null)
  const [redirecting, setRedirecting] = useState(false)
  const [redirectFailed, setRedirectFailed] = useState(false)

  useEffect(() => {
    if (state.kind !== 'checking' && state.kind !== 'signing-out') heading.current?.focus({ preventScroll: true })
  }, [state.kind])

  async function beginSignIn() {
    if (redirecting) return
    setRedirecting(true)
    setRedirectFailed(false)
    try {
      await onSignIn()
    } catch {
      setRedirectFailed(true)
    } finally {
      setRedirecting(false)
    }
  }

  const title = state.kind === 'denied' ? 'School access required'
    : state.kind === 'unavailable' ? 'DualPath is unavailable' : 'Sign in'
  const signInError = redirectFailed ? 'Could not open sign-in. Try again.'
    : state.kind === 'signed-out' ? state.message : undefined

  return <main className="sign-in-page">
    <header className="sign-in-brand">
      <div className="sign-in-wordmark"><GitFork aria-hidden="true" />DualPath</div>
      <div className="sign-in-story">
        <h1>A clearer path<br className="sign-in-brand-break" /> to dual credit</h1>
        <p>Review applications, check eligibility, and follow up with students in one place.</p>
      </div>
      <div className="sign-in-paths" aria-hidden="true"><span /><span /></div>
    </header>
    <div className="sign-in-entry">
      <div className="sign-in-form">
        <h2 ref={heading} tabIndex={-1}>{title}</h2>
        {state.kind === 'checking' ? <p role="status">Checking your access…</p>
          : state.kind === 'signing-out' ? <p role="status">Signing out…</p>
          : state.kind === 'denied' ? <>
            <p>Ask your DualPath administrator to assign your account to a school.</p>
            <Button type="button" onClick={onSwitchAccount}>Use a different account</Button>
          </> : state.kind === 'unavailable' ? <>
            <p>We couldn’t open your workspace. Try again in a moment.</p>
            <Button type="button" onClick={onRetry}>Try again</Button>
          </> : <>
            <p>Continue to the hosted sign-in page to open your school’s workspace.</p>
            {signInError && <p className="sign-in-error" role="alert">{signInError}</p>}
            <Button type="button" aria-disabled={redirecting} onClick={() => void beginSignIn()}>
              {redirecting ? 'Opening sign-in…' : 'Sign in to DualPath'}
              <ArrowRight aria-hidden="true" />
            </Button>
            <p className="sign-in-help">Need access? Contact your DualPath administrator.</p>
          </>}
      </div>
    </div>
  </main>
}
