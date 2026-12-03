import { casePath, type Api } from '../../api'
import type { CaseRow, FollowUp } from '../../model'

export type { FollowUp } from '../../model'

export const followUpLabel: Record<FollowUp['kind'], string> = {
  snooze: 'Snoozed until',
  reminder: 'Reminder on',
}

export function followUpOf(row: CaseRow): FollowUp | null {
  const value = (row as { follow_up?: unknown }).follow_up
  if (!value || typeof value !== 'object') return null
  const candidate = value as Partial<FollowUp>
  if (candidate.kind !== 'snooze' && candidate.kind !== 'reminder') return null
  if (typeof candidate.due_at !== 'string') return null
  return { kind: candidate.kind, due_at: candidate.due_at, note: candidate.note ?? null }
}

export type FollowUpBucketKey = 'past_due' | 'today' | 'next_7_days' | 'later'
export type ScheduledFollowUp = { row: CaseRow; followUp: FollowUp }
export type FollowUpBuckets = Record<FollowUpBucketKey, ScheduledFollowUp[]>

function startOfLocalDay(date: Date) {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate())
}

function addLocalDays(date: Date, days: number) {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate() + days)
}

function dueTime(value: string) {
  const time = Date.parse(value)
  return Number.isFinite(time) ? time : Number.POSITIVE_INFINITY
}

export function bucketFollowUps(rows: readonly CaseRow[], now = new Date()): FollowUpBuckets {
  const today = startOfLocalDay(now)
  const tomorrow = addLocalDays(today, 1)
  const later = addLocalDays(today, 8)
  const buckets: FollowUpBuckets = { past_due: [], today: [], next_7_days: [], later: [] }

  for (const row of rows) {
    const followUp = followUpOf(row)
    if (!followUp) continue
    const due = Date.parse(followUp.due_at)
    const bucket = !Number.isFinite(due) || due >= later.getTime() ? 'later'
      : due < now.getTime() ? 'past_due'
      : due < tomorrow.getTime() ? 'today'
      : 'next_7_days'
    buckets[bucket].push({ row, followUp })
  }

  for (const items of Object.values(buckets)) {
    items.sort((left, right) => {
      const leftDue = dueTime(left.followUp.due_at)
      const rightDue = dueTime(right.followUp.due_at)
      if (leftDue !== rightDue) return leftDue < rightDue ? -1 : 1
      return left.row.case_id < right.row.case_id ? -1 : left.row.case_id > right.row.case_id ? 1 : 0
    })
  }
  return buckets
}

export function relativeDueLabel(value: string, now = new Date()) {
  const due = new Date(value)
  if (Number.isNaN(due.getTime())) return ''
  const days = Math.round((startOfLocalDay(due).getTime() - startOfLocalDay(now).getTime()) / 86_400_000)
  if (days === 0) return due.getTime() < now.getTime() ? 'Earlier today' : 'Today'
  if (days === 1) return 'Tomorrow'
  if (days < 0) return `${-days} day${-days === 1 ? '' : 's'} overdue`
  return `In ${days} days`
}

export async function saveFollowUp(api: Api, caseId: string, value: FollowUp, expected?: FollowUp | null) {
  const due = Date.parse(value.due_at)
  if (!Number.isFinite(due) || due <= Date.now()) throw new Error('Choose a date and time in the future.')
  return api.response(`${casePath(caseId)}/follow-up`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ kind: value.kind, due_at: value.due_at, note: value.note ?? null, expected_follow_up: expected }),
  })
}

export async function scheduleSelected(api: Api, rows: CaseRow[], value: FollowUp, replaceExisting = false) {
  const succeeded: CaseRow[] = []
  const skipped: CaseRow[] = []
  const failed: { row: CaseRow; reason: string }[] = []
  const targets = rows.flatMap(row => {
    const existing = followUpOf(row)
    if (existing && !replaceExisting) {
      skipped.push(row)
      return []
    }
    return [{ row, existing }]
  })
  for (let start = 0; start < targets.length; start += 8) {
    const batch = targets.slice(start, start + 8)
    const outcomes = await Promise.allSettled(batch.map(({ row, existing }) =>
      saveFollowUp(api, row.case_id, { ...value, note: value.note ?? existing?.note }, existing)))
    outcomes.forEach((outcome, index) => {
      const { row } = batch[index]
      if (outcome.status === 'fulfilled') succeeded.push(row)
      else failed.push({ row, reason: outcome.reason instanceof Error ? outcome.reason.message : 'Scheduling failed.' })
    })
  }
  return { succeeded, skipped, failed }
}

export function clearFollowUp(api: Api, caseId: string, value: FollowUp) {
  return api.response(`${casePath(caseId)}/follow-up`, {
    method: 'DELETE',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ follow_up: value }),
  })
}

const dateTime = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' })

export function formatDue(value: string) {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : dateTime.format(date)
}

export function isPastDue(value: string) {
  const time = new Date(value).getTime()
  return Number.isFinite(time) && time < Date.now()
}

export function toInputValue(value: string) {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  const pad = (part: number) => String(part).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`
}

export function fromInputValue(value: string) {
  if (!value) return null
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? null : date.toISOString()
}
