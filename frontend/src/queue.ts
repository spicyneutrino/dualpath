import type { QueueLane, QueueRow, QueueTone } from './components/QueueLedger'
import { caseHref, caseName, gradeLabel, type CaseRow } from './model'

export type LaneId = 'attention' | 'notMet' | 'inReview' | 'ready' | 'pending' | 'approved' | 'snoozed' | 'missing'

// Display order: work-bearing lanes first, "Missing packet" last. Shared by the Queue, Groups and the case rail.
export const LANES: readonly { id: LaneId; label: string; tone: QueueTone; note?: string }[] = [
  { id: 'attention', label: 'Needs review', tone: 'review' },
  { id: 'notMet', label: 'Requirements not met', tone: 'bad' },
  { id: 'inReview', label: 'In review', tone: 'review' },
  { id: 'ready', label: 'Ready to review', tone: 'ok' },
  { id: 'pending', label: 'Processing and uploads', tone: 'neutral' },
  { id: 'approved', label: 'Approved', tone: 'ok' },
  { id: 'snoozed', label: 'Snoozed', tone: 'neutral' },
  { id: 'missing', label: 'Missing packet', tone: 'miss', note: 'No packet attached yet' },
]


// Lanes where the counselor has work to do. Used for the header count.
export const workLanes: ReadonlySet<LaneId> = new Set(['attention', 'notMet', 'inReview', 'ready'])

export interface Classified { lane: LaneId; reason?: string; action?: string }

const issueText = (count: number) => `${count} open ${count === 1 ? 'issue' : 'issues'}`

export function classify(row: CaseRow): Classified {
  const rules = row.program_rules ?? []
  const failed = rules.find(rule => rule.outcome === 'not_met')
  const unsure = rules.find(rule => rule.outcome === 'unknown' || rule.outcome === 'needs_review')
  const issues = row.open_issue_count
  const snooze = row.follow_up?.kind === 'snooze' && Date.parse(row.follow_up.due_at) > Date.now() ? row.follow_up : null
  const why = failed?.title ?? unsure?.title ?? (issues ? issueText(issues) : undefined)
  if (snooze) return { lane: 'snoozed', reason: `Until ${new Date(snooze.due_at).toLocaleDateString()}` }
  if (row.status === 'approved') return { lane: 'approved' }
  if (row.status === 'roster_only') return { lane: 'missing', action: 'Attach packet' }
  if (row.status === 'failed') return { lane: 'attention', action: 'Retry processing' }
  if (row.status === 'processing' || row.status === 'uploaded') return { lane: 'pending' }
  const blockers = row.blocking_issue_count ?? 0
  if (blockers > 0) return {
    lane: row.status === 'in_review' ? 'inReview' : 'attention',
    reason: `${blockers} approval ${blockers === 1 ? 'blocker' : 'blockers'}`,
    action: 'Review blockers',
  }
  if (row.status === 'in_review') return { lane: 'inReview', reason: why }
  if (failed) return { lane: 'notMet', reason: failed.title, action: 'Review rules' }
  if (unsure) return { lane: 'attention', reason: unsure.title, action: 'Review rules' }
  if (issues) return { lane: 'attention', reason: issueText(issues), action: 'Review issues' }
  if (!rules.length) return { lane: 'attention', reason: 'Requirements not assessed yet', action: 'Review rules' }
  return { lane: 'ready', reason: 'Review the record and its requirements', action: 'Review case' }
}

// Only statuses the lane label does not already say.
const statusNote: Partial<Record<CaseRow['status'], { text: string; tone?: QueueTone }>> = {
  failed: { text: 'Processing failed', tone: 'bad' },
  uploaded: { text: 'Uploaded' },
  processing: { text: 'Processing' },
}

export function laneCounts(rows: readonly CaseRow[]): Record<LaneId, number> {
  const counts = Object.fromEntries(LANES.map(lane => [lane.id, 0])) as Record<LaneId, number>
  for (const row of rows) counts[classify(row).lane]++
  return counts
}

export function lanesFor(rows: CaseRow[]): QueueLane[] {
  const lanes = new Map<LaneId, QueueRow[]>(LANES.map(lane => [lane.id, []]))
  for (const row of rows) {
    const { lane, reason, action } = classify(row)
    const rules = row.program_rules ?? []
    const met = rules.filter(rule => rule.outcome === 'met').length
    const note = statusNote[row.status]
    lanes.get(lane)!.push({
      id: row.case_id, label: caseName(row), href: caseHref(row.case_id),
      detail: [row.grade_level && gradeLabel(row.grade_level), row.unweighted_gpa && `GPA ${row.unweighted_gpa}`,
        row.act_composite && `ACT ${row.act_composite}`].filter(Boolean).join(' · '),
      status: note?.text, statusTone: note?.tone, reason, action,
      actionHref: action === 'Review blockers' ? `${caseHref(row.case_id)}/blockers` : undefined,
      rules: rules.length && ['attention', 'notMet', 'inReview', 'ready'].includes(lane)
        ? `${met} of ${rules.length} requirements met` : undefined,
    })
  }
  return LANES.flatMap(({ id, label, tone, note }) => lanes.get(id)!.length
    ? [{ id, label, tone, note, rows: lanes.get(id)! }] : [])
}
