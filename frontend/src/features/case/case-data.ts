import type { CaseStatus, FollowUp } from '../../model'

export type Evidence = {
  document_id?: string
  page: number | null
  bbox?: [number, number, number, number] | null
  snippet?: string | null
  method?: string
}

export type FieldState = 'present' | 'missing' | 'redacted' | 'unreadable' | 'conflicting' | 'not_applicable'

export type Reading = {
  path: string
  raw: string | null
  state: FieldState
  evidence: Evidence[]
  candidates: { raw: string | null; state: FieldState; evidence: Evidence | null }[]
  needs_review: boolean
  corrected: boolean
  original_raw: string | null
}

export type SourceDocument = {
  id: string; filename: string; sha256: string; label: string; pages: number[]
  previous_ids?: string[]
  page_classes?: { page: number; labeled_by_reviewer?: boolean }[]
}
export type SourcePage = { number: number; document: SourceDocument }
export type Citation = { evidence: Evidence; page: SourcePage; label: string; readingPath?: string }

export type ReviewIssue = {
  index: number
  kind: string
  severity: 'info' | 'warning' | 'blocking'
  path: string | null
  message: string
  evidence: Evidence[]
  requires_recovery?: boolean
}

export type Outcome = 'met' | 'not_met' | 'unknown' | 'needs_review'
export type Eligibility = 'eligible' | 'not_eligible' | 'needs_verification'

export type Rule = {
  rule_id: string
  title: string
  outcome: Outcome
  reason: string
  inputs: string[]
  source: string
}

export type AuditEvent = {
  ts: string
  actor: string
  kind: string
  path: string | null
  old: string | null
  new: string | null
  reason: string | null
  evidence: Evidence[]
  detail: Record<string, unknown>
}

export const participationStatuses = ['applied', 'eligible', 'enrolled', 'in_progress', 'completed', 'credit_confirmed'] as const
type ParticipationStatus = typeof participationStatuses[number]

type Participation = {
  course_id: string
  title: string | null
  partner_course_id: string | null
  term: string | null
  status: ParticipationStatus
  evidence: Evidence[]
}

export type CaseDetail = {
  case_id: string
  status: CaseStatus
  extraction_mode: 'fixture' | 'real' | 'unknown'
  dev_auth_insecure: boolean
  school_id: string | null
  cohort_id: string | null
  institution_id: string | null
  program_id: string | null
  rule_version: string | null
  rule_version_stale?: boolean
  processing_retry_available?: boolean
  dual_credit_participating: boolean
  has_packet: boolean
  roster_id: string | null
  identity_links: { linked_key: string; source_kind: string; actor?: string; reason?: string }[]
  student: Record<string, Reading>
  documents: SourceDocument[]
  values: Record<string, Reading>
  open_issues: ReviewIssue[]
  rules: Rule[]
  rules_source_name: string | null
  participations: Participation[]
  follow_up?: FollowUp | null
  audit: AuditEvent[]
}

export type CourseRequirement = {
  id: string
  title: string
  category: 'program' | 'placement' | 'prerequisite'
  outcome: Outcome
  reason: string
  evidence: { label: string; value: string }[]
  inputs: string[]
  source: string
  provisional: boolean
  assumption: string | null
}

export type Course = {
  code: string
  title: string
  program_type: 'academic' | 'cte'
  status: Eligibility
  offered: boolean
  sections: { crn: string; delivery: string }[]
  provisional: boolean
  assumption: string | null
  crosswalk: {
    msis_code: string | null
    state_name: string
    basis: string
    school_names: string[]
    provisional_aliases: { name: string; assumption: string }[]
  }[]
  history: { path: string; term: string; name: string; final: string | null; matched_as: string }[]
  requirements: CourseRequirement[]
}

export type TermOption = { id: string; label: string }
export type Program = { program_type: Course['program_type']; status: Eligibility; requirements: CourseRequirement[] }

export type CoursesResult =
  | { configured: false; reason: string }
  | {
      configured: true
      term: TermOption
      terms: TermOption[]
      versions: Record<string, string>
      notice: string
      programs: Program[]
      courses: Course[]
    }

export type CourseState =
  | { kind: 'loading' }
  | { kind: 'error'; message: string }
  | { kind: 'loaded'; result: CoursesResult }

export function title(value: string) {
  const text = value.replace(/[_-]+/g, ' ')
  return text.charAt(0).toUpperCase() + text.slice(1)
}

export const errorText = (error: unknown) => error instanceof Error ? error.message : 'The request failed.'

export function currentPages(detail: CaseDetail): SourcePage[] {
  const sha = detail.audit.findLast(event => event.kind === 'upload')?.detail.sha256
  if (typeof sha !== 'string' || !sha) return []
  return detail.documents
    .filter(document => document.sha256 === sha)
    .flatMap(document => document.pages.map(number => ({ number, document })))
    .sort((a, b) => a.number - b.number)
}

export function locateCitation(pages: SourcePage[], evidence: Evidence | null | undefined) {
  if (!evidence?.document_id) return undefined
  const { document_id: id, page: number } = evidence
  return pages.find(page => (number == null || page.number === number) && page.document.id === id)
    ?? pages.find(page => (number == null || page.number === number) && page.document.previous_ids?.includes(id))
}

export function fieldTitle(path: string) {
  const test = /^tests\[([^\]@]+)(?:@[^\]]+)?\]\.(?:scores\.)?(.+)$/.exec(path)
  if (test) return `${test[1].toUpperCase()} ${title(test[2])}`
  const course = /^terms\[[^\]]+\]\.courses\[([^\]]+)\]\.(.+)$/.exec(path)
  if (course) return `${title(course[1])} · ${title(course[2])}`
  const term = /^terms\[([^\]]+)\]\.(.+)$/.exec(path)
  if (term) return `${title(term[2])} · ${term[1]}`
  return title(path.split('.').at(-1) ?? path).replace(/\b(?:id|gpa|ssn|zip|crn|cte)\b/gi, abbreviation => abbreviation.toUpperCase())
}

const pathPattern = /fields\.\w+(?:\.\w+)*|tests\[[^\]]+\]\.\w+(?:\.\w+)*|terms\[[^\]]+\]\.courses\[[^\]]+\]\.\w+|terms\[[^\]]+\]\.\w+/g
const codePrefix = /^[a-z]+(?:_[a-z]+)+: /

export const plainPaths = (text: string) => text.replace(pathPattern, fieldTitle)

export function issueMessage(issue: ReviewIssue) {
  if (issue.message.startsWith('Extraction failed')) return 'The packet could not be read.'
  return plainPaths(issue.message.replace(codePrefix, ''))
}

export type BlockerGroup = { key: string; label: string; names: string[]; issues: ReviewIssue[]; blocking: number }

const missingPage = /^Page (\d+) could not be classified/

function groupOf(issue: ReviewIssue): [string, string, string?] {
  const name = issue.path ? fieldTitle(issue.path) : undefined
  switch (issue.kind) {
    case 'missing': return ['missing', 'Missing from extracted values', name]
    case 'missing_document': return ['missing_document', 'Required documents missing']
    case 'unreadable': return issue.path ? ['unreadable', 'Could not be read', name] : ['extraction', 'The packet could not be read']
    case 'redacted': return ['redacted', 'Redacted in the packet', name]
    case 'conflict': return ['conflict', 'Values that disagree', name]
    case 'unknown_page': return ['pages', 'Pages that could not be classified', missingPage.exec(issue.message)?.[1]
      ? `Page ${missingPage.exec(issue.message)?.[1]}` : undefined]
    case 'ambiguous_match': return ['match', 'Roster match needs a decision']
    case 'validation': return ['checks', 'Packet consistency checks', name]
    case 'rule_unknown': return ['rules', 'Rules that could not be assessed']
    default: return [issue.kind, title(issue.kind), name]
  }
}

export function blockerGroups(issues: ReviewIssue[]): BlockerGroup[] {
  const groups = new Map<string, BlockerGroup>()
  for (const issue of issues) {
    if (issue.severity === 'info') continue
    const [key, label, name] = groupOf(issue)
    const group = groups.get(key) ?? { key, label, names: [], issues: [], blocking: 0 }
    groups.set(key, group)
    group.issues.push(issue)
    if (issue.severity === 'blocking') group.blocking++
    if (name && !group.names.includes(name)) group.names.push(name)
  }
  return [...groups.values()].sort((a, b) => b.blocking - a.blocking)
}

export function weightedGpaNote({ values, rules }: CaseDetail) {
  const path = 'fields.transcript.cumulative_gpa'
  const weighted = values['fields.transcript.weighted_gpa']
  const cumulative = values[path]
  if (weighted?.state !== 'present' || !weighted.raw || (cumulative?.state === 'present' && cumulative.raw) ||
    !rules.some(rule => rule.outcome === 'unknown' && rule.inputs.includes(path))) return undefined
  const source = weighted.evidence.some(evidence => evidence.method === 'roster') ? 'The roster GPA' : 'The available GPA'
  return `${source} (${weighted.raw}) is weighted. The cumulative GPA needed to assess this requirement is missing.`
}

export const readingEvidence = (reading: Reading) => [
  ...reading.evidence,
  ...reading.candidates.flatMap(candidate => candidate.evidence ? [candidate.evidence] : []),
]

export const needsAttention = (reading: Reading) => reading.needs_review ||
  ['missing', 'redacted', 'unreadable', 'conflicting'].includes(reading.state)

export function reviewFieldCount(total: number, attention: number) {
  const fields = `${total} ${total === 1 ? 'field' : 'fields'}`
  return attention ? `${fields} · ${attention} ${attention === 1 ? 'needs' : 'need'} attention` : fields
}

export function reviewReadings(detail: CaseDetail) {
  const readings = new Map(Object.entries(detail.values))
  for (const issue of detail.open_issues) {
    if (issue.path && !readings.has(issue.path) &&
      (issue.kind === 'missing' || issue.kind === 'redacted' || issue.kind === 'unreadable')) {
      readings.set(issue.path, {
        path: issue.path, raw: null, state: issue.kind, evidence: issue.evidence, candidates: [],
        needs_review: true, corrected: false, original_raw: null,
      })
    }
  }
  return [...readings.values()]
}

export function caseNameFromDetail(detail: CaseDetail) {
  const name = [detail.student.first_name?.raw, detail.student.last_name?.raw].filter(Boolean).join(' ')
  return name || detail.student.name?.raw
}
