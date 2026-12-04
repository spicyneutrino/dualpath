import { useCallback, useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { Search } from 'lucide-react'
import { classify, LANES, laneCounts, lanesFor, workLanes, type LaneId } from './queue'
import { Api, cohortPath, RequestError, SignInCallbackError, type Settings } from './api'
import { caseName, gradeKey, gradeLabel, searchCases, type CaseListEntry, type CaseRow, type Cohort, type FollowUp } from './model'
import { PageNotices, WorkspaceShell, type WorkspaceRoute, type WorkspaceTheme } from './components/WorkspaceShell'
import { QueueLedger } from './components/QueueLedger'
import { SignInPage, type SignInState } from './components/SignInPage'
import { Button } from './components/ui/button'
import { Input } from './components/ui/input'
import { Imports } from './features/imports/Imports'
import { Groups } from './features/planning/Groups'
import { FollowUps } from './features/planning/FollowUps'
import { CaseWorkspace } from './features/case/CaseWorkspace'
import { BulkFollowUpPolicy } from './features/planning/BulkFollowUpPolicy'
import { scheduleSelected } from './features/planning/followUp'

type Route = { name: WorkspaceRoute; value?: string; reviewBlockers?: boolean }
type ListState = { cohortId: string; rows: CaseRow[]; error?: string; revision: number }
type Session = SignInState | { kind: 'ready'; settings: Settings }

function currentRoute(): Route {
  const [name, value, section] = location.hash.slice(2).split('/')
  if (name === 'queue' || name === 'groups' || name === 'follow-ups' || name === 'imports' || name === 'case') {
    try {
      return { name, value: value ? decodeURIComponent(value) : undefined,
        reviewBlockers: name === 'case' && section === 'blockers' }
    } catch {
      return { name }
    }
  }
  return { name: 'queue' }
}

function rememberCohort(id: string) {
  const url = new URL(location.href)
  url.searchParams.set('cohort', id)
  history.replaceState({}, '', url)
}

type View = 'all' | LaneId

function Queue({ rows, standalone, api, onRefresh }: {
  rows: CaseRow[]; standalone: boolean; api: Api; onRefresh: () => void
}) {
  const [query, setQuery] = useState('')
  const [view, setView] = useState<View>('all')
  const [grade, setGrade] = useState('')
  const [institution, setInstitution] = useState('')
  const [coverage, setCoverage] = useState('all')
  const [selection, setSelection] = useState<ReadonlySet<string>>(() => new Set())
  const [busy, setBusy] = useState(false)
  const [schedulerOpen, setSchedulerOpen] = useState(false)
  const [result, setResult] = useState<{ message: string; failed: boolean }>()
  const search = useRef<HTMLInputElement>(null)
  const fieldsId = useId()
  const cases = standalone ? 'cases' : 'students'
  // Counts and the lane filter share classify(), so a pill always matches the lane of the same name.
  const scoped = searchCases(rows, query).filter(row => (!grade || gradeKey(row.grade_level) === grade) &&
    (!institution || row.institution_id === institution) &&
    (coverage === 'all' || (coverage === 'participating' && row.dual_credit_participating) ||
      (coverage === 'packet' && (row.has_packet ?? row.status !== 'roster_only'))))
  const counts = laneCounts(scoped)
  const visible = view === 'all' ? scoped : scoped.filter(row => classify(row).lane === view)
  const toReview = [...workLanes].reduce((sum, id) => sum + counts[id], 0)
  const grades = [...new Map(rows.filter(row => gradeKey(row.grade_level))
    .map(row => [gradeKey(row.grade_level), gradeLabel(row.grade_level)])).entries()]
    .sort(([a], [b]) => a.localeCompare(b, undefined, { numeric: true }))
  const institutions = [...new Set(rows.flatMap(row => row.institution_id ? [row.institution_id] : []))].sort()
  const selected = rows.filter(row => selection.has(row.case_id))
  const hidden = selected.length - visible.filter(row => selection.has(row.case_id)).length
  const filtered = view !== 'all' || !!grade || !!institution || coverage !== 'all' || !!query.trim()

  function toggle(ids: string[], selected: boolean) {
    if (busy) return
    setSelection(previous => {
      const next = new Set(previous)
      for (const id of ids) {
        if (selected) next.add(id)
        else next.delete(id)
      }
      return next
    })
  }

  async function schedule(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy || !selected.length) return
    const data = new FormData(event.currentTarget)
    const kind = data.get('kind') as FollowUp['kind']
    const date = new Date(String(data.get('due')))
    if (!Number.isFinite(date.getTime()) || date.getTime() <= Date.now()) {
      setResult({ message: 'Choose a date and time in the future.', failed: true })
      return
    }
    setBusy(true)
    setResult(undefined)
    const { succeeded, skipped, failed } = await scheduleSelected(api, selected, {
      kind, due_at: date.toISOString(), note: null,
    }, data.get('existing') === 'replace')
    const total = succeeded.length
    setSelection(new Set(failed.map(({ row }) => row.case_id)))
    const messages = [`Scheduled ${total} of ${selected.length}.`]
    if (skipped.length) messages.push(`Kept ${skipped.length} existing follow-up${skipped.length === 1 ? '' : 's'}.`)
    if (failed.length) messages.push(`Failed: ${failed.map(({ row, reason }) => `${caseName(row)} (${reason})`).join('; ')}.`)
    setResult({ failed: !!failed.length, message: messages.join(' ') })
    if (total || failed.length) onRefresh()
    setBusy(false)
    if (!failed.length) {
      setSchedulerOpen(false)
      search.current?.focus()
    }
  }

  const views: { id: View; label: string; count: number }[] = [
    { id: 'all', label: `All ${cases}`, count: scoped.length },
    ...LANES.filter(lane => counts[lane.id] || view === lane.id).map(lane => ({ id: lane.id, label: lane.label, count: counts[lane.id] })),
  ]

  return <>
    <header className="page-heading">
      <h1 className="page-title" tabIndex={-1}>Review queue</h1>
    </header>
    <PageNotices />
    <div className="progress-items" role="group" aria-label="Review counts">
      <span><strong>{scoped.length.toLocaleString()}</strong> {cases}</span>
      <span><strong>{toReview.toLocaleString()}</strong> to review</span>
    </div>
    <div className="queue-tools queue-toolbar">
      <div className="search-control"><Search aria-hidden="true" />
        <Input ref={search} type="search" value={query} onChange={event => setQuery(event.target.value)}
          aria-label={`Search ${cases}`} placeholder={`Search ${cases}`} />
      </div>
      {!standalone && <div className="queue-scope">
        {grades.length > 1 && <label>Grade<select value={grade} onChange={event => setGrade(event.target.value)}>
          <option value="">All grades</option>
          {grades.map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select></label>}
        {institutions.length > 1 && <label>Institution<select value={institution} onChange={event => setInstitution(event.target.value)}>
          <option value="">All institutions</option>
          {institutions.map(id => <option key={id} value={id}>{id}</option>)}
        </select></label>}
        <label>Records<select value={coverage} onChange={event => setCoverage(event.target.value)}>
          <option value="all">All records</option>
          <option value="participating">Dual credit participants</option>
          <option value="packet">Has packet</option>
        </select></label>
      </div>}
      {!standalone && <div className="workspace-filters" role="group" aria-label="Queue filters">
        {views.map(({ id, label, count }) => (
          <button type="button" key={id} aria-pressed={view === id} onClick={() => setView(id)}>
            {label}{' '}<span className="filter-count numeric">{count.toLocaleString()}</span>
          </button>
        ))}
      </div>}
    </div>
    <QueueLedger lanes={lanesFor(visible)} selection={{ ids: selection, onToggle: toggle }}
      defaultCollapsed={['missing']} revealed={query.trim() || view === 'missing' ? ['missing'] : undefined}
      empty={rows.length
        ? <><p>{filtered ? `No ${cases} match these filters.` : 'No cases in this view.'}</p>
          {filtered && <Button type="button" variant="outline" onClick={() => {
            setQuery(''); setView('all'); setGrade(''); setInstitution(''); setCoverage('all')
          }}>Clear filters</Button>}</>
        : <><p>No {cases} here yet.</p><p><a href="#/imports">Import a roster or packets</a> to start the queue.</p></>} />
    {result && <p className="workspace-notice" role={result.failed ? 'alert' : 'status'}>{result.message}</p>}
    {selected.length > 0 && <form className="queue-batch" aria-label="Selected cases" data-open={schedulerOpen || undefined}
      onSubmit={event => void schedule(event)}>
      <div className="queue-batch-bar">
        <p aria-live="polite">{selected.length} selected{hidden > 0 && `, ${hidden} hidden by filters`}</p>
        <Button type="button" className="queue-batch-toggle" variant="outline" aria-expanded={schedulerOpen}
          aria-controls={fieldsId} onClick={() => setSchedulerOpen(open => !open)}>Follow-up</Button>
        <Button type="button" className="queue-batch-clear" disabled={busy} variant="outline" onClick={() => {
          setSelection(new Set())
          setSchedulerOpen(false)
          search.current?.focus()
        }}>Clear</Button>
      </div>
      <div className="queue-batch-fields" id={fieldsId}>
        <label className="planning-field">Follow-up type<select name="kind" disabled={busy}>
          <option value="reminder">Reminder</option><option value="snooze">Snooze</option>
        </select></label>
        <label className="planning-field">Due date and time<input name="due" type="datetime-local" required disabled={busy} /></label>
        <BulkFollowUpPolicy rows={selected} busy={busy} />
        <Button type="submit" disabled={busy}>{busy ? 'Scheduling…' : 'Schedule'}</Button>
      </div>
    </form>}
  </>
}

function Page({ title, children }: { title: string; children: ReactNode }) {
  return <><header className="page-heading"><h1 className="page-title" tabIndex={-1}>{title}</h1></header><PageNotices />{children}</>
}

const routeTitles: Record<WorkspaceRoute, string> = {
  queue: 'Review queue', case: 'Student case', groups: 'Groups', imports: 'Imports', 'follow-ups': 'Follow-ups',
}

export function App({ initialTheme }: { initialTheme: WorkspaceTheme }) {
  const [session, setSession] = useState<Session>({ kind: 'checking' })
  const [error, setError] = useState('')
  const [cohortRefreshError, setCohortRefreshError] = useState('')
  const [cohortRefreshRevision, setCohortRefreshRevision] = useState(0)
  const [theme, setTheme] = useState(initialTheme)
  const [route, setRoute] = useState(currentRoute)
  const [cohorts, setCohorts] = useState<Cohort[]>([])
  const [cohortId, setCohortId] = useState<string | null>(null)
  const [list, setList] = useState<ListState | null>(null)
  const [revision, setRevision] = useState(0)

  const clearWorkspace = useCallback(() => {
    setCohorts([])
    setCohortId(null)
    setList(null)
    setRevision(0)
    setError('')
    setCohortRefreshError('')
    setCohortRefreshRevision(0)
  }, [])

  const expireSession = useCallback(() => {
    clearWorkspace()
    setSession({ kind: 'signed-out', message: 'Your session has ended. Sign in again to continue.' })
  }, [clearWorkspace])
  const [api] = useState(() => new Api(expireSession))

  const refresh = () => {
    setCohortRefreshError('')
    setRevision(previous => previous + 1)
  }

  useEffect(() => {
    if (session.kind !== 'ready' || route.name !== 'imports') return
    setCohortRefreshError('')
    setRevision(previous => previous + 1)
  }, [route.name, session.kind])

  useEffect(() => {
    const onHash = () => setRoute(currentRoute())
    const onPageShow = (event: PageTransitionEvent) => {
      if (event.persisted) {
        setSession(current => current.kind === 'signing-out' ? { kind: 'signed-out' } : current)
      }
    }
    window.addEventListener('hashchange', onHash)
    window.addEventListener('pageshow', onPageShow)
    return () => {
      window.removeEventListener('hashchange', onHash)
      window.removeEventListener('pageshow', onPageShow)
    }
  }, [])

  const connect = useCallback(async () => {
    setSession({ kind: 'checking' })
    try {
      const { settings } = await api.connect()
      if (!settings) {
        setSession({ kind: 'signed-out' })
        return
      }
      const available = await api.get<Cohort[]>('/cohorts')
      setCohorts(available)
      setCohortRefreshError('')
      setCohortRefreshRevision(0)
      const requested = new URLSearchParams(location.search).get('cohort')
      const selected = requested === null ? available[0]?.id ?? ''
        : available.some(cohort => cohort.id === requested) ? requested : ''
      setCohortId(selected)
      if (requested === null && selected) rememberCohort(selected)
      if (requested && selected !== requested) {
        setError('This cohort is unavailable. Choose a cohort before working on its records.')
        history.replaceState({}, '', location.pathname + '#/queue')
      }
      setRoute(currentRoute())
      setSession({ kind: 'ready', settings })
    } catch (failure) {
      if (failure instanceof SignInCallbackError) {
        setSession({ kind: 'signed-out', message: 'Sign-in could not be completed. Try signing in again.' })
      } else if (failure instanceof RequestError && failure.status === 401) {
        expireSession()
      } else if (failure instanceof RequestError && failure.status === 403) {
        setSession({ kind: 'denied' })
      } else {
        setSession({ kind: 'unavailable' })
      }
    }
  }, [api, expireSession])

  useEffect(() => { void connect() }, [connect])

  useEffect(() => {
    if (session.kind !== 'ready' || cohortId === null) return
    const controller = new AbortController()
    const { signal } = controller
    const load = async () => {
      try {
        const rows = cohortId
          ? await api.studentPages<CaseRow>(`${cohortPath(cohortId)}/students`, signal)
          : (await api.get<CaseListEntry[]>('/cases', signal))
            .filter(item => !item.cohort_id)
            .map(item => ({ ...item, case_id: item.id }))
        if (!signal.aborted) setList({ cohortId, rows, revision })
      } catch (failure) {
        if (!signal.aborted) setList({ cohortId, rows: [], error: (failure as Error).message, revision })
      }
    }
    void load()
    return () => controller.abort()
  }, [api, cohortId, revision, session.kind])

  useEffect(() => {
    if (session.kind !== 'ready' || !revision) return
    const controller = new AbortController()
    api.get<Cohort[]>('/cohorts', controller.signal).then(available => {
      if (!controller.signal.aborted) {
        setCohorts(available)
        setCohortRefreshRevision(revision)
        setCohortRefreshError(cohortId && !available.some(cohort => cohort.id === cohortId)
          ? 'The selected cohort is not available yet.'
          : '')
      }
    }, failure => {
      if (!controller.signal.aborted) {
        setCohortRefreshError((failure as Error).message)
        setCohortRefreshRevision(revision)
      }
    })
    return () => controller.abort()
  }, [api, cohortId, revision, session.kind])

  useEffect(() => {
    if (session.kind !== 'ready') {
      document.title = 'Sign in | DualPath'
      return
    }
    window.scrollTo(0, 0)
    document.querySelector('main.work-pane')?.scrollTo(0, 0)
    const heading = document.querySelector<HTMLElement>('main h1')
    document.title = `${heading?.textContent || routeTitles[route.name]} | DualPath`
    heading?.focus({ preventScroll: true })
  }, [route, session.kind])

  const changeTheme = (mode: WorkspaceTheme) => {
    document.documentElement.classList.toggle('dark', mode === 'dark')
    document.documentElement.dataset.theme = mode
    localStorage.setItem('dualpath-theme', mode)
    setTheme(mode)
  }

  const changeActor = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    const name = new FormData(event.currentTarget).get('actor')
    if (typeof name === 'string' && name.trim()) {
      api.actor = name.trim()
      setSession(current => current.kind === 'ready'
        ? { ...current, settings: { ...current.settings, actor: api.actor } } : current)
    }
  }

  async function signOut() {
    clearWorkspace()
    setSession({ kind: 'signing-out' })
    try {
      await api.signOut()
    } catch {
      setSession({ kind: 'unavailable' })
    }
  }

  if (session.kind !== 'ready') return <SignInPage state={session}
    onSignIn={() => api.signIn()} onRetry={() => void connect()} onSwitchAccount={() => void signOut()} />

  const { settings } = session
  const email = settings.email?.trim()
  const display = settings.display_name?.trim()
  const accountName = display && display !== email
    ? display
    : email
      ? email.split('@')[0].split(/[._-]+/).filter(Boolean)
        .map(word => word[0].toLocaleUpperCase() + word.slice(1)).join(' ')
      : display || settings.actor
  const notices = [
    ...(settings.extraction_mode === 'fixture' ? ['Fixture extraction · Ground-truth replays'] : []),
    ...(settings.auth_mode === 'local_dev' ? ['Insecure local dev auth · Reviewer names are self-reported'] : []),
  ]
  const active = cohorts.find(cohort => cohort.id === cohortId)
  const current = list?.cohortId === cohortId ? list : null
  const rowsRefreshing = Boolean(current && current.revision !== revision)
  const cohortRefreshing = revision > 0 && cohortRefreshRevision !== revision
  const rows = current?.rows ?? []
  const menu = settings.auth_mode === 'local_dev'
    ? <form onSubmit={changeActor}><p className="workspace-notice">Insecure local dev auth</p>
      <label>Reviewer name <Input name="actor" defaultValue={settings.actor} required /></label>
      <Button type="submit">Save</Button></form>
    : <Button type="button" onClick={() => void signOut()}>Sign out</Button>

  let screen
  const casePane = route.name === 'case' && route.value
    ? <CaseWorkspace api={api} caseId={route.value} rows={rows} onChange={refresh} reviewBlockers={route.reviewBlockers}
      cohort={active && { id: active.id, label: `${active.school_name} / ${active.academic_year}` }}
      onCohortLoaded={id => {
        if (id !== cohortId && (!id || cohorts.some(cohort => cohort.id === id))) {
          setCohortId(id)
          rememberCohort(id)
        }
      }}
      presignedUploads={settings.presigned_uploads} /> : undefined
  if (route.name === 'queue') {
    screen = current && !current.error ? <Queue key={cohortId} rows={rows} standalone={!cohortId} api={api} onRefresh={refresh} />
      : <Page title="Review queue">
        <p role={current?.error ? 'alert' : 'status'}>{current?.error ? `Cases could not be loaded. ${current.error}` : 'Loading cases…'}</p>
        {current?.error && <Button onClick={refresh}>Retry</Button>}
      </Page>
  } else if (route.name === 'case') {
    if (!casePane) screen = <Page title="Student case"><a href="#/queue">Back to queue</a></Page>
  } else if (route.name === 'imports') {
    screen = <Imports api={api} cohort={active} cohortPending={Boolean(cohortId && !active)} cohortError={Boolean(cohortRefreshError)}
      cohortRefreshing={cohortRefreshing} rows={rows} rowsStatus={!current || rowsRefreshing ? 'loading' : current.error ? 'error' : 'ready'}
      settings={settings} refreshRevision={revision} onRefresh={refresh}
      onCohortCreated={id => { setCohortId(id); rememberCohort(id); refresh() }} />
  } else if (!current || current.error) {
    screen = <Page title={routeTitles[route.name]}>
      <p role={current?.error ? 'alert' : 'status'}>{current?.error || 'Loading cases…'}</p>
      {current?.error && <Button onClick={refresh}>Retry</Button>}
    </Page>
  } else if (route.name === 'groups') {
    screen = <Groups key={cohortId} api={api} rows={rows} selectedId={route.value} onRefresh={refresh} />
  } else if (route.name === 'follow-ups') {
    screen = <FollowUps key={cohortId} api={api} rows={rows} selectedId={route.value} onRefresh={refresh} />
  }

  return <WorkspaceShell activeRoute={route.name} activeCaseId={route.name === 'case' ? route.value : undefined}
    cohorts={[{ id: '', label: 'Standalone cases' }, ...cohorts.map(cohort => ({
      id: cohort.id, label: `${cohort.school_name} / ${cohort.academic_year}`,
    }))]} cohortId={cohortId ?? ''} onCohortChange={id => {
      setCohortId(id)
      rememberCohort(id)
      setError('')
      location.hash = '#/queue'
    }}
    actor={accountName || undefined} accountEmail={email || undefined} sessionMenu={menu} theme={theme}
    onThemeChange={changeTheme}
    contextDetails={active?.partner_institution_id && <span title="Partner institution ID">Partner · {active.partner_institution_id}</span>} casePane={casePane}
    notices={notices}>
    {error && <p role="alert">{error}</p>}
    {cohortRefreshError && route.name !== 'imports' && <p role="alert">{cohortRefreshError}</p>}
    {screen}
  </WorkspaceShell>
}
