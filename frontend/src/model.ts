export type ImportReceipt = {
  import_id: string
  ts: string
  actor: string
  filename: string
  sha256?: string
  kind: string
  row_count: number
  students_created: number
  students_updated: number
  students_with_conflicts?: number
  students_skipped_approved?: number
  students_skipped_merged?: number
  ambiguous_count: number
  pending_match_count?: number | null
  unmapped_headers: string[]
}

export type Cohort = {
  id: string
  school_id: string
  school_name: string
  academic_year: string
  partner_institution_id: string | null
  program_id: string | null
  imports: ImportReceipt[]
  student_count: number
  participating_count: number
  packet_count: number
  open_blocking_count: number
}

export type CaseStatus = 'roster_only' | 'uploaded' | 'processing' | 'processed' | 'failed' | 'in_review' | 'approved'
export type FollowUp = { kind: 'snooze' | 'reminder'; due_at: string; note?: string | null }
export type ProgramRule = { title: string; outcome: 'met' | 'not_met' | 'unknown' | 'needs_review' }

export type CaseListEntry = {
  id: string
  cohort_id: string | null
  status: CaseStatus
  roster_id: string | null
  filename: string
  open_issue_count: number
  blocking_issue_count?: number
  follow_up?: FollowUp | null
}

export type CaseRow = {
  case_id: string
  student_name?: string | null
  filename: string
  roster_id: string | null
  student_id?: string | null
  local_student_id?: string | null
  act_id?: string | null
  grade_level?: string | null
  weighted_gpa?: string | null
  unweighted_gpa?: string | null
  act_composite?: string | null
  status: CaseStatus
  institution_id?: string | null
  has_packet?: boolean
  roster_linked?: boolean
  dual_credit_participating?: boolean
  blocking_issue_count?: number
  program_rules?: ProgramRule[]
  open_issue_count: number
  follow_up?: FollowUp | null
}

export function caseName(row: CaseRow) {
  const name = row.student_name?.trim()
  if (name && !/^[a-f0-9]{32}$/i.test(name)) return name
  if (row.filename?.trim()) return row.filename.trim()
  if (row.roster_id && !/^[a-f0-9]{32}$/i.test(row.roster_id)) return row.roster_id
  return (row.has_packet ?? row.status !== 'roster_only') ? 'Unmatched packet' : 'Unnamed student'
}
export const caseHref = (id: string) => `#/case/${encodeURIComponent(id)}`
export function gradeKey(value?: string | null) {
  return value?.trim().replace(/^grade\s+/i, '').toLowerCase() ?? ''
}

export function gradeLabel(value?: string | null) {
  const grade = value?.trim().replace(/^grade\s+/i, '')
  return grade ? `Grade ${grade}` : 'Not recorded'
}

export const statusLabel: Record<CaseStatus, string> = {
  roster_only: 'Roster only',
  uploaded: 'Uploaded',
  processing: 'Processing',
  processed: 'Processed',
  failed: 'Processing failed',
  in_review: 'In review',
  approved: 'Approved',
}

export function searchCases(rows: CaseRow[], query: string) {
  const term = query.trim().toLowerCase()
  return term ? rows.filter(row => (
    [caseName(row), row.student_id, row.roster_id, row.local_student_id, row.act_id]
      .some(value => value?.toLowerCase().includes(term))
  )) : rows
}
