import { useEffect, useRef, useState, type FormEvent } from 'react'
import { ArrowUpRight } from 'lucide-react'
import type { Api } from '../../api'
import { caseHref, caseName, gradeKey, gradeLabel, searchCases, type CaseRow } from '../../model'
import { lanesFor } from '../../queue'
import { QueueLedger } from '../../components/QueueLedger'
import { StatStrip } from '../../components/StatStrip'
import { PageNotices } from '../../components/WorkspaceShell'
import { Button } from '../../components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '../../components/ui/dialog'
import { BulkFollowUpPolicy } from './BulkFollowUpPolicy'
import {
  followUpLabel, followUpOf, formatDue, fromInputValue, isPastDue,
  scheduleSelected as saveSelectedFollowUps,
} from './followUp'
import './planning.css'
import './groups.css'

export interface PlanningProps {
  api: Api
  rows: CaseRow[]
  selectedId?: string
  onRefresh: () => void
}

type Group = { key: string; label: string; rows: CaseRow[] }
type Sort = 'default' | 'desc' | 'asc'
type IndexSort = 'name' | 'count'
type Message = { tone: 'ok' | 'error'; text: string }
const emptySchedule = { kind: 'reminder' as 'snooze' | 'reminder', due: '', note: '' }

const groupPath = (key: string) => `#/groups/${encodeURIComponent(key)}`
const plural = (count: number, singular: string, pluralForm = `${singular}s`) => (
  `${count.toLocaleString()} ${count === 1 ? singular : pluralForm}`
)
const nameCollator = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' })
function decodeKey(value?: string) {
  if (!value) return ''
  try { return decodeURIComponent(value) } catch { return value }
}

function deriveGroups(rows: CaseRow[]) {
  const grades = new Map<string, CaseRow[]>()
  const institutions = new Map<string, CaseRow[]>()
  const append = (map: Map<string, CaseRow[]>, key: string, row: CaseRow) => {
    const list = map.get(key)
    if (list) list.push(row)
    else map.set(key, [row])
  }
  for (const row of rows) {
    const grade = gradeKey(row.grade_level)
    const institution = row.institution_id?.trim()
    if (grade) append(grades, grade, row)
    if (institution) append(institutions, institution, row)
  }
  const byKey = (left: string, right: string) => {
    const a = Number(left)
    const b = Number(right)
    if (Number.isFinite(a) && Number.isFinite(b) && a !== b) return a - b
    return left.localeCompare(right)
  }
  const gradeGroups: Group[] = [...grades].sort(([a], [b]) => byKey(a, b)).map(([value, members]) => ({
    key: `grade:${value}`, label: gradeLabel(value), rows: members,
  }))
  const institutionGroups: Group[] = [...institutions].sort(([a], [b]) => a.localeCompare(b)).map(([value, members]) => ({
    key: `institution:${value}`, label: value, rows: members,
  }))
  return { gradeGroups, institutionGroups, all: [...gradeGroups, ...institutionGroups] }
}

function studentKey(row: CaseRow) {
  return row.case_id
}

function uniqueStudents(rows: CaseRow[]) {
  const seen = new Set<string>()
  return rows.filter(row => {
    const key = studentKey(row)
    if (seen.has(key)) return false
    seen.add(key)
    return true
  })
}

function groupCounts(rows: CaseRow[]) {
  return {
    approved: rows.filter(row => row.status === 'approved').length,
    rosterOnly: rows.filter(row => row.status === 'roster_only').length,
    openIssues: rows.reduce((total, row) => total + row.open_issue_count, 0),
    withIssues: rows.filter(row => row.open_issue_count > 0).length,
    scheduledFollowUps: rows.filter(row => followUpOf(row)).length,
  }
}

function orderGroups(groups: Group[], sort: IndexSort) {
  if (sort === 'count') {
    return [...groups].sort((left, right) => (
      right.rows.length - left.rows.length || nameCollator.compare(left.label, right.label)
    ))
  }
  return [...groups].sort((left, right) => nameCollator.compare(left.label, right.label))
}

function filterGroups(groups: Group[], query: string) {
  const term = query.trim().toLowerCase()
  return term ? groups.filter(group => group.label.toLowerCase().includes(term)) : groups
}

function sortByAct(rows: CaseRow[], sort: Sort) {
  if (sort === 'default') return rows
  const score = (row: CaseRow) => {
    const value = Number.parseFloat(row.act_composite ?? '')
    return Number.isFinite(value) ? value : null
  }
  return [...rows].sort((left, right) => {
    const a = score(left)
    const b = score(right)
    if (a === null && b === null) return 0
    if (a === null) return 1
    if (b === null) return -1
    return sort === 'desc' ? b - a : a - b
  })
}

function GroupCard({ group }: { group: Group }) {
  const total = group.rows.length
  const { approved, withIssues, scheduledFollowUps } = groupCounts(group.rows)
  const percent = total ? Math.round(100 * approved / total) : 0
  return <a className="groups-card" href={groupPath(group.key)}>
    <span className="groups-card-head">
      <span className="groups-card-title">{group.label}</span>
      <span className="groups-card-count numeric">{plural(total, 'student')}</span>
    </span>
    <span className="groups-card-approval">
      <span>{approved.toLocaleString()} of {total.toLocaleString()} approved</span>
      <span className="numeric">{percent}%</span>
    </span>
    <span className="groups-card-bar" aria-hidden="true">
      <span style={{ width: `${percent}%` }} />
    </span>
    <span className="groups-card-signals">
      <span>{plural(withIssues, 'student')} with open issues</span>
      <span>{plural(scheduledFollowUps, 'scheduled follow-up')}</span>
    </span>
    <span className="groups-card-open">Open group <ArrowUpRight aria-hidden="true" /></span>
  </a>
}

function GroupSection({ groups, title, id, query }: {
  groups: Group[]
  title: string
  id: string
  query: string
}) {
  return <section className="panel planning-panel" aria-labelledby={id}>
    <div className="section-heading">
      <h2 id={id}>{title}</h2>
      <p className="meta">{plural(groups.length, 'group')}</p>
    </div>
    {groups.length ? <div className="groups-grid">
      {groups.map(group => <GroupCard group={group} key={group.key} />)}
    </div> : <p className="groups-empty">
      {query.trim() ? `No ${title.toLowerCase()} match “${query.trim()}”.` : `No ${title.toLowerCase()} in this cohort.`}
    </p>}
  </section>
}

export function Groups({ api, rows, selectedId, onRefresh }: PlanningProps) {
  const [sort, setSort] = useState<Sort>('default')
  const [query, setQuery] = useState('')
  const [indexQuery, setIndexQuery] = useState('')
  const [indexSort, setIndexSort] = useState<IndexSort>('name')
  const [showAllFollowUps, setShowAllFollowUps] = useState(false)
  const [checked, setChecked] = useState<ReadonlySet<string>>(() => new Set())
  const [bulk, setBulk] = useState(emptySchedule)
  const [bulkBusy, setBulkBusy] = useState(false)
  const [schedulerOpen, setSchedulerOpen] = useState(false)
  const [bulkMessage, setBulkMessage] = useState<Message | null>(null)
  const studentsHeading = useRef<HTMLHeadingElement>(null)
  const schedulerButton = useRef<HTMLButtonElement>(null)
  const schedulerError = useRef<HTMLParagraphElement>(null)

  const { gradeGroups, institutionGroups, all } = deriveGroups(rows)
  const key = decodeKey(selectedId)
  const group = all.find(item => item.key === key)

  useEffect(() => {
    setChecked(new Set())
    setSchedulerOpen(false)
    setBulk(emptySchedule)
    setBulkMessage(null)
    setShowAllFollowUps(false)
  }, [key])

  useEffect(() => {
    if (schedulerOpen && bulkMessage?.tone === 'error') schedulerError.current?.focus()
  }, [schedulerOpen, bulkMessage])

  function toggleSelected(ids: string[], selected: boolean) {
    if (bulkBusy) return
    setBulkMessage(null)
    setChecked(previous => {
      const next = new Set(previous)
      for (const id of ids) {
        if (selected) next.add(id)
        else next.delete(id)
      }
      return next
    })
  }

  async function scheduleSelected(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const dueAt = fromInputValue(bulk.due)
    const targets = group ? group.rows.filter(row => checked.has(row.case_id)) : []
    if (bulkBusy) return
    if (!targets.length) {
      setBulkMessage({ tone: 'error', text: 'Select at least one case.' })
      return
    }
    if (!dueAt || Date.parse(dueAt) <= Date.now()) {
      setBulkMessage({ tone: 'error', text: 'Choose a date and time in the future.' })
      return
    }
    setBulkBusy(true)
    setBulkMessage(null)
    const replaceExisting = new FormData(event.currentTarget).get('existing') === 'replace'
    const { succeeded, skipped, failed } = await saveSelectedFollowUps(api, targets, {
      kind: bulk.kind, due_at: dueAt, note: bulk.note.trim() || null,
    }, replaceExisting)
    const parts = [`Scheduled ${bulk.kind === 'snooze' ? 'snoozes' : 'reminders'} for ${succeeded.length} of ${targets.length} selected cases.`]
    if (skipped.length) parts.push(`Kept ${plural(skipped.length, 'existing follow-up')}.`)
    if (failed.length) {
      parts.push(`Failed: ${failed.map(item => `${caseName(item.row)} (${item.reason})`).join('; ')}.`)
    }
    setBulkMessage({ tone: failed.length ? 'error' : 'ok', text: parts.join(' ') })
    setChecked(new Set(failed.map(item => item.row.case_id)))
    if (succeeded.length || failed.length) onRefresh()
    setBulkBusy(false)
    if (!failed.length) {
      setBulk(emptySchedule)
      setSchedulerOpen(false)
    }
  }

  if (!key) {
    const groupedRows = uniqueStudents(rows.filter(row => row.grade_level?.trim() || row.institution_id?.trim()))
    const { approved, rosterOnly, openIssues, withIssues } = groupCounts(groupedRows)
    const noGrade = rows.filter(row => !row.grade_level?.trim()).length
    const noInstitution = rows.filter(row => !row.institution_id?.trim()).length
    const gradeResults = orderGroups(filterGroups(gradeGroups, indexQuery), indexSort)
    const institutionResults = orderGroups(filterGroups(institutionGroups, indexQuery), indexSort)

    return <>
      <header className="page-heading"><h1 className="page-title" tabIndex={-1}>Groups</h1></header>
      <PageNotices />
      <StatStrip label="Grouped cohort summary" items={[
        { label: 'Grouped students', value: groupedRows.length.toLocaleString() },
        { label: 'Approved', value: approved.toLocaleString() },
        { label: 'Roster only', value: rosterOnly.toLocaleString() },
        { label: 'With open issues', value: withIssues.toLocaleString(), detail: `${openIssues.toLocaleString()} total` },
      ]} />
      <p className="groups-note">
        A student can appear in both a grade group and an institution group.{' '}
        {plural(noGrade, 'student')} without a grade · {plural(noInstitution, 'student')} without an institution
      </p>
      <div className="planning-toolbar groups-toolbar">
        <label className="planning-field">Search groups
          <input type="search" value={indexQuery} placeholder="Search by group name"
            onChange={event => setIndexQuery(event.target.value)} />
        </label>
        <label className="planning-field">Sort by
          <select value={indexSort} onChange={event => setIndexSort(event.target.value as IndexSort)}>
            <option value="name">Name</option>
            <option value="count">Student count</option>
          </select>
        </label>
      </div>
      <div className="groups-index">
        <GroupSection groups={gradeResults} title="Grade groups" id="planning-grades" query={indexQuery} />
        <GroupSection groups={institutionResults} title="Institution groups" id="planning-institutions" query={indexQuery} />
      </div>
    </>
  }

  if (!group) return <>
    <header className="page-heading"><h1 className="page-title" tabIndex={-1}>Group</h1></header>
    <PageNotices />
    <section className="panel planning-panel"><p className="planning-empty">This group is not in the current cohort.</p></section>
    <a className="back-link" href="#/groups">All groups</a>
  </>

  const members = group.rows
  const total = members.length
  const { approved, rosterOnly, withIssues } = groupCounts(members)
  const visible = sortByAct(searchCases(members, query), sort)
  const selected = members.filter(row => checked.has(row.case_id))
  const selectedCount = selected.length
  const hiddenSelected = selectedCount - visible.filter(row => checked.has(row.case_id)).length
  const upcoming = members.flatMap(row => {
    const followUp = followUpOf(row)
    return followUp && Number.isFinite(Date.parse(followUp.due_at)) ? [{ row, followUp }] : []
  }).sort((left, right) => left.followUp.due_at.localeCompare(right.followUp.due_at))
  const nextFollowUps = upcoming.slice(0, showAllFollowUps ? upcoming.length : 3)

  return <>
    <header className="page-heading groups-detail-heading">
      <h1 className="page-title" tabIndex={-1}>{group.label}</h1>
      <a className="back-link" href="#/groups">All groups</a>
    </header>
    <PageNotices />

    <p className="groups-note" aria-label="Group summary">
      {plural(total, 'student')} · {approved} approved · {rosterOnly} roster only · {withIssues} with open issues
    </p>

    <section className="panel planning-panel" aria-labelledby="planning-members">
      <div className="section-heading"><h2 id="planning-members" ref={studentsHeading} tabIndex={-1}>Students</h2>
        {query.trim() && <p className="meta">{plural(visible.length, 'student')} shown</p>}
      </div>
      <div className="planning-toolbar groups-toolbar">
        <label className="planning-field">Search in group
          <input type="search" value={query} placeholder="Search students"
            onChange={event => setQuery(event.target.value)} />
        </label>
        <label className="planning-field">Sort by ACT
          <select value={sort} onChange={event => setSort(event.target.value as Sort)}>
            <option value="default">Roster order</option>
            <option value="desc">Highest ACT first</option>
            <option value="asc">Lowest ACT first</option>
          </select>
        </label>
      </div>
      <Dialog open={schedulerOpen && selectedCount > 0} onOpenChange={open => { if (!open && !bulkBusy) setSchedulerOpen(false) }}>
        <DialogContent className="groups-scheduler" showCloseButton={false}
          onPointerDownOutside={event => event.preventDefault()}
          onEscapeKeyDown={event => { if (bulkBusy) event.preventDefault() }}
          onCloseAutoFocus={event => {
            event.preventDefault()
            const target = schedulerButton.current ?? studentsHeading.current
            target?.focus()
          }}>
          <header className="groups-scheduler-heading">
            <DialogTitle>Schedule follow-ups</DialogTitle>
            <DialogDescription>{plural(selectedCount, 'student')} selected
              {hiddenSelected > 0 && ` · ${hiddenSelected} hidden by search`}.</DialogDescription>
          </header>
          <form className="groups-scheduler-form" onSubmit={event => void scheduleSelected(event)} aria-busy={bulkBusy}>
            <div className="groups-scheduler-fields">
              <div className="groups-scheduler-grid">
                <label className="planning-field">Follow-up type
                  <select value={bulk.kind} disabled={bulkBusy}
                    onChange={event => setBulk(current => ({ ...current, kind: event.target.value as 'snooze' | 'reminder' }))}>
                    <option value="reminder">Reminder</option>
                    <option value="snooze">Snooze</option>
                  </select>
                </label>
                <label className="planning-field">Due date and time
                  <input type="datetime-local" value={bulk.due} required disabled={bulkBusy}
                    onChange={event => setBulk(current => ({ ...current, due: event.target.value }))} />
                </label>
                <label className="planning-field planning-field-full">Note (optional)
                  <textarea className="planning-note" value={bulk.note} maxLength={500} disabled={bulkBusy}
                    onChange={event => setBulk(current => ({ ...current, note: event.target.value }))} />
                </label>
              </div>
              <BulkFollowUpPolicy rows={selected} busy={bulkBusy} />
              {bulkMessage?.tone === 'error' && <p className="planning-result" data-tone="error" role="alert"
                ref={schedulerError} tabIndex={-1}>{bulkMessage.text}</p>}
            </div>
            <div className="groups-scheduler-actions">
              <Button type="button" variant="outline" disabled={bulkBusy} onClick={() => setSchedulerOpen(false)}>Cancel</Button>
              <Button type="submit" disabled={bulkBusy}>{bulkBusy ? 'Scheduling…' : 'Schedule selected'}</Button>
            </div>
          </form>
        </DialogContent>
      </Dialog>
      {!schedulerOpen && bulkMessage && <p className="planning-result" data-tone={bulkMessage.tone}
        role={bulkMessage.tone === 'error' ? 'alert' : 'status'}>{bulkMessage.text}</p>}
      <QueueLedger lanes={lanesFor(visible)} caption="Students in this group by workflow lane" laneHeadingLevel={3}
        selection={{ ids: checked, onToggle: toggleSelected }}
        empty={query ? `No students match “${query}” in this group.` : 'No students in this group.'} />
      {selectedCount > 0 && <div className="groups-ledger-meta">
        <p role="status">
          <strong>{selectedCount.toLocaleString()} selected</strong>
          {hiddenSelected > 0 && <span>{hiddenSelected.toLocaleString()} hidden by search</span>}
        </p>
        <Button type="button" ref={schedulerButton} size="sm" aria-haspopup="dialog" onClick={() => {
          setBulkMessage(null)
          setSchedulerOpen(true)
        }}>Schedule follow-ups</Button>
        <Button type="button" variant="ghost" size="sm" disabled={bulkBusy}
          onClick={() => {
            setChecked(new Set())
            setBulkMessage(null)
            studentsHeading.current?.focus()
          }}>Clear selection</Button>
      </div>}
    </section>

    <section className="panel planning-panel" aria-labelledby="planning-upcoming">
      <div className="section-heading"><h2 id="planning-upcoming">Follow-ups in this group</h2>
        {upcoming.length > 3 ? <Button type="button" variant="ghost" size="sm"
          onClick={() => setShowAllFollowUps(value => !value)}>
          {showAllFollowUps ? 'Show fewer' : `Show all ${upcoming.length}`}
        </Button> : <p className="meta">{plural(upcoming.length, 'follow-up')}</p>}
      </div>
      {nextFollowUps.length ? <ul className="groups-upcoming-list">
        {nextFollowUps.map(({ row, followUp }) => <li key={row.case_id}>
          <a className="student-link" href={caseHref(row.case_id)}>{caseName(row)}</a>
          <span className="meta">
            {followUpLabel[followUp.kind]} <time dateTime={followUp.due_at}>{formatDue(followUp.due_at)}</time>
            {isPastDue(followUp.due_at) ? ' · Past due' : ''}
          </span>
          {followUp.note && <span className="meta groups-upcoming-note">{followUp.note}</span>}
        </li>)}
      </ul> : <p className="groups-empty">
        No follow-ups are scheduled in this group. Select students above to schedule one.
      </p>}
    </section>
  </>
}
