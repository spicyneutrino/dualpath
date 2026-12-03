import { useId, useRef, useState, type FormEvent } from 'react'
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '../../components/ui/dialog'
import { toInputValue } from '../planning/followUp'
import { EvidenceRefs, type OpenCitation } from './CaseEvidence'
import { CasePanel, CaseStatusMark } from './CaseSections'
import {
  errorText, fieldTitle, issueMessage, locateCitation, participationStatuses, title,
  type CaseDetail, type Citation, type Reading, type ReviewIssue, type SourcePage, type TermOption,
} from './case-data'

type ActionField = {
  name: string
  label: string
  initial?: string
  optional?: boolean
  multiline?: boolean
  options?: { value: string; label: string }[]
  file?: boolean
  dateTime?: boolean
  readOnly?: boolean
}

const datePresets = [['Tomorrow', 1], ['Next week', 7]] as const

export type ReviewAction = {
  title: string
  description: string
  submit: string
  fields: ActionField[]
  perform: (form: FormData) => Promise<string>
  focusCancel?: boolean
  list?: string[]
  returnTo?: string
}

export type WriteCase = (suffix: string, data: object) => Promise<unknown>

const reasonField = { name: 'reason', label: 'Reason', multiline: true }

const text = (form: FormData, name: string) => String(form.get(name) ?? '').trim()

export function ReviewActionDialog({ action, saving, onDismiss, onSubmit, onReturnFocus }: {
  action: ReviewAction
  saving: boolean
  onDismiss: () => void
  onSubmit: (operation: () => Promise<string>) => Promise<void>
  onReturnFocus: () => void
}) {
  const [error, setError] = useState('')
  const [invalid, setInvalid] = useState<string>()
  const errorId = useId()
  const cancel = useRef<HTMLButtonElement>(null)
  const formRef = useRef<HTMLFormElement>(null)

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    const data = new FormData(form)
    const missing = action.fields.find(field => !field.optional &&
      (field.file ? !(data.get(field.name) as File | null)?.size : !text(data, field.name)))
    if (missing) {
      setInvalid(missing.name)
      setError(`${missing.label} is required.`)
      const control = form.elements.namedItem(missing.name)
      if (control instanceof HTMLElement) control.focus()
      return
    }
    setError('')
    setInvalid(undefined)
    try {
      await onSubmit(() => action.perform(data))
    } catch (failure) {
      setError(errorText(failure))
    }
  }

  return <Dialog open onOpenChange={open => { if (!open && !saving) onDismiss() }}>
    <DialogContent className="case-modal" showCloseButton={false}
      onCloseAutoFocus={event => { event.preventDefault(); onReturnFocus() }}
      onOpenAutoFocus={event => {
        event.preventDefault()
        const initial = action.focusCancel ? cancel.current
          : formRef.current?.querySelector<HTMLElement>('input:not([readonly]), select, textarea') ?? cancel.current
        initial?.focus()
      }}
      onPointerDownOutside={event => event.preventDefault()}
      onEscapeKeyDown={event => { if (saving) event.preventDefault() }}>
      <DialogTitle className="case-modal-title">{action.title}</DialogTitle>
      <DialogDescription>{action.description}</DialogDescription>
      {action.list && <ul className="case-action-list">{action.list.map((item, index) => <li key={index}>{item}</li>)}</ul>}
      <form className="case-form" noValidate ref={formRef} onSubmit={submit} aria-busy={saving}>
        {action.fields.map(field => {
          const attributes = {
            name: field.name, defaultValue: field.initial, required: !field.optional,
            'aria-invalid': invalid === field.name || undefined, 'aria-describedby': invalid === field.name ? errorId : undefined,
          }
          return <div key={field.name} className="case-field"><label>{field.label}{field.optional && <span className="case-meta-text"> (optional)</span>}
            {field.options ? <select {...attributes}>
              {field.options.map(option => <option key={option.value} value={option.value}>{option.label}</option>)}
            </select> : field.multiline ? <textarea rows={3} {...attributes} />
              : <input {...attributes} readOnly={field.readOnly} type={field.file ? 'file' : field.dateTime ? 'datetime-local' : 'text'}
                accept={field.file ? '.pdf,.png,.jpg,.jpeg,application/pdf,image/png,image/jpeg' : undefined} />}
          </label>
          {field.dateTime && <div className="case-inline-controls">{datePresets.map(([label, days]) =>
            <button key={label} type="button" className="case-text-button" onClick={() => {
              const control = formRef.current?.elements.namedItem(field.name)
              const due = new Date()
              due.setDate(due.getDate() + days)
              due.setHours(9, 0, 0, 0)
              if (control instanceof HTMLInputElement) control.value = toInputValue(due.toISOString())
            }}>{label}</button>)}</div>}
          </div>
        })}
        {error && <p role="alert" id={errorId} className="case-error">{error}</p>}
        <div className="case-modal-actions">
          <button type="button" className="case-button" ref={cancel} disabled={saving} onClick={onDismiss}>Cancel</button>
          <button type="submit" className="case-button case-primary" disabled={saving}>{saving ? 'Saving…' : action.submit}</button>
        </div>
      </form>
    </DialogContent>
  </Dialog>
}

export function approvalAction(detail: CaseDetail, write: WriteCase, override = false): ReviewAction {
  if (detail.status === 'approved') return {
    title: 'Reopen case', description: 'Reopen the packet for counselor review.', submit: 'Reopen for review',
    fields: [reasonField], returnTo: 'case-decision-title',
    perform: async data => {
      await write('/reopen', { reason: text(data, 'reason') })
      return 'Case reopened.'
    },
  }
  const blockers = detail.open_issues.filter(issue => issue.severity === 'blocking')
  const outstanding = blockers.map(issue => {
    const numbers = [...new Set(issue.evidence.flatMap(item => item.page === null ? [] : [item.page]))].sort((a, b) => a - b)
    return [issueMessage(issue), numbers.length ? `Page${numbers.length === 1 ? '' : 's'} ${numbers.join(', ')}` : ''].filter(Boolean).join(' · ')
  })
  return {
    title: override ? 'Override approval' : 'Approve case',
    description: override ? `Approve this packet with ${outstanding.length} unresolved blocking ${outstanding.length === 1 ? 'issue' : 'issues'}. The audit trail records your note and these items:`
      : 'Approve the packet review. Course eligibility and participation are tracked separately.',
    list: override ? outstanding : undefined,
    returnTo: 'case-decision-title',
    submit: override ? 'Confirm override' : 'Approve',
    fields: [{ name: 'note', label: override ? 'Override note' : 'Approval note', optional: !override, multiline: true }],
    focusCancel: override,
    perform: async data => {
      await write('/approve', { note: text(data, 'note'), override, expected_blockers: blockers,
        expected_upload_sha256: detail.audit.findLast(event => event.kind === 'upload')?.detail.sha256 })
      return override ? 'Case approved with an override.' : 'Case approved.'
    },
  }
}

export function saveReadingCorrection<T>(reading: Reading, newRaw: string, reason: string, pages: SourcePage[],
  active: Citation | null, write: (suffix: string, data: object) => Promise<T>) {
  const source = active?.readingPath === reading.path && locateCitation(pages, active.evidence)
    ? active.evidence : undefined
  return write('/corrections', { path: reading.path, new_raw: newRaw, reason, evidence: source })
}

function resolveAction(issue: ReviewIssue, write: WriteCase): ReviewAction {
  return {
    title: 'Resolve issue', description: issueMessage(issue), submit: 'Save resolution',
    fields: [{ name: 'note', label: 'Resolution note', multiline: true }],
    perform: async data => {
      await write(`/issues/${issue.index}/resolve`, { note: text(data, 'note'), expected_issue: issue })
      return 'Issue resolved.'
    },
  }
}

export type ShowAction = (target: HTMLElement, action: ReviewAction, fallbackId?: string) => void

export function CaseIssues({ issues, values, editable, onReading, pages, active, onOpen, write, onAction }: {
  issues: ReviewIssue[]
  values: Reading[]
  editable: boolean
  onReading: (target: HTMLElement, path: string) => void
  pages: SourcePage[]
  active: Citation | null
  onOpen: OpenCitation
  write: WriteCase
  onAction: ShowAction
}) {
  const paths = new Set(values.map(reading => reading.path))
  const blocking = issues.filter(issue => issue.severity === 'blocking').length
  return <details className="case-panel case-issues-panel" id="case-issues" open={issues.length <= 3 || undefined}>
    <summary><h2 tabIndex={-1} id="case-issues-title">All open issues</h2>
      <span className="case-meta-text">{blocking > 0 ? `${blocking} blocking · ${issues.length} open` : `${issues.length} open`}</span>
    </summary>
    <ul className="case-record-list">{issues.map(issue => {
      const path = issue.path
      const label = path ? fieldTitle(path) : 'issue'
      return <li key={issue.index} className="case-issue">
        <div className="case-row-heading">
          <p>{issueMessage(issue)}</p><CaseStatusMark badge status={[title(issue.severity),
            issue.severity === 'blocking' ? 'bad' : issue.severity === 'warning' ? 'review' : 'neutral']} />
        </div>
        <div className="case-inline-controls">
          {path && paths.has(path) && <button type="button" className="case-text-button"
            onClick={event => onReading(event.currentTarget, path)}>Go to {label}</button>}
          <EvidenceRefs pages={pages} active={active} onOpen={onOpen} evidence={issue.evidence} label={label} readingPath={path ?? undefined} />
          {editable && !issue.requires_recovery &&
            <button type="button" className="case-button"
            onClick={event => onAction(event.currentTarget, resolveAction(issue, write), 'case-issues-title')}>Resolve issue</button>}
        </div>
      </li>
    })}</ul>
  </details>
}

export function CaseRoster({ detail, cohortLabel, editable, write, onAction }: {
  detail: CaseDetail; cohortLabel?: string; editable: boolean; write: WriteCase; onAction: ShowAction
}) {
  return <CasePanel id="case-roster" title="Roster and context">
    <div className="case-panel-body">
      <dl className="case-key-values">
        <div><dt>Roster ID</dt><dd>{detail.roster_id ?? 'Unmatched'}</dd></div>
        <div><dt>Cohort</dt><dd>{cohortLabel ?? detail.cohort_id ?? 'Unassigned'}</dd></div>
        <div><dt>Partner institution</dt><dd>{detail.institution_id ?? 'Unassigned'}</dd></div>
        <div><dt>Program</dt><dd>{detail.program_id ?? 'Unassigned'}</dd></div>
      </dl>
      {detail.identity_links.length > 0 && <details className="case-identity-links">
        <summary>Identity links ({detail.identity_links.length})</summary>
        <ul>{detail.identity_links.map((link, index) => <li key={index}>
          <strong>{link.source_kind === 'act' ? 'ACT' : title(link.source_kind)} · {link.linked_key}</strong>
          {link.reason && <p className="case-meta-text">{link.reason}</p>}
        </li>)}</ul>
      </details>}
      <div className="case-inline-controls">
        {editable && <button type="button" className="case-button" onClick={event => onAction(event.currentTarget, {
          title: 'Confirm roster match', description: 'Confirm the roster record attached to the reviewed student.', submit: 'Save roster match',
          fields: [{ name: 'roster_id', label: 'Roster ID', initial: detail.roster_id ?? '' }, reasonField],
          perform: async data => {
            await write('/match', { roster_id: text(data, 'roster_id'), reason: text(data, 'reason') })
            return 'Roster ID confirmed.'
          },
        })}>Confirm roster match</button>}
        <button type="button" className="case-button" onClick={event => onAction(event.currentTarget, {
          title: 'Update cohort or partner context', description: 'Record the reason for changing the cohort, institution, or program.', submit: 'Save context',
          fields: [
            { name: 'cohort_id', label: 'Cohort ID', initial: detail.cohort_id ?? '', optional: true },
            { name: 'institution_id', label: 'Partner institution ID', initial: detail.institution_id ?? '', optional: true },
            { name: 'program_id', label: 'Program ID', initial: detail.program_id ?? '', optional: true },
            reasonField,
          ],
          perform: async data => {
            await write('/context', { cohort_id: text(data, 'cohort_id'), institution_id: text(data, 'institution_id'),
              program_id: text(data, 'program_id'), reason: text(data, 'reason') })
            return 'Case context updated.'
          },
        })}>Update context</button>
      </div>
    </div>
  </CasePanel>
}

export function CaseParticipation({ detail, pages, active, onOpen, write, onAction, courseOptions, terms }: {
  detail: CaseDetail; pages: SourcePage[]; active: Citation | null; onOpen: OpenCitation; write: WriteCase; onAction: ShowAction
  courseOptions: { value: string; label: string }[]; terms: TermOption[]
}) {
  const editParticipation = (entry?: CaseDetail['participations'][number]): ReviewAction => ({
    title: 'Record course status', description: 'Record a course lifecycle status and its supporting reason or evidence.',
    submit: 'Record status',
    fields: [
      { name: 'course_id', label: entry || !courseOptions.length ? 'Course ID' : 'Course', initial: entry?.course_id ?? '',
        readOnly: Boolean(entry), options: entry || !courseOptions.length ? undefined : courseOptions },
      { name: 'status', label: 'Status', initial: entry?.status ?? 'applied',
        options: participationStatuses.map(status => ({ value: status, label: title(status) })) },
      { name: 'term', label: 'Term', initial: entry?.term ?? '', optional: true,
        options: !entry && terms.length ? [{ value: '', label: 'Not specified' }, ...terms.map(term => ({ value: term.id, label: term.label }))] : undefined },
      { ...reasonField, label: 'Reason or evidence' },
    ],
    perform: async data => {
      await write('/participations', { course_id: text(data, 'course_id'), status: text(data, 'status'),
        term: text(data, 'term') || null, reason: text(data, 'reason') })
      return 'Course participation updated.'
    },
  })
  return <CasePanel id="case-participation" title="Course participation">
    <div className="case-panel-body">
      <div className="case-row-heading">
        <span>Dual credit</span>
        <CaseStatusMark badge status={detail.dual_credit_participating ? ['Participating', 'ok'] : ['Not participating', 'neutral']} />
      </div>
      <div className="case-inline-controls">
        <button type="button" className="case-button"
          onClick={event => onAction(event.currentTarget, {
            title: detail.dual_credit_participating ? 'Remove dual credit participation' : 'Mark as participating',
            description: 'Record the student’s school-level dual credit participation and the reason for this change.',
            submit: 'Save participation', fields: [reasonField],
            perform: async data => {
              await write('/participating', { participating: !detail.dual_credit_participating, reason: text(data, 'reason') })
              return 'Dual credit participation updated.'
            },
          })}>{detail.dual_credit_participating ? 'Remove dual credit participation' : 'Mark as participating'}</button>
        <button type="button" className="case-button"
          onClick={event => onAction(event.currentTarget, editParticipation())}>Record course status</button>
      </div>
    </div>
    {detail.participations.length ? <ul className="case-record-list">{detail.participations.map(entry => <li key={entry.course_id} className="case-participation-row">
      <div className="case-row-heading">
        <strong>{entry.title ?? entry.course_id}</strong>
        <CaseStatusMark badge status={[title(entry.status), 'neutral']} />
      </div>
      {entry.term && <p className="case-meta-text">{entry.term}</p>}
      <div className="case-inline-controls">
        <EvidenceRefs pages={pages} active={active} onOpen={onOpen} label={entry.title ?? entry.course_id} evidence={entry.evidence} />
        <button type="button" className="case-text-button" aria-label={`Update ${entry.title ?? entry.course_id} status`}
          onClick={event => onAction(event.currentTarget, editParticipation(entry))}>Edit status</button>
      </div>
    </li>)}</ul> : <p className="case-empty">No course statuses recorded.</p>}
  </CasePanel>
}
