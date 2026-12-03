import { useEffect, useRef, useState, type FormEvent } from 'react'
import { AlertCircle, CalendarDays, Plus, X } from 'lucide-react'
import type { Api } from '../../api'
import { StatStrip } from '../../components/StatStrip'
import { PageNotices } from '../../components/WorkspaceShell'
import { Button } from '../../components/ui/button'
import { Textarea } from '../../components/ui/textarea'
import { caseHref, caseName, statusLabel, type CaseRow } from '../../model'
import {
  bucketFollowUps, clearFollowUp, formatDue, fromInputValue,
  relativeDueLabel, saveFollowUp, toInputValue, type FollowUp, type FollowUpBucketKey,
} from './followUp'
import './planning.css'
import './followUps.css'

export interface PlanningProps {
  api: Api
  rows: CaseRow[]
  selectedId?: string
  onRefresh: () => void
}

type FormState = { caseId: string; kind: FollowUp['kind']; due: string; note: string }
type Message = { tone: 'ok' | 'error'; text: string; scope: 'agenda' | 'editor' }
type Editing = { caseId: string; name: string }
type Filter = 'all' | FollowUpBucketKey

const bucketOrder: readonly FollowUpBucketKey[] = ['past_due', 'today', 'next_7_days', 'later']
const bucketLabel: Record<FollowUpBucketKey, string> = {
  past_due: 'Past due', today: 'Today', next_7_days: 'Next 7 days', later: 'Later',
}
const filters: readonly { key: Filter; label: string }[] = [
  { key: 'all', label: 'All' },
  { key: 'past_due', label: 'Past due' },
  { key: 'today', label: 'Today' },
  { key: 'next_7_days', label: 'Next 7 days' },
  { key: 'later', label: 'Later' },
]

function initialForm(rows: CaseRow[], selectedId?: string): FormState {
  const caseId = rows.find(row => row.case_id === selectedId)?.case_id ?? ''
  return { caseId, kind: 'reminder', due: '', note: '' }
}

export function FollowUps({ api, rows, selectedId, onRefresh }: PlanningProps) {
  const buckets = bucketFollowUps(rows)
  const scheduledCount = bucketOrder.reduce((count, key) => count + buckets[key].length, 0)
  const [form, setForm] = useState<FormState>(() => initialForm(rows, selectedId))
  const [editing, setEditing] = useState<Editing | null>(null)
  const [editorOpen, setEditorOpen] = useState(() => scheduledCount === 0 || Boolean(selectedId))
  const [filter, setFilter] = useState<Filter>('all')
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState<Message | null>(null)
  const caseSelect = useRef<HTMLSelectElement>(null)
  const dueInput = useRef<HTMLInputElement>(null)
  const scheduleButton = useRef<HTMLButtonElement>(null)
  const allFilter = useRef<HTMLButtonElement>(null)
  const agendaHeading = useRef<HTMLHeadingElement>(null)
  const editor = useRef<HTMLElement>(null)
  const focusAfterBusy = useRef<'case' | 'due' | 'agenda' | null>(null)
  const returnFocus = useRef<HTMLButtonElement | null>(null)
  const focusRequest = useRef<'case' | 'due' | null>(null)
  const selectedCaseAvailable = Boolean(selectedId && rows.some(row => row.case_id === selectedId))

  function focusEditor(request: 'case' | 'due') {
    const target = request === 'due' ? dueInput.current : caseSelect.current
    target?.focus({ preventScroll: true })
    target?.scrollIntoView({ block: 'nearest' })
  }

  useEffect(() => {
    if (!selectedId || !selectedCaseAvailable) return
    setForm(current => current.caseId === selectedId ? current : { ...current, caseId: selectedId })
    setEditing(null)
    setEditorOpen(true)
  }, [selectedId, selectedCaseAvailable])

  useEffect(() => {
    if (scheduledCount === 0) setEditorOpen(true)
  }, [scheduledCount])

  useEffect(() => {
    const request = focusRequest.current
    if (!editorOpen || !request) return
    focusRequest.current = null
    focusEditor(request)
  }, [editorOpen, editing])

  useEffect(() => {
    if (editing) return
    const target = returnFocus.current
    if (!target) return
    returnFocus.current = null
    if (target.isConnected) target.focus()
  }, [editing])

  useEffect(() => {
    const breakpoint = window.matchMedia('(min-width: 1024px)')
    let previous: HTMLElement | undefined
    const trackFocus = (event: FocusEvent) => {
      const target = event.target
      previous = target instanceof HTMLElement && (editor.current?.contains(target) || target === scheduleButton.current)
        ? target : undefined
    }
    const restoreFocus = () => {
      const target = previous
      if (!target?.isConnected || target.getClientRects().length) return
      if (breakpoint.matches) (editing ? dueInput.current : caseSelect.current)?.focus()
      else scheduleButton.current?.focus()
    }
    document.addEventListener('focusin', trackFocus)
    breakpoint.addEventListener('change', restoreFocus)
    return () => {
      document.removeEventListener('focusin', trackFocus)
      breakpoint.removeEventListener('change', restoreFocus)
    }
  }, [editing])

  useEffect(() => {
    if (busy || !focusAfterBusy.current) return
    const target = focusAfterBusy.current
    focusAfterBusy.current = null
    if (target === 'agenda') agendaHeading.current?.focus()
    else focusEditor(target)
  }, [busy])

  function openEditor() {
    const request = editing ? 'due' : 'case'
    if (editorOpen) {
      focusEditor(request)
      return
    }
    setEditorOpen(true)
    setMessage(null)
    focusRequest.current = request
  }

  function closeEditor() {
    setEditorOpen(false)
    scheduleButton.current?.focus()
  }

  async function schedule(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const dueAt = fromInputValue(form.due)
    if (!form.caseId || !dueAt) {
      setMessage({ tone: 'error', text: 'Choose a case and a due date and time.', scope: 'editor' })
      return
    }
    const row = rows.find(item => item.case_id === form.caseId)
    const name = row ? caseName(row) : form.caseId
    const kind = form.kind
    focusAfterBusy.current = editing ? 'due' : 'case'
    setBusy(true)
    setMessage(null)
    try {
      await saveFollowUp(api, form.caseId, { kind, due_at: dueAt, note: form.note.trim() || null })
      setForm(current => ({ ...current, due: '', note: '' }))
      if (editing) {
        returnFocus.current = null
        setEditing(null)
      }
      setMessage({ tone: 'ok', text: `${name} follow-up ${editing ? 'updated' : 'scheduled'} for ${formatDue(dueAt)}.`, scope: 'editor' })
      onRefresh()
    } catch (failure) {
      setMessage({ tone: 'error', text: `Could not ${editing ? 'reschedule' : 'schedule'} a follow-up for ${name}: ${(failure as Error).message}`, scope: 'editor' })
    } finally {
      setBusy(false)
    }
  }

  function reschedule(row: CaseRow, followUp: FollowUp, trigger: HTMLButtonElement) {
    returnFocus.current = trigger
    setForm({
      caseId: row.case_id, kind: followUp.kind,
      due: toInputValue(followUp.due_at), note: followUp.note ?? '',
    })
    setEditing({ caseId: row.case_id, name: caseName(row) })
    setEditorOpen(true)
    setMessage(null)
    focusRequest.current = 'due'
  }

  function cancelEdit() {
    setEditing(null)
    setForm(initialForm(rows, selectedId))
    setMessage(null)
  }

  async function clear(row: CaseRow, followUp: FollowUp) {
    const name = caseName(row)
    focusAfterBusy.current = 'agenda'
    setBusy(true)
    setMessage(null)
    try {
      await clearFollowUp(api, row.case_id, followUp)
      if (editing?.caseId === row.case_id) {
        returnFocus.current = null
        setEditing(null)
        setForm(initialForm(rows, selectedId))
      }
      setMessage({ tone: 'ok', text: `Follow-up cleared for ${name}.`, scope: 'agenda' })
      onRefresh()
    } catch (failure) {
      setMessage({ tone: 'error', text: `Could not clear the follow-up for ${name}: ${(failure as Error).message}`, scope: 'agenda' })
    } finally {
      setBusy(false)
    }
  }

  const visibleBuckets: readonly FollowUpBucketKey[] = filter === 'all' ? bucketOrder : [filter]
  const visibleCount = visibleBuckets.reduce((count, key) => count + buckets[key].length, 0)

  return <>
    <header className="page-heading follow-ups-heading">
      <h1 className="page-title" tabIndex={-1}>Follow-ups</h1>
      <Button ref={scheduleButton} type="button" className="follow-ups-schedule-toggle"
        aria-expanded={editorOpen} aria-controls="follow-ups-editor" disabled={busy} onClick={openEditor}>
        <Plus aria-hidden="true" />Schedule follow-up
      </Button>
    </header>
    <PageNotices />

    <StatStrip label="Follow-up counts" items={[
      { label: 'All follow-ups', value: scheduledCount.toLocaleString() },
      { label: 'Past due', value: buckets.past_due.length.toLocaleString() },
      { label: 'Today', value: buckets.today.length.toLocaleString() },
      { label: 'Next 7 days', value: buckets.next_7_days.length.toLocaleString() },
      { label: 'Later', value: buckets.later.length.toLocaleString() },
    ]} />

    {message?.scope === 'agenda' && <p className="planning-result follow-ups-result" data-tone={message.tone}
      role={message.tone === 'error' ? 'alert' : 'status'}>{message.text}</p>}

    <div className="follow-ups-layout">
      <section className="follow-ups-agenda" aria-labelledby="follow-ups-agenda-title">
        <div className="follow-ups-agenda-heading">
          <h2 id="follow-ups-agenda-title" ref={agendaHeading} tabIndex={-1}>Agenda</h2>
          <p className="meta">{scheduledCount.toLocaleString()} scheduled</p>
        </div>
        <div className="follow-ups-filters" role="group" aria-label="Filter follow-ups by due date">
          {filters.map(option => <Button key={option.key} ref={option.key === 'all' ? allFilter : undefined}
            type="button" variant="ghost" className="follow-ups-filter" aria-pressed={filter === option.key}
            onClick={() => setFilter(option.key)}>{option.label}</Button>)}
        </div>

        {!rows.length ? <div className="follow-ups-empty">
          <p>No cases in this cohort. Follow-ups can be scheduled once cases are loaded.</p>
          <a className="student-link" href="#/queue">Open Queue</a>
        </div> : !scheduledCount ? <div className="follow-ups-empty">
          <p>No follow-ups are scheduled for this cohort.</p>
          <Button type="button" onClick={openEditor}>Schedule follow-up</Button>
        </div> : !visibleCount ? <div className="follow-ups-empty">
          <p>No follow-ups match this filter.</p>
          <Button type="button" onClick={() => {
            setFilter('all')
            allFilter.current?.focus()
          }}>Show all follow-ups</Button>
        </div> : visibleBuckets.map(key => buckets[key].length ? <section className="follow-ups-bucket"
          key={key} aria-labelledby={`follow-ups-bucket-${key}`}>
          <h3 id={`follow-ups-bucket-${key}`} className={filter === 'all' ? undefined : 'sr-only'}>{bucketLabel[key]}
            <span className="follow-ups-bucket-count numeric">{buckets[key].length.toLocaleString()}</span>
          </h3>
          <ul className="follow-ups-bucket-list" role="list">
            {buckets[key].map(({ row, followUp }) => {
              const name = caseName(row)
              const relative = relativeDueLabel(followUp.due_at)
              return <li className="follow-ups-agenda-row" key={row.case_id} data-bucket={key}>
                <div className="follow-ups-due-zone">
                  <span className="follow-ups-due-label">
                    {key === 'past_due' ? <AlertCircle aria-hidden="true" /> : <CalendarDays aria-hidden="true" />}
                    {bucketLabel[key]}
                  </span>
                  {relative && key !== 'today' && <span className="follow-ups-due-relative">{relative}</span>}
                  <time dateTime={followUp.due_at}>{formatDue(followUp.due_at)}</time>
                </div>
                <div className="follow-ups-agenda-body">
                  <div className="follow-ups-case-title">
                    <h4><a className="student-link" href={caseHref(row.case_id)}>{name}</a></h4>
                    <span className="follow-ups-status">{statusLabel[row.status]}</span>
                  </div>
                  <dl className="follow-ups-case-meta">
                    <div><dt>Grade</dt><dd>{row.grade_level?.trim().replace(/^grade\s+/i, '') || 'Not recorded'}</dd></div>
                    <div><dt>Institution</dt><dd>{row.institution_id || 'Not recorded'}</dd></div>
                    <div><dt>Follow-up</dt><dd>{followUp.kind === 'snooze' ? 'Snooze' : 'Reminder'}</dd></div>
                  </dl>
                  <p className="follow-ups-note"><span>Note</span>{followUp.note || 'No note added.'}</p>
                  <div className="follow-ups-row-actions">
                    <Button type="button" variant="outline" size="sm" disabled={busy}
                      aria-label={`Reschedule follow-up for ${name}`}
                      onClick={event => reschedule(row, followUp, event.currentTarget)}>Reschedule</Button>
                    <Button type="button" variant="outline" size="sm" disabled={busy}
                      aria-label={`Clear follow-up for ${name}`}
                      onClick={() => void clear(row, followUp)}>Clear</Button>
                  </div>
                </div>
              </li>
            })}
          </ul>
        </section> : null)}
      </section>

      <aside id="follow-ups-editor" ref={editor} className="follow-ups-editor" data-open={editorOpen}
        aria-labelledby="follow-ups-editor-title">
        <div className="follow-ups-editor-heading">
          <div>
            <h2 id="follow-ups-editor-title">{editing ? `Reschedule for ${editing.name}` : 'Schedule a follow-up'}</h2>
          </div>
          <Button type="button" variant="ghost" size="icon" className="follow-ups-editor-close"
            aria-label="Close follow-up editor" disabled={busy} onClick={closeEditor}><X aria-hidden="true" /></Button>
        </div>
        {message?.scope === 'editor' && <p className="planning-result follow-ups-editor-result" data-tone={message.tone}
          role={message.tone === 'error' ? 'alert' : 'status'}>{message.text}</p>}
        {rows.length ? <form onSubmit={event => void schedule(event)} aria-labelledby="follow-ups-editor-title" aria-busy={busy}>
          <fieldset disabled={busy}>
            <legend className="sr-only">Follow-up details</legend>
            <label className="planning-field" htmlFor="follow-up-case">Case
              <select ref={caseSelect} id="follow-up-case" name="case" value={form.caseId} required
                disabled={editing !== null}
                onChange={event => setForm(current => ({ ...current, caseId: event.target.value }))}>
                <option value="">Choose a case</option>
                {rows.map(row => <option key={row.case_id} value={row.case_id}>{caseName(row)}</option>)}
              </select>
            </label>
            <label className="planning-field" htmlFor="follow-up-kind">Follow-up type
              <select id="follow-up-kind" name="kind" value={form.kind}
                onChange={event => setForm(current => ({ ...current, kind: event.target.value as FollowUp['kind'] }))}>
                <option value="reminder">Reminder</option>
                <option value="snooze">Snooze</option>
              </select>
            </label>
            <label className="planning-field" htmlFor="follow-up-due">Due date and time
              <input ref={dueInput} id="follow-up-due" name="due" type="datetime-local" value={form.due} required
                onChange={event => setForm(current => ({ ...current, due: event.target.value }))} />
            </label>
            <label className="planning-field" htmlFor="follow-up-note">Note (optional)
              <Textarea id="follow-up-note" className="planning-note" name="note" value={form.note} maxLength={500}
                onChange={event => setForm(current => ({ ...current, note: event.target.value }))} />
            </label>
            <div className="follow-ups-form-actions">
              {editing && <Button type="button" variant="outline" onClick={cancelEdit}>Cancel edit</Button>}
              <Button type="submit">{editing ? 'Save new date' : 'Schedule'}</Button>
            </div>
          </fieldset>
        </form> : <p className="follow-ups-editor-empty">No cases in this cohort. Follow-ups can be scheduled once cases are loaded.</p>}
      </aside>
    </div>
  </>
}
