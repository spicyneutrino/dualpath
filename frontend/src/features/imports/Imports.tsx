import { useEffect, useRef, useState, type FormEvent, type ReactNode, type RefObject } from 'react'
import { FileSpreadsheet } from 'lucide-react'
import { casePath, cohortPath, type Api, type Settings } from '../../api'
import { StatStrip, type StatItem } from '../../components/StatStrip'
import { PageNotices } from '../../components/WorkspaceShell'
import { Button } from '../../components/ui/button'
import { Input } from '../../components/ui/input'
import { caseHref, caseName, statusLabel, type CaseRow, type CaseStatus, type Cohort, type ImportReceipt } from '../../model'
import { MatchReview, identifierText, type AmbiguousMatch, type Candidate } from './MatchReview'
import { uploadPacket } from './packets'
import './imports.css'

type RowsStatus = 'loading' | 'ready' | 'error'
const processingKey = (cohortId?: string) => `dualpath-processing-case:${cohortId ?? 'none'}`
const recentKey = (cohortId?: string) => `dualpath-recent-packet:${cohortId ?? 'none'}`
type RecentPacket = { id: string; status?: CaseStatus; filename?: string; assignedTo?: { id: string; name: string } }
function readRecent(cohortId?: string): RecentPacket | undefined {
  try {
    const saved = JSON.parse(sessionStorage.getItem(recentKey(cohortId)) ?? 'null') as RecentPacket | null
    if (saved?.id) return saved
  } catch { /* fall back to the processing marker */ }
  const id = sessionStorage.getItem(processingKey(cohortId))
  return id ? { id, status: 'processing' } : undefined
}
type Props = { api: Api; cohort?: Cohort; cohortPending?: boolean; cohortError?: boolean; cohortRefreshing?: boolean; rows: CaseRow[]; rowsStatus: RowsStatus; settings: Settings; refreshRevision: number; onRefresh: () => void; onCohortCreated: (id: string) => void }
type PacketCandidate = Candidate & { case_id: string; roster_id: string; has_packet: boolean; status: CaseStatus }
type PreviewStudent = { name?: string }
type UnmatchedState = { count: number | null; error: boolean }
type Preview = {
  preview_id: string
  cohort_id: string
  filename: string
  sha256: string
  source_sha256?: string
  expires_at?: number
  kind: string
  row_count: number
  student_count: number
  new_students: PreviewStudent[]
  updated_students: PreviewStudent[]
  duplicate_rows: unknown[]
  unmapped_headers: string[]
  warnings: string[]
  ambiguous_matches: AmbiguousMatch[]
}

const kinds: Record<string, string> = { gpa: 'SIS Grade Script', act: 'ACT Roster', accuplacer: 'ACCUPLACER', unknown: 'Roster' }
const kindLabel = (kind: string) => kinds[kind] || kind
const errorMessage = (error: unknown) => error instanceof Error ? error.message : String(error)

function receiptNotes(receipt: ImportReceipt) {
  const cases = (count: number) => `case${count === 1 ? '' : 's'}`
  return [
    receipt.students_with_conflicts ? `Review conflicts in ${receipt.students_with_conflicts} ${cases(receipt.students_with_conflicts)}.` : '',
    receipt.students_skipped_approved ? `${receipt.students_skipped_approved} approved ${cases(receipt.students_skipped_approved)} skipped. Reopen before re-importing.` : '',
    receipt.students_skipped_merged ? `${receipt.students_skipped_merged} merged ${cases(receipt.students_skipped_merged)} skipped. Preview again to match their current records.` : '',
  ].filter(Boolean).join(' ')
}

function sampleNames(preview: Preview) {
  const names = [...preview.updated_students, ...preview.new_students, ...preview.ambiguous_matches]
    .map(student => student.name).filter((name): name is string => Boolean(name))
  const shown = names.slice(0, 5)
  const more = Math.max(preview.student_count - shown.length, 0)
  return shown.length ? `${shown.join(', ')}${more ? ` and ${more} more` : ''}` : ''
}

function cohortStats(cohort: Cohort, rows: CaseRow[], rowsStatus: RowsStatus, unmatched: UnmatchedState, cohortError: boolean, cohortRefreshing: boolean): StatItem[] {
  const rosterStudents = rows.filter(row => row.roster_linked).length
  const participating = rows.filter(row => row.dual_credit_participating).length
  const rowValue = (value: number) => rowsStatus === 'loading' ? 'Loading…' : rowsStatus === 'error' ? '—' : value
  const blockerValue = cohortRefreshing ? 'Loading…' : cohortError ? '—' : cohort.open_blocking_count
  const blockerDetail = cohortRefreshing ? 'Refreshing…' : cohortError ? 'Refresh to update' : undefined
  return [
    { label: 'Roster students', value: rowValue(rosterStudents), detail: 'Linked to a roster' },
    { label: 'Dual credit', value: rowValue(participating), detail: 'Participating' },
    { label: 'Unmatched', value: unmatched.error ? '—' : unmatched.count ?? 'Loading…', detail: 'Needs assignment' },
    { label: 'Cases with blockers', value: blockerValue, detail: blockerDetail },
  ]
}

function Panel({ id, title, aside, busy, headingRef, children }: {
  id: string; title: string; aside?: ReactNode; busy?: boolean; headingRef?: RefObject<HTMLHeadingElement | null>; children: ReactNode
}) {
  return <section className="panel imports-panel" aria-labelledby={id} aria-busy={busy || undefined}>
    <div className="section-heading">
      <h2 id={id} ref={headingRef} tabIndex={headingRef ? -1 : undefined}>{title}</h2>
      {aside}
    </div>
    <div className="imports-panel-body">{children}</div>
  </section>
}

function useAction() {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const pending = useRef(false)
  async function run(action: () => Promise<void>) {
    if (pending.current) return
    pending.current = true
    setBusy(true)
    setError('')
    try {
      await action()
    } catch (failure) {
      setError(errorMessage(failure))
    } finally {
      pending.current = false
      setBusy(false)
    }
  }
  return { busy, error, run }
}

function CreateCohort({ api, settings, onCohortCreated, focusRequest }: Pick<Props, 'api' | 'settings' | 'onCohortCreated'> & { focusRequest: number }) {
  const { busy, error, run } = useAction()
  const details = useRef<HTMLDetailsElement>(null)
  const summary = useRef<HTMLElement>(null)
  const [notice, setNotice] = useState('')
  useEffect(() => {
    if (!focusRequest || !details.current) return
    details.current.open = true
    details.current.querySelector<HTMLInputElement>('input:not([readonly])')?.focus()
  }, [focusRequest])
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    const fields = new FormData(form)
    const school_id = settings.school_id || String(fields.get('school_id')).trim()
    const school_name = String(fields.get('school_name')).trim()
    const academic_year = String(fields.get('academic_year')).trim()
    const partner_institution_id = String(fields.get('partner_institution_id')).trim() || null
    void run(async () => {
      setNotice('')
      if (!school_id || !school_name || !academic_year) throw new Error('Enter a school ID, school name and academic year.')
      const id = `${school_id.toLowerCase()}-${academic_year.toLowerCase().replaceAll(' ', '-')}`
      const cohorts = await api.get<Cohort[]>('/cohorts')
      if (cohorts.some(cohort => cohort.id === id)) throw new Error('A cohort already exists for that school and academic year.')
      const created = await api.post<{ id: string; school_name: string }>('/cohorts', {
        school_id, school_name, academic_year, partner_institution_id,
      })
      form.reset()
      if (details.current) details.current.open = false
      setNotice(`Cohort created for ${created.school_name}. Next: import a roster, then upload application packets.`)
      summary.current?.focus()
      onCohortCreated(created.id)
    })
  }
  return <Panel id="create-cohort-title" title="School cohort" busy={busy}>
    <details className="import-form" ref={details}>
      <summary ref={summary}>Create a cohort</summary>
      <form className="imports-fields" onSubmit={submit}>
        <label htmlFor="import-school-id">School ID (required)</label>
        <Input id="import-school-id" name="school_id" defaultValue={settings.school_id ?? ''} readOnly={!!settings.school_id} required />
        <label htmlFor="import-school-name">School name (required)</label>
        <Input id="import-school-name" name="school_name" required />
        <label htmlFor="import-year">Academic year (required)</label>
        <Input id="import-year" name="academic_year" required />
        <label htmlFor="import-partner">Partner institution ID</label>
        <Input id="import-partner" name="partner_institution_id" />
        <Button type="submit" disabled={busy}>{busy ? 'Creating cohort…' : 'Create cohort'}</Button>
        {error && <p className="imports-error" role="alert">{error}</p>}
      </form>
    </details>
    <p className="imports-notice" role="status">{notice}</p>
  </Panel>
}

function RosterImport({ api, cohort, onRefresh, review, onCancelReview, onCompleteReview, completedReviewNotice }: Pick<Props, 'api' | 'cohort' | 'onRefresh'> & {
  review?: ImportReceipt; onCancelReview: () => void
  onCompleteReview: (notice: string) => void
  completedReviewNotice?: string
}) {
  const [preview, setPreview] = useState<Preview>()
  const [choices, setChoices] = useState<Record<string, string>>({})
  const [notice, setNotice] = useState(completedReviewNotice ?? '')
  const confirmation = useRef<HTMLHeadingElement>(null)
  const confirmBar = useRef<HTMLDivElement>(null)
  const rosterFile = useRef<HTMLInputElement>(null)
  const returnFocus = useRef(false)
  const { busy, error, run } = useAction()
  useEffect(() => {
    if (review || completedReviewNotice) rosterFile.current?.focus()
  }, [review, completedReviewNotice])
  useEffect(() => {
    if (busy) return
    if (preview) confirmation.current?.focus()
    else if (returnFocus.current) {
      rosterFile.current?.focus()
      returnFocus.current = false
    }
  }, [busy, preview])
  function stage(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!cohort) return
    const form = event.currentTarget
    const body = new FormData(form)
    void run(async () => {
      setNotice('')
      setChoices({})
      const staged = await api.post<Preview>(`${cohortPath(cohort.id)}/imports/preview`, body)
      if (review?.sha256 && (staged.source_sha256 || staged.sha256) !== review.sha256) {
        throw new Error(`Choose the original file for this review (${review.filename}).`)
      }
      setPreview(staged)
      form.reset()
    })
  }
  // Rows that did not match a student already in a cohort need an explicit create-or-skip choice.
  // A first import into an empty cohort has nothing to skip, so the confirm button is the decision.
  const needsDecision = !review && !!preview && (preview.ambiguous_matches.length > 0 ||
    (preview.new_students.length > 0 && (cohort?.student_count ?? 0) > 0))
  function confirm(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!preview) return
    const form = new FormData(event.currentTarget)
    const link_decisions = preview.ambiguous_matches.flatMap(item => choices[item.secondary_key]
      ? [{ secondary_key: item.secondary_key, case_id: choices[item.secondary_key], reason: 'Counselor confirmed during roster import preview' }]
      : [])
    if (review && !link_decisions.length) return
    const create_unmatched = !review && (needsDecision ? form.get('unmatched') === 'create' : preview.new_students.length > 0)
    void run(async () => {
      const receipt = await api.post<ImportReceipt>(
        `${cohortPath(preview.cohort_id)}/imports/${encodeURIComponent(preview.preview_id)}/confirm`,
        { link_decisions, create_unmatched, expected_sha256: preview.source_sha256 || preview.sha256,
          review_import_id: review?.import_id },
      )
      returnFocus.current = true
      setPreview(undefined)
      setChoices({})
      const message = `Import confirmed. ${receipt.students_created} created, ${receipt.students_updated} updated. ${receiptNotes(receipt)}`.trim()
      if (review && (receipt.pending_match_count ?? receipt.ambiguous_count) === 0) onCompleteReview(message)
      else setNotice(message)
      onRefresh()
    })
  }
  const pending = preview ? preview.ambiguous_matches.length - Object.values(choices).filter(Boolean).length : 0
  const names = preview ? sampleNames(preview) : ''
  return <Panel id="import-title" title={preview ? preview.ambiguous_matches.length ? 'Review roster matches' : 'Review roster import' : 'Roster import'}
    headingRef={preview ? confirmation : undefined}
    aside={preview && <span className="meta imports-preview-file"><strong>{preview.filename}</strong> · {kindLabel(preview.kind)}</span>}
    busy={busy}>
    {review && !preview && <div className="imports-actions imports-review-entry">
      <p className="meta">Choose {review.filename} again to check its unresolved matches.</p>
      <Button type="button" variant="ghost" disabled={busy} onClick={onCancelReview}>Exit match review</Button>
    </div>}
    {!cohort ? <p className="meta">Select or create a cohort to import a roster.</p> : !preview &&
      <form className="import-form imports-fields" onSubmit={stage} aria-busy={busy && !preview}>
        <label htmlFor="roster-file">SIS Grade Script or ACT Roster (required)</label>
        <Input id="roster-file" ref={rosterFile} name="file" type="file" accept=".numbers,.xlsx,.csv" required
          aria-describedby="roster-format" onChange={() => { setPreview(undefined); setChoices({}); setNotice('') }} disabled={busy} />
        <p id="roster-format" className="meta">Numbers, Excel or CSV.</p>
        <Button type="submit" disabled={busy || !!preview}>Preview roster import</Button>
      </form>}
    {preview && <form className="import-form imports-fields imports-preview" onSubmit={confirm} aria-busy={busy}
      onFocusCapture={event => {
        const control = event.target
        if (confirmBar.current?.contains(control)) return
        requestAnimationFrame(() => {
          const footer = confirmBar.current?.getBoundingClientRect()
          if (footer && document.activeElement === control && control.getBoundingClientRect().bottom > footer.top - 8) {
            control.scrollIntoView({ block: 'center' })
          }
        })
      }}>
      <div className="imports-preview-meta">
        {!review && <p className="imports-summary">{preview.new_students.length} new · {preview.updated_students.length} matched</p>}
        {review && preview.ambiguous_matches.length > 0 && <p className="meta">Rows you leave unlinked will stay pending.</p>}
        {preview.ambiguous_matches.length === 0 && !review && names && <p className="meta">Includes {names}.</p>}
        {preview.expires_at && <p className="meta imports-preview-expiry">Expires at {new Date(preview.expires_at * 1000).toLocaleTimeString(undefined, {
          hour: 'numeric', minute: '2-digit',
        })}</p>}
        {(preview.unmapped_headers.length > 0 || preview.duplicate_rows.length > 0 || preview.warnings.length > 0) &&
          <details className="imports-preview-details">
            <summary>Preview details{preview.warnings.length > 0 && ` · ${preview.warnings.length} ${preview.warnings.length === 1 ? 'warning' : 'warnings'}`}</summary>
            {preview.unmapped_headers.length > 0 && <p className="meta">Unmapped columns preserved: {preview.unmapped_headers.join(', ')}</p>}
            {preview.duplicate_rows.length > 0 && <p className="meta">Duplicate rows detected: {preview.duplicate_rows.length}</p>}
            {preview.warnings.length > 0 && <ul className="imports-warnings">
              {preview.warnings.map((warning, index) => <li key={index}>{warning}</li>)}
            </ul>}
          </details>}
      </div>
      {preview.ambiguous_matches.length > 0 && <MatchReview matches={preview.ambiguous_matches} choices={choices} disabled={busy}
        onChoose={(key, caseId) => setChoices(current => ({ ...current, [key]: caseId }))} onChooseMany={setChoices} />}
      {needsDecision ? <div className="imports-unmatched imports-fields">
        <label htmlFor="roster-unmatched">Rows without a match or confirmed link (required)</label>
        <select id="roster-unmatched" name="unmatched" required disabled={busy} defaultValue="">
          <option value="" disabled>Choose what to do</option>
          <option value="create">Create separate student records</option>
          <option value="skip">Skip these rows</option>
        </select>
      </div> : !review && preview.new_students.length > 0 && <p className="meta">
        {preview.new_students.length} new {preview.new_students.length === 1 ? 'student' : 'students'} will be created.
      </p>}
      {review && preview.ambiguous_matches.length === 0 && <p role="status">No rows currently need a match.</p>}
      <div className="imports-actions imports-confirm-bar" ref={confirmBar}>
        {error && <p className="imports-error imports-confirm-error" role="alert">{error}</p>}
        {preview.ambiguous_matches.length > 0 && <p className="imports-progress" role="status">
          {preview.ambiguous_matches.length - pending} linked · {pending} pending
        </p>}
        <Button type="submit" disabled={busy || (Boolean(review) && !Object.values(choices).some(Boolean))}>
          {busy ? 'Confirming…' : review ? 'Confirm selected links' : 'Confirm import'}
        </Button>
        <Button type="button" variant="outline" disabled={busy} onClick={() => {
          returnFocus.current = true
          setPreview(undefined)
          setChoices({})
        }}>Cancel preview</Button>
      </div>
    </form>}
    {!preview && error && <p className="imports-notice imports-error" role="alert">{error}</p>}
    <p className="imports-notice" role="status">{notice || (busy && !preview ? 'Preparing preview…' : '')}</p>
  </Panel>
}

function RecentImports({ cohort, unavailable, refreshing, pending, error, onReview, headingRef }: {
  cohort?: Cohort; unavailable?: boolean; refreshing?: boolean; pending?: boolean; error?: boolean
  onReview: (receipt: ImportReceipt, trigger: HTMLButtonElement) => void
  headingRef: RefObject<HTMLHeadingElement | null>
}) {
  const [showAll, setShowAll] = useState(false)
  const receipts = (cohort?.imports ?? []).slice().reverse()
  const latestByDigest = new Map((cohort?.imports ?? []).map(receipt => [receipt.sha256 ?? receipt.import_id, receipt.import_id]))
  const visible = showAll ? receipts : receipts.slice(0, 3)
  if (unavailable) return <Panel id="recent-imports" title="Recent imports">
    <p className="meta" role="status">Import history is unavailable until cohort data refreshes.</p>
  </Panel>
  if (refreshing) return <Panel id="recent-imports" title="Recent imports" busy>
    <p className="meta" role="status">Import history is refreshing.</p>
  </Panel>
  if (pending) return <Panel id="recent-imports" title="Recent imports" busy={!error}>
    <p className="meta" role="status">{error
      ? 'Import history is unavailable until the selected cohort loads.'
      : 'Import history is loading with the selected cohort.'}</p>
  </Panel>
  return <Panel id="recent-imports" title="Recent imports" headingRef={headingRef}
    aside={receipts.length > 0 ? <span className="imports-count">{receipts.length}</span> : undefined}>
    {visible.length > 0 ? <>
      <ul className="plain-list imports-list">{visible.map(receipt => {
        const pendingMatches = receipt.pending_match_count ?? receipt.ambiguous_count
        const canReview = Boolean(receipt.sha256) && pendingMatches > 0 &&
          latestByDigest.get(receipt.sha256 ?? receipt.import_id) === receipt.import_id
        const reviewLabel = `Review ${pendingMatches} unresolved ${pendingMatches === 1 ? 'match' : 'matches'}`
        return <li className="plain-row import-row" key={receipt.import_id}>
          <FileSpreadsheet className="plain-icon" aria-hidden="true" />
          <div>
            <strong>{receipt.filename}</strong>
            <p className="meta imports-receipt-meta">
              <span>{kindLabel(receipt.kind)}</span>
              <span>{receipt.row_count} {receipt.row_count === 1 ? 'row' : 'rows'}</span>
              <span>{receipt.students_created} created</span>
              <span>{receipt.students_updated} updated</span>
            </p>
            {receiptNotes(receipt) && <p className="meta imports-receipt-action">{receiptNotes(receipt)}</p>}
            {canReview ? <button type="button" className="student-link imports-receipt-action"
              aria-label={`${reviewLabel} from ${receipt.filename}`}
              onClick={event => onReview(receipt, event.currentTarget)}>{reviewLabel}</button>
              : receipt.ambiguous_count > 0 && <p className="meta">{receipt.ambiguous_count} unresolved at import</p>}
          </div>
          <time className="meta" dateTime={receipt.ts}>{new Date(receipt.ts).toLocaleDateString()}</time>
        </li>
      })}</ul>
      {receipts.length > 3 && <div className="imports-list-more">
        <Button type="button" variant="ghost" onClick={() => setShowAll(value => !value)}>
          {showAll ? 'Show fewer' : `Show all ${receipts.length}`}
        </Button>
      </div>}
    </> : <p className="meta">{cohort ? 'No confirmed imports for this cohort.' : 'Select a cohort to see its import history.'}</p>}
  </Panel>
}

function UnmatchedPacket({ api, packet, scope, onAssigned }: {
  api: Api; packet: CaseRow; scope: string; onAssigned: (target: PacketCandidate) => void
}) {
  const [candidates, setCandidates] = useState<PacketCandidate[]>()
  const [target, setTarget] = useState('')
  const [verified, setVerified] = useState(false)
  const { busy, error, run } = useAction()
  // Zero-score candidates carry no identity evidence, so they are offered separately and need an explicit check.
  const supported = candidates?.filter(candidate => candidate.score > 0) ?? []
  const unsupported = candidates?.filter(candidate => candidate.score <= 0) ?? []
  const chosen = candidates?.find(candidate => candidate.case_id === target)
  const needsVerification = !!chosen && chosen.score <= 0
  const locked = busy || packet.status === 'processing' || packet.status === 'approved'
  function assign(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const note = String(new FormData(event.currentTarget).get('note') ?? '').trim()
    void run(async () => {
      if (!chosen) throw new Error('Choose the student this packet belongs to.')
      if (needsVerification && !verified) throw new Error('Confirm that you checked this student against the packet.')
      const basis = chosen.reasons?.length ? `matched on ${chosen.reasons.map(reason => reason.replaceAll('_', ' ')).join(', ')}` : 'no identifier match, verified by counselor'
      const reason = note || `Counselor assigned unmatched packet from Imports (${basis})`
      await api.post(`${casePath(packet.case_id)}/assign`, { target_case_id: chosen.case_id, reason })
      onAssigned(chosen)
    })
  }
  const evidenceLine = (candidate: PacketCandidate) => [
    candidate.roster_id && `Roster ID ${candidate.roster_id}`,
    identifierText(Object.fromEntries(Object.entries(candidate.identifiers).filter(([, value]) => value !== candidate.roster_id))),
  ].filter(Boolean).join(' · ')
  return <li className="imports-packet">
    <a className="student-link" href={caseHref(packet.case_id)}>{packet.filename || 'Unmatched packet'}</a>
    <p className="meta">{packet.student_name && caseName(packet) === packet.student_name ? `${packet.student_name} · ` : ''}{statusLabel[packet.status]}</p>
    <Button variant="outline" type="button" disabled={locked} onClick={() => void run(async () => {
      const matches = await api.get<PacketCandidate[]>(`${casePath(packet.case_id)}/candidates${scope}`)
      setCandidates(matches.filter(candidate => !candidate.has_packet && candidate.status !== 'approved'))
      setTarget('')
      setVerified(false)
    })}>{busy ? 'Working…' : 'Find matching students'}</Button>
    {candidates?.length ? <form onSubmit={assign} className="imports-fields">
      {supported.length > 0 && <fieldset className="imports-choices" disabled={busy}>
        <legend>Matching student (required)</legend>
        {supported.map(candidate => <label key={candidate.case_id} className="imports-choice">
          <input type="radio" name={`target-${packet.case_id}`} checked={target === candidate.case_id}
            onChange={() => { setTarget(candidate.case_id); setVerified(false) }} />
          <span>
            <strong>{candidate.student_name}</strong>
            <span className="meta">{evidenceLine(candidate)}</span>
            {candidate.reasons?.length ? <span className="imports-evidence">{candidate.reasons.map(reason => reason.replaceAll('_', ' ')).join(' · ')}</span> : null}
          </span>
        </label>)}
      </fieldset>}
      {unsupported.length > 0 && <>
        <label htmlFor={`candidate-${packet.case_id}`}>{supported.length ? 'Or a student with no identifier match' : 'Matching student (required)'}</label>
        {!supported.length && <p className="meta">No identifiers in this packet matched a student. Check the packet before choosing.</p>}
        <select id={`candidate-${packet.case_id}`} disabled={busy} value={unsupported.some(candidate => candidate.case_id === target) ? target : ''}
          onChange={event => { setTarget(event.target.value); setVerified(false) }}>
          <option value="" disabled>Select a student</option>
          {unsupported.map(candidate => <option key={candidate.case_id} value={candidate.case_id}>
            {candidate.student_name} · Roster ID {candidate.roster_id}
          </option>)}
        </select>
      </>}
      {needsVerification && <label className="imports-verify">
        <input type="checkbox" checked={verified} disabled={busy} onChange={event => setVerified(event.target.checked)} />
        I checked {chosen.student_name} against this packet.
      </label>}
      <label htmlFor={`note-${packet.case_id}`}>Note (optional)</label>
      <Input id={`note-${packet.case_id}`} name="note" disabled={busy} />
      <Button type="submit" disabled={locked || !target}>Assign packet</Button>
    </form> : candidates && <p role="status" className="meta">No students without packets found.</p>}
    {error && <p className="imports-error" role="alert">{error}</p>}
  </li>
}

function Packets({ api, cohort, settings, refreshRevision, onRefresh, onUnmatchedCountChange }: Omit<Props, 'onCohortCreated' | 'rows'> & {
  onUnmatchedCountChange: (state: UnmatchedState) => void
}) {
  const [packets, setPackets] = useState<CaseRow[]>()
  const [listError, setListError] = useState('')
  const [revision, setRevision] = useState(0)
  const storedProcessingKey = processingKey(cohort?.id)
  const [recent, setRecentState] = useState<RecentPacket | undefined>(() => readRecent(cohort?.id))
  function setRecent(next: RecentPacket) {
    setRecentState(next)
    sessionStorage.setItem(recentKey(cohort?.id), JSON.stringify(next))
  }
  const unmatchedHeading = useRef<HTMLHeadingElement>(null)
  const [assigned, setAssigned] = useState<{ text: string; caseId: string }>()
  const [pollTimeout, setPollTimeout] = useState(false)
  const { busy, error, run } = useAction()
  const scope = cohort ? `?cohort_id=${encodeURIComponent(cohort.id)}` : ''

  useEffect(() => {
    const controller = new AbortController()
    setPackets(undefined)
    setListError('')
    api.get<CaseRow[]>(`/packets/unmatched${scope}`, controller.signal).then(rows => {
      if (controller.signal.aborted) return
      setPackets(rows)
      setListError('')
    }).catch(failure => {
      if (!controller.signal.aborted) setListError(errorMessage(failure))
    })
    return () => controller.abort()
  }, [api, revision, refreshRevision, scope])

  useEffect(() => {
    onUnmatchedCountChange({ count: packets?.length ?? null, error: Boolean(listError) })
  }, [listError, onUnmatchedCountChange, packets])

  const queuedId = !pollTimeout && recent?.status === 'processing' ? recent.id : undefined
  useEffect(() => {
    if (!queuedId) return
    const id = queuedId
    const controller = new AbortController()
    let timer: number
    let attempts = 0
    async function poll() {
      try {
        const result = await api.get<{ status: CaseStatus }>(casePath(id), controller.signal)
        if (controller.signal.aborted) return
        if (result.status !== 'processing') {
          sessionStorage.removeItem(storedProcessingKey)
          setRecent({ ...recent, id, status: result.status })
          setRevision(value => value + 1)
          onRefresh()
          return
        }
      } catch {
        // A subsequent read can recover from a temporary network failure.
      }
      if (controller.signal.aborted) return
      if (++attempts >= 200) setPollTimeout(true)
      else timer = window.setTimeout(poll, 3000)
    }
    timer = window.setTimeout(poll, 3000)
    return () => {
      controller.abort()
      window.clearTimeout(timer)
    }
  }, [api, queuedId])

  async function process(id: string, filename?: string) {
    setPollTimeout(false)
    try {
      const result = await api.post<{ status: CaseStatus }>(`${casePath(id)}/process`)
      setRecent({ id, status: result.status, filename: filename ?? recent?.filename })
      if (result.status === 'processing') sessionStorage.setItem(storedProcessingKey, id)
      else sessionStorage.removeItem(storedProcessingKey)
    } finally {
      setRevision(value => value + 1)
      onRefresh()
    }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    const fields = new FormData(form)
    const file = fields.get('packet')
    void run(async () => {
      if (!(file instanceof File) || !file.size) throw new Error('Select a nonempty application packet.')
      const institution_id = String(fields.get('institution')).trim()
      const context = {
        ...(cohort ? { cohort_id: cohort.id } : {}),
        ...(settings.school_id ? { school_id: settings.school_id } : {}),
        ...(institution_id ? { institution_id } : {}),
      }
      const uploaded = await uploadPacket(api, file, settings.presigned_uploads, context)
      setRecent({ id: uploaded.id, status: 'uploaded', filename: file.name })
      form.reset()
      onRefresh()
      await process(uploaded.id, file.name)
    })
  }

  const unmatchedCount = listError ? '—' : packets ? `${packets.length} unmatched` : 'Loading…'
  return <>
    <Panel id="packet-import" title="Application packet" busy={busy}>
      <div className="imports-packet-body">
        <form className="import-form imports-fields" onSubmit={submit} aria-busy={busy}>
          <label htmlFor="packet-file">Application packet (required)</label>
          <Input id="packet-file" name="packet" type="file" accept=".pdf,.png,.jpg,.jpeg" required aria-describedby="packet-format" disabled={busy || !!queuedId} />
          <p className="meta" id="packet-format">PDF, PNG or JPEG.</p>
          <label htmlFor="packet-institution">Institution ID</label>
          <Input id="packet-institution" name="institution" defaultValue={cohort?.partner_institution_id ?? ''}
            readOnly={!!cohort?.partner_institution_id} aria-describedby="packet-institution-help" disabled={busy || !!queuedId} />
          <p id="packet-institution-help" className="meta">{cohort?.partner_institution_id ? 'Set by the cohort.' : 'Optional.'}</p>
          <Button type="submit" disabled={busy || !!queuedId}>{busy ? 'Working…' : 'Upload and process'}</Button>
        </form>
        <aside className="imports-packet-status" aria-live="polite">
          <h3>Packet status</h3>
          {recent ? <>
            {recent.filename && <p className="imports-packet-file">{recent.filename}</p>}
            {recent.assignedTo ? <>
              <p className="imports-packet-state">Assigned</p>
              <a href={caseHref(recent.assignedTo.id)} className="student-link">Open {recent.assignedTo.name}</a>
            </> : <>
              <p className="imports-packet-state">{recent.status ? statusLabel[recent.status] : 'Uploaded'}</p>
              <a href={caseHref(recent.id)} className="student-link">Open uploaded case</a>
              {queuedId && <p className="meta">Processing runs in the background. This status updates when it finishes.</p>}
              {pollTimeout && <p className="meta">Still processing after a long wait. Open the case to check its current status.</p>}
              {(recent.status === 'failed' || (recent.status === 'uploaded' && !busy)) &&
                <Button type="button" variant="outline" disabled={busy} onClick={() => void run(() => process(recent.id))}>Retry processing</Button>}
            </>}
          </> : <p className="meta">{busy ? 'Uploading packet…' : 'No packet uploaded in this session. Upload a file to see its status here.'}</p>}
        </aside>
      </div>
      {error && <p className="imports-notice imports-error" role="alert">{error}</p>}
    </Panel>
    <Panel id="unmatched" title="Unmatched packets" busy={!packets && !listError} headingRef={unmatchedHeading}
      aside={<span className="imports-count">{unmatchedCount}</span>}>
      <div className="imports-panel-tools">
        <Button variant="outline" type="button" onClick={onRefresh}>Refresh Imports data</Button>
      </div>
      {listError && <p className="imports-error" role="alert">{listError}</p>}
      <p role="status" className="meta">{assigned ? <>{assigned.text} <a className="student-link" href={caseHref(assigned.caseId)}>Open case</a></> :
        !packets && !listError ? 'Loading unmatched packets…' : ''}</p>
      {!listError && packets?.length === 0 && <p className="meta">No unmatched packets{cohort ? ' in this cohort' : ''}.</p>}
      {!listError && !!packets?.length && <ul className="plain-list imports-list">{packets.map(packet =>
        <UnmatchedPacket api={api} packet={packet} scope={scope} key={packet.case_id} onAssigned={target => {
          unmatchedHeading.current?.focus()
          setPackets(current => current?.filter(row => row.case_id !== packet.case_id))
          setAssigned({ text: `${packet.filename || 'Packet'} assigned to ${target.student_name}.`, caseId: target.case_id })
          if (recent?.id === packet.case_id) setRecent({ ...recent, assignedTo: { id: target.case_id, name: target.student_name } })
          setRevision(value => value + 1)
          onRefresh()
        }} />)}</ul>}
    </Panel>
  </>
}

export function Imports(props: Props) {
  const { cohort, cohortPending, cohortError, cohortRefreshing, rows, rowsStatus, api, settings, onRefresh, onCohortCreated } = props
  const [unmatched, setUnmatched] = useState<UnmatchedState>({ count: null, error: false })
  const pageHeading = useRef<HTMLHeadingElement>(null)
  const historyHeading = useRef<HTMLHeadingElement>(null)
  const reviewTrigger = useRef<HTMLButtonElement | null>(null)
  const [createRequest, setCreateRequest] = useState(0)
  const [reviewState, setReviewState] = useState<
    { cohortId: string; receipt: ImportReceipt } | { cohortId: string; notice: string }
  >()
  const currentReview = reviewState?.cohortId === cohort?.id ? reviewState : undefined
  const review = currentReview && 'receipt' in currentReview ? currentReview.receipt : undefined
  const firstRun = !!cohort && cohort.student_count === 0 && cohort.imports.length === 0

  useEffect(() => {
    setUnmatched({ count: null, error: false })
    setReviewState(undefined)
  }, [cohort?.id])
  return <div className="imports-page">
    <header className="page-heading">
      <div>
        <h1 className="page-title" tabIndex={-1} ref={pageHeading}>Imports</h1>
        <p className="meta">{cohort ? `${cohort.school_name} / ${cohort.academic_year}` : 'Roster and packet intake'}</p>
      </div>
    </header>
    <PageNotices />
    {rowsStatus === 'error' && <div className="imports-error imports-row-error" role="alert">
      <p>Cohort student data could not be loaded. Roster counts are unavailable until the request succeeds.</p>
      <Button type="button" variant="outline" onClick={() => {
        onRefresh()
        pageHeading.current?.focus()
      }}>Retry student data</Button>
    </div>}
    {cohortError && cohort && !cohortPending && !cohortRefreshing && <div className="imports-error imports-row-error" role="alert">
      <p>Cohort totals could not be refreshed. The blocker count is unavailable until the request succeeds.</p>
      <Button type="button" variant="outline" onClick={() => {
        onRefresh()
        pageHeading.current?.focus()
      }}>Retry cohort data</Button>
    </div>}
    {cohort ? <StatStrip label="Cohort overview" items={cohortStats(cohort, rows, rowsStatus, unmatched, Boolean(cohortError), Boolean(cohortRefreshing))} /> :
      <p className="imports-context-empty" role="status">{cohortError
        ? 'Cohort intake is paused until the selected cohort loads.'
        : cohortPending
          ? 'Loading the selected cohort before roster or packet work can continue.'
          : <>No cohort selected. Choose a school cohort above, or{' '}
            <Button type="button" variant="outline" onClick={() => setCreateRequest(value => value + 1)}>Start a new cohort</Button> to begin.</>}</p>}
    {firstRun && <p className="imports-context-empty" role="status">
      New cohort. Start with step 1, a roster import, so packets have students to match. Then upload application packets.
    </p>}
    <div className="imports-layout">
      <div className="imports-roster">
        {cohortPending ? <Panel id="imports-loading-cohort" title={cohortError ? 'Cohort unavailable' : 'Loading cohort'} busy={!cohortError}>
          <p role={cohortError ? 'alert' : 'status'}>{cohortError
            ? 'The selected cohort could not be loaded. Packet upload stays paused until the retry succeeds.'
            : 'Loading the selected cohort. Packet upload is paused until it is ready.'}</p>
          <Button type="button" variant="outline" onClick={() => {
            onRefresh()
            pageHeading.current?.focus()
          }} className="imports-panel-action">Retry cohort load</Button>
        </Panel> : <RosterImport key={`${cohort?.id ?? 'no-cohort'}:${review?.import_id ?? 'new'}`} {...props}
          completedReviewNotice={currentReview && 'notice' in currentReview ? currentReview.notice : undefined}
          onCompleteReview={notice => {
            setReviewState(current => current && current === currentReview ? { cohortId: current.cohortId, notice } : current)
          }}
          review={review} onCancelReview={() => {
            setReviewState(undefined)
            const target = reviewTrigger.current?.isConnected ? reviewTrigger.current : historyHeading.current ?? pageHeading.current
            target?.focus()
          }} />}
      </div>
      {!cohortPending && <div className="imports-packets">
        <Packets key={cohort?.id ?? 'no-cohort'} {...props} onUnmatchedCountChange={setUnmatched} />
      </div>}
      <aside className="imports-rail" aria-label="Cohort records">
        <RecentImports key={`recent-${cohort?.id ?? 'none'}`} cohort={cohort} headingRef={historyHeading}
          unavailable={Boolean(cohortError && cohort && !cohortRefreshing)} refreshing={Boolean(cohortRefreshing && cohort)}
          pending={Boolean(cohortPending && !cohort)} error={Boolean(cohortError && !cohort)} onReview={(receipt, trigger) => {
            reviewTrigger.current = trigger
            if (cohort) setReviewState({ cohortId: cohort.id, receipt })
          }} />
        <CreateCohort api={api} settings={settings} onCohortCreated={onCohortCreated} focusRequest={createRequest} />
      </aside>
    </div>
  </div>
}
