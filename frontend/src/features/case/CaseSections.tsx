import { useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { ChevronDown, CircleCheck, CircleHelp, CircleMinus, CircleX, FileQuestion, TriangleAlert, X } from 'lucide-react'
import { EvidenceRefs, jumpWithinCase, type OpenCitation } from './CaseEvidence'
import {
  fieldTitle, locateCitation, plainPaths, readingEvidence, title,
  type AuditEvent, type CaseDetail, type Citation, type Course, type CourseRequirement,
  type CourseState, type CoursesResult, type SourcePage, type TermOption,
} from './case-data'

type Tone = 'ok' | 'bad' | 'review' | 'miss' | 'neutral'

const toneIcons = { ok: CircleCheck, bad: CircleX, review: TriangleAlert, miss: FileQuestion, neutral: CircleMinus }

const outcomeLabels = {
  met: ['Met', 'ok'], not_met: ['Not met', 'bad'], unknown: ['Unknown', 'miss'], needs_review: ['Needs review', 'review'],
} as const

const eligibilityLabels = {
  eligible: ['Eligible', 'ok'], not_eligible: ['Not eligible', 'bad'], needs_verification: ['Needs verification', 'review'],
} as const

const unassessed = ['Unassessed', 'miss'] as const

type Status = readonly [string, Tone]

export function CaseStatusMark({ status: [label, tone], badge = false }: { status: Status; badge?: boolean }) {
  const Icon = toneIcons[tone]
  return <span className="case-status-mark" data-tone={tone} data-badge={badge || undefined}>
    <Icon aria-hidden="true" />{label}
  </span>
}

export function CasePanel({ id, title: heading, meta, children, action }: {
  id: string; title: string; meta?: ReactNode; children: ReactNode; action?: ReactNode
}) {
  return <section className="case-panel" id={id} aria-labelledby={`${id}-title`}>
    <header className="case-panel-heading">
      <h2 tabIndex={-1} id={`${id}-title`}>{heading}</h2>{meta && <div className="case-meta-text">{meta}</div>}{action}
    </header>
    {children}
  </section>
}

export function primaryRequirement(course: Course): CourseRequirement | undefined {
  for (const outcome of ['not_met', 'needs_review', 'unknown'] as const) {
    const match = course.requirements.find(requirement => requirement.category !== 'program' && requirement.outcome === outcome)
      ?? course.requirements.find(requirement => requirement.outcome === outcome)
    if (match) return match
  }
  return course.requirements.find(requirement => requirement.category !== 'program')
    ?? course.requirements[0]
}

export function CaseStanding({ courses }: { courses: CourseState }) {
  const result = courses.kind === 'loaded' && courses.result.configured ? courses.result : null
  const standingFor = (type: 'academic' | 'cte'): Status => {
    const status = result?.programs.find(program => program.program_type === type)?.status
    return status ? eligibilityLabels[status] : unassessed
  }
  let courseStatus: Status = unassessed
  if (result?.courses.length) {
    if (result.courses.some(course => course.status === 'needs_verification')) courseStatus = eligibilityLabels.needs_verification
    else if (result.courses.some(course => course.status === 'not_eligible')) courseStatus = ['Some not eligible', 'bad']
    else courseStatus = eligibilityLabels.eligible
  }
  const items = [
    ['Academic', 'case-academic', standingFor('academic')],
    ['CTE', 'case-cte', standingFor('cte')],
    ['Courses', 'case-courses', courseStatus],
  ] as const
  return <><nav className="case-standing" aria-label="Case standing">
    {items.map(([label, id, status]) => {
      const destination = result?.programs.some(program => `case-${program.program_type}` === id) ? id
        : id === 'case-courses' ? id : 'case-programs'
      return <a key={id} href={`#${destination}`} onClick={event => jumpWithinCase(event, destination)}>
        <span>{label}</span><CaseStatusMark status={status} />
      </a>
    })}
  </nav>{result?.notice && <p className="case-meta-text">{result.notice}</p>}</>
}

type CitationProps = { pages: SourcePage[]; active: Citation | null; onOpen: OpenCitation }

function RequirementRefs({ requirement, values, ...refs }: CitationProps & {
  requirement: Pick<CourseRequirement, 'inputs' | 'title'>
  values: CaseDetail['values']
}) {
  const inputs = requirement.inputs.flatMap(path => values[path] ? readingEvidence(values[path]) : [])
  const valid = inputs.filter(item => locateCitation(refs.pages, item))
  const other = inputs.filter(item => item.page != null ? !locateCitation(refs.pages, item)
    : item.method === 'roster' || item.method === 'counselor')
  return <EvidenceRefs {...refs} label={requirement.title} evidence={[...valid, ...other]} />
}

function requirementReason(requirement: Pick<CourseRequirement, 'inputs' | 'reason'>) {
  const reason = plainPaths(requirement.inputs.reduce((text, path) => text.replaceAll(path, fieldTitle(path)), requirement.reason))
  return reason.replace(/^No (ACT|ACCUPLACER) attempt was found for (.+)$/i,
    (_, test: string, subject: string) => `${test.toUpperCase()} ${title(subject)} score not on file`)
}

function sharedReason<T extends Pick<CourseRequirement, 'inputs' | 'reason'>>(items: T[]) {
  const counts = new Map<string, number>()
  for (const item of items) counts.set(requirementReason(item), (counts.get(requirementReason(item)) ?? 0) + 1)
  const [text, count] = [...counts].sort((a, b) => b[1] - a[1])[0] ?? ['', 0]
  return count >= 3 || (count >= 2 && count === items.length) ? { text, count, total: items.length } : undefined
}

const sharedLine = (shared: { count: number; total: number }, noun: string) =>
  shared.count === shared.total ? `All ${shared.total} ${noun}` : `${shared.count} of ${shared.total} ${noun}`

function RequirementTable({ requirements, values, showReadings, ...refs }: CitationProps & {
  requirements: CourseRequirement[]
  values: CaseDetail['values']
  showReadings?: boolean
}) {
  const shared = showReadings ? undefined : sharedReason(requirements)
  const printed = (requirement: CourseRequirement) => !shared || requirementReason(requirement) !== shared.text
  return <>{shared && <p className="case-meta-text case-shared-reason">{sharedLine(shared, 'requirements')}: {shared.text}</p>}
    <table className={showReadings ? 'case-check-table case-comparison-table' : 'case-check-table'}>
    <thead><tr><th scope="col">Requirement</th>{showReadings && <th scope="col">On file</th>}<th scope="col">Result</th></tr></thead>
    <tbody>{requirements.map(requirement => <tr key={requirement.id}>
      <th scope="row"><span>{requirement.title}</span>
        {!showReadings && printed(requirement) && <p className="case-meta-text">{requirementReason(requirement)}</p>}
        {requirement.provisional && <p className="case-meta-text"><CaseStatusMark status={['Provisional', 'review']} /> {requirement.assumption}</p>}
      </th>
      {showReadings && <td>{requirement.evidence.length > 0 && <dl className="case-observations">
          {requirement.evidence.map((item, index) =>
            <div key={index}><dt>{item.label}</dt><dd>{item.value}</dd></div>)}
        </dl>}
        {(!requirement.evidence.length || requirement.outcome !== 'met') &&
          <p className="case-meta-text">{requirementReason(requirement)}</p>}
      </td>}
      <td><CaseStatusMark status={outcomeLabels[requirement.outcome]} />
        <div className="case-ref-list">{printed(requirement) && <RequirementRefs {...refs} values={values} requirement={requirement} />}</div>
      </td>
    </tr>)}</tbody>
  </table></>
}

function RuleVersions({ versions, term }: { versions: Record<string, string>; term?: TermOption }) {
  return <dl className="case-key-values">
    {term && <div><dt>Term</dt><dd>{term.label} · {term.id}</dd></div>}
    {Object.entries(versions).map(([label, version]) =>
      <div key={label}><dt>{title(label)}</dt><dd>{version}</dd></div>)}
  </dl>
}

function CourseDetails({ course, term, versions, values, ...refs }: CitationProps & {
  course: Course; term: TermOption; versions: Record<string, string>; values: CaseDetail['values']
}) {
  const primary = primaryRequirement(course)
  const requirements = course.requirements.filter(requirement => requirement.category !== 'program' || requirement === primary)
  const outcomes = Object.entries(outcomeLabels)
    .map(([outcome, [label, tone]]) => ({ outcome, label, tone, count: requirements.filter(item => item.outcome === outcome).length }))
    .filter(item => item.count > 0)
  return <div className="case-detail-body">
    <p><CaseStatusMark status={eligibilityLabels[course.status]} badge /></p>
    <div className="case-course-detail-section"><h3>Configuration and rules</h3>
      <RuleVersions versions={versions} term={term} />
    </div>
    {course.provisional && <p><CaseStatusMark status={['Provisional', 'review']} /> {course.assumption}</p>}
    {outcomes.length > 0 && <div className="case-inline-controls">
      <span className="case-meta-text">Requirement outcomes</span>
      {outcomes.map(({ outcome, label, tone, count }) =>
        <CaseStatusMark key={outcome} status={[`${count} ${label.toLowerCase()}`, tone]} badge />)}
    </div>}
    {requirements.length > 0 && <RequirementTable {...refs} requirements={requirements} values={values} showReadings />}
    {course.requirements.some(requirement => requirement.category === 'program' && requirement !== primary) &&
      <p className="case-meta-text">Shared requirements appear under Program requirements.</p>}
    <div className="case-course-detail-section"><h3>Sections</h3>
      {course.offered && course.sections.length ? <ul>{course.sections.map(section => <li key={section.crn}>
        CRN {section.crn} · {section.delivery}</li>)}</ul> : <p>{course.offered ? 'No sections listed' : 'Not offered this term'}</p>}
    </div>
    {course.history.length > 0 && <div className="case-course-detail-section"><h3>Matched course history</h3>
      <ul>{course.history.map(match => <li key={match.path}>
        {[match.name, match.term, match.final && `Final grade ${match.final}`, `Matched as ${match.matched_as}`].filter(Boolean).join(' · ')}
        <span className="case-ref-list"><EvidenceRefs {...refs} evidence={values[match.path]?.evidence ?? []} label={match.name} readingPath={match.path} /></span>
      </li>)}</ul>
    </div>}
    {course.crosswalk.length > 0 && <div className="case-course-detail-section"><h3>Course mappings</h3>
      <ul>{course.crosswalk.map((mapping, index) => <li key={index}>
        {[mapping.msis_code && `MSIS ${mapping.msis_code}`, mapping.state_name, title(mapping.basis),
          ...mapping.school_names].filter(Boolean).join(' · ')}
        {mapping.provisional_aliases.map(alias => <p key={alias.name}><CaseStatusMark status={['Provisional', 'review']} /> {alias.name} · {alias.assumption}</p>)}
      </li>)}</ul>
    </div>}
  </div>
}

export const courseId = (code: string) => `case-course-${encodeURIComponent(code)}`
type Placement = Extract<CoursesResult, { configured: true }>

function SourceList({ placement }: { placement: Placement }) {
  const sources = new Set([...placement.programs, ...placement.courses].flatMap(item =>
    item.requirements.map(requirement => requirement.source).filter(Boolean)))
  return <div className="case-detail-body">
    {placement.notice && <p>{placement.notice}</p>}
    {placement.programs.map(program => <section key={program.program_type}>
      <h3>{program.program_type === 'cte' ? 'CTE requirements' : 'Academic requirements'}</h3>
      <ul className="case-shared-requirements">{program.requirements.map(requirement =>
        <li key={requirement.id}>{requirement.title}
          {requirement.provisional && <p className="case-meta-text"><CaseStatusMark status={['Provisional', 'review']} /> {requirement.assumption}</p>}
        </li>)}</ul>
    </section>)}
    <RuleVersions versions={placement.versions} />
    {sources.size > 0 && <ul className="case-source-list">{Array.from(sources, source => {
      const link = /^(https?:\/\/[^\s,]+)(?:,\s*|\s+)?(.*)$/.exec(source)
      return <li key={source}>{link
        ? <a href={link[1]} target="_blank" rel="noreferrer">{link[2] || 'Published rule'}</a>
        : source}</li>
    })}</ul>}
  </div>
}

export function CaseCourses({ courses, term, terms, onTermChange, onRetry, values, ...refs }: CitationProps & {
  courses: CourseState
  term: string
  terms: TermOption[]
  onTermChange: (term: string) => void
  onRetry: () => void
  values: CaseDetail['values']
}) {
  const [inspection, setInspection] = useState<{ kind: 'course'; code: string } | { kind: 'sources' } | null>(null)
  const opener = useRef<HTMLButtonElement>(null)
  const dialog = useRef<HTMLDialogElement>(null)
  const queuedCitation = useRef<Citation>(null)
  const result = courses.kind === 'loaded' && courses.result.configured ? courses.result : null
  const focusedCourse = inspection?.kind === 'course' ? result?.courses.find(course => course.code === inspection.code) : undefined
  const sharedStatus = result?.courses.every(course => course.status === result.courses[0]?.status)
    ? result.courses[0]?.status : undefined
  const placements = result?.courses.flatMap(course => primaryRequirement(course) ?? []) ?? []
  const shared = sharedReason(placements)
  const sharedSource = shared && placements.find(requirement => requirementReason(requirement) === shared.text)
  useLayoutEffect(() => {
    if (inspection && result && dialog.current && !dialog.current.open) dialog.current.showModal()
  }, [inspection, result])
  const termLabel = result?.term.label
  const termControl = terms.length > 1 ? <label className="case-term">Term
    <select value={term || result?.term.id || terms[0]?.id} onChange={event => onTermChange(event.target.value)}>
      {terms.map(option => <option key={option.id} value={option.id}>{option.label}</option>)}
    </select>
  </label> : termLabel
  return <>
    <div className="case-placement-grid">
      <CasePanel id="case-courses" title="Course placement" meta={termControl}>
        {courses.kind === 'loading' && <p className="case-empty" role="status">Loading course eligibility…</p>}
        {courses.kind === 'error' && <div className="case-panel-body">
          <p role="alert">Course eligibility is unavailable. {courses.message}</p>
          <button type="button" className="case-button" onClick={onRetry}>Retry courses</button>
        </div>}
        {courses.kind === 'loaded' && !courses.result.configured && <p className="case-empty">{courses.result.reason}</p>}
        {result && shared && <p className="case-meta-text case-shared-reason">{sharedLine(shared, 'courses')}: {shared.text}
          {sharedSource && <span className="case-ref-list"><RequirementRefs {...refs} values={values} requirement={sharedSource} /></span>}</p>}
        {result && (result.courses.length ? <table className="case-check-table case-placement-table">
          <thead><tr><th scope="col">Course and offering</th>
            <th scope="col">{sharedStatus ? <CaseStatusMark status={eligibilityLabels[sharedStatus]} /> : 'Result and reason'}</th>
          </tr></thead>
          <tbody>{result.courses.map(course => {
            const requirement = primaryRequirement(course)
            const own = requirement && !(shared && requirementReason(requirement) === shared.text)
            return <tr key={course.code} id={courseId(course.code)}
              data-current={Boolean(refs.active && requirement?.title === refs.active.label) || undefined}>
              <th scope="row"><button type="button" className="case-course-open"
                aria-label={`Course details for ${course.code} ${course.title}`}
                onClick={event => { opener.current = event.currentTarget; setInspection({ kind: 'course', code: course.code }) }}>
                <span><span className="case-mono">{course.code}</span> {course.title}
                  <span className="case-meta-text case-offering">{course.offered
                    ? [...new Set(course.sections.map(section => section.delivery))].join(' · ')
                    : 'Not offered this term'}</span>
                </span><CircleHelp aria-hidden="true" />
              </button>
              </th>
              <td>{!sharedStatus && <CaseStatusMark status={eligibilityLabels[course.status]} />}
                {requirement && own && <><p className="case-meta-text">{requirementReason(requirement)}</p>
                  <div className="case-ref-list"><RequirementRefs {...refs} values={values} requirement={requirement} /></div></>}
              </td>
            </tr>
          })}</tbody>
        </table> : <p className="case-empty">No catalog courses.</p>)}
      </CasePanel>
      <CasePanel id="case-programs" title="Program requirements">
        {result?.programs.length ? result.programs.map(program => <details className="case-program" key={program.program_type}
          id={`case-${program.program_type}`} open={program.program_type === 'academic' || undefined}>
          <summary><ChevronDown aria-hidden="true" /><strong>{program.program_type === 'cte' ? 'CTE' : 'Academic'}</strong>
            <CaseStatusMark status={eligibilityLabels[program.status]} /></summary>
          <RequirementTable {...refs} requirements={program.requirements} values={values} />
        </details>) : <p className="case-empty">{courses.kind === 'loading' ? 'Loading program requirements…' : 'Program requirements are unassessed.'}</p>}
        {result && <div className="case-shared-rule-link"><button type="button" className="case-text-button"
          onClick={event => { opener.current = event.currentTarget; setInspection({ kind: 'sources' }) }}>
          View shared rules
        </button></div>}
      </CasePanel>
    </div>
    {inspection && result && <dialog ref={dialog} className="case-modal case-inspection"
      aria-labelledby="case-inspection-title" onClose={() => {
        setInspection(null)
        const target = opener.current
        const citation = queuedCitation.current
        queuedCitation.current = null
        if (target?.isConnected && citation) requestAnimationFrame(() => refs.onOpen(target, citation))
      }}>
        <div className="case-inspection-heading">
          <div><h2 className="case-modal-title" id="case-inspection-title">{focusedCourse
            ? `${focusedCourse.code} ${focusedCourse.title}` : inspection.kind === 'course'
              ? 'Course no longer available' : 'Shared course and program rules'}</h2>
            <p className="case-meta-text">{result.term.label}</p></div>
          <form method="dialog"><button type="submit" className="case-text-button case-icon-action"
            aria-label="Close" autoFocus><X aria-hidden="true" /></button></form>
        </div>
        {focusedCourse ? <CourseDetails {...refs} course={focusedCourse} term={result.term} versions={result.versions}
          values={values} onOpen={(_, citation) => {
          queuedCitation.current = citation
          dialog.current?.close()
        }} /> : inspection.kind === 'course'
          ? <p className="case-empty">Close this dialog and select a course from the current results.</p>
          : <SourceList placement={result} />}
    </dialog>}
  </>
}

export function CaseRules({ detail, ...refs }: CitationProps & { detail: CaseDetail }) {
  const [expanded, setExpanded] = useState(false)
  return <CasePanel id="case-rules" title="Rule results"
    action={detail.rules.length > 0 && <button type="button" className="case-text-button"
      aria-expanded={expanded} aria-controls="case-rule-rows"
      onClick={() => setExpanded(value => !value)}>{expanded ? 'Hide results' : `Show results (${detail.rules.length})`}</button>}>
    <div className="case-rule-summary">
      <div className="case-inline-controls">{Object.entries(outcomeLabels).map(([outcome, [label, tone]]) => {
        const count = detail.rules.filter(rule => rule.outcome === outcome).length
        return count > 0 && <CaseStatusMark key={outcome} status={[`${count} ${label.toLowerCase()}`, tone]} badge />
      })}</div>
      {detail.rules_source_name && <p className="case-meta-text">{detail.rules_source_name}</p>}
    </div>
    {detail.rules.length ? <ul id="case-rule-rows" hidden={!expanded}>{detail.rules.map(rule => <li className="case-requirement-row"
      key={rule.rule_id}><div className="case-row-heading"><h3>{rule.title}</h3><CaseStatusMark status={outcomeLabels[rule.outcome]} badge /></div>
      <div className="case-row-second"><p className="case-meta-text">{requirementReason(rule)}</p>
        <div className="case-ref-list"><RequirementRefs {...refs} requirement={rule} values={detail.values} /></div>
      </div>{rule.source && <p className="case-meta-text">{rule.source}</p>}
    </li>)}</ul> : <p className="case-empty">No rule results.</p>}
  </CasePanel>
}

const activityLabels: Record<string, string> = { reconcile: 'Reconciled packet values', correct: 'Corrected a value',
  approve: 'Approved case', reopen: 'Reopened case', resolve_issue: 'Resolved an issue', match: 'Matched roster record' }

export function CaseActivity({ audit, onAudit }: { audit: AuditEvent[]; onAudit: (target: HTMLElement) => void }) {
  const recent = audit.filter(event => !['classify', 'extract', 'validate', 'rules'].includes(event.kind)).slice(-3).reverse()
  return <CasePanel id="case-activity" title="Case activity" action={<button type="button" className="case-button"
    onClick={event => onAudit(event.currentTarget)}>Audit trail</button>}>
    {recent.length ? <ul className="case-activity-list">{recent.map((event, index) =>
      <li key={index}><time dateTime={event.ts}>{new Date(event.ts).toLocaleDateString()}</time>
        <div><strong>{activityLabels[event.kind] ?? title(event.kind)}</strong>
          <p className="case-meta-text">{event.actor}{event.reason ? ` · ${event.reason}` : ''}</p></div>
      </li>)}</ul> : <p className="case-empty">No activity yet.</p>}
  </CasePanel>
}

export function AuditHistory({ audit, pages }: { audit: AuditEvent[]; pages: SourcePage[] }) {
  return audit.length ? <ol className="case-audit-list">{audit.slice().reverse().map((event, index) =>
    <li key={index}><h3>{activityLabels[event.kind] ?? title(event.kind)}</h3>
      <p className="case-meta-text">{event.actor} · <time dateTime={event.ts}>{new Date(event.ts).toLocaleString()}</time></p>
      {event.path && <p>{event.path}</p>}
      {event.old != null && <p>Previous value · {event.old}</p>}
      {event.new != null && <p>New value · {event.new}</p>}
      {event.reason && <p>{event.reason}</p>}
      {event.evidence.map((item, evidenceIndex) => <p className="case-meta-text" key={evidenceIndex}>
        {item.page != null ? `Page ${item.page}${locateCitation(pages, item) ? '' : ' unavailable'}` : 'Source'}
        {item.method ? ` · ${item.method}` : ''} {item.snippet && <q>{item.snippet}</q>}
      </p>)}
      {Object.keys(event.detail).length > 0 && <details><summary>Event details</summary>
        <pre>{JSON.stringify(event.detail, null, 2)}</pre></details>}
    </li>)}</ol> : <p>No audit events.</p>
}
