import type { ReactNode, RefObject } from 'react'
import { ChevronDown, Clock3, ListChecks } from 'lucide-react'
import { EvidenceRefs, type OpenCitation } from './CaseEvidence'
import { CaseStatusMark } from './CaseSections'
import { fieldTitle, issueMessage, readingEvidence, type BlockerGroup, type CaseDetail, type Citation, type SourcePage } from './case-data'

export function CaseDecision({ detail, heading, count, reason, facts, note, groups, readingPaths, issueTotal, blocked, editable,
  feedback, error, next, followUp, bandRef, showBlockers, onToggleBlockers, pages, active, onOpen, onValues, onApprove, onOverride, onReopen, onSnooze, onJump, onIssues }: {
  detail: CaseDetail
  heading: string
  count?: string
  reason: string
  facts: string[]
  note?: string
  groups: BlockerGroup[]
  readingPaths: Set<string>
  issueTotal: number
  blocked: boolean
  editable: boolean
  feedback: string
  error: string
  next: ReactNode
  followUp: ReactNode
  bandRef: RefObject<HTMLElement | null>
  showBlockers: boolean
  onToggleBlockers: () => void
  pages: SourcePage[]
  active: Citation | null
  onOpen: OpenCitation
  onValues: (target: HTMLElement, path: string) => void
  onApprove: (target: HTMLElement) => void
  onOverride: (target: HTMLElement) => void
  onReopen: (target: HTMLElement) => void
  onSnooze: (target: HTMLElement) => void
  onJump: (id: string) => void
  onIssues: () => void
}) {
  const approved = detail.status === 'approved'
  const lastApproval = approved ? detail.audit.findLast(event => event.kind === 'approve') : undefined
  const overridden = lastApproval?.detail.override === true
  const accepted = Array.isArray(lastApproval?.detail.blocking_issues) ? lastApproval.detail.blocking_issues.length : 0
  return <section className="case-decision" aria-labelledby="case-decision-title" ref={bandRef} data-state={approved ? 'approved' : blocked ? 'blocked' : undefined}>
    <header className="case-decision-heading">
      <h2 id="case-decision-title" tabIndex={-1}>{heading}</h2>
      {count && <CaseStatusMark badge status={[count, blocked ? 'bad' : 'review']} />}
    </header>
    <p className="case-feedback" role="status">{feedback}</p>
    {error && <p className="case-error" role="alert">{error}</p>}
    <p className="case-next-reason">{reason}</p>
    {approved && lastApproval && <p className="case-meta-text">
      Approved by {lastApproval.actor} on <time dateTime={lastApproval.ts}>{new Date(lastApproval.ts).toLocaleDateString()}</time>
      {overridden && ` with an override that accepted ${accepted} unresolved ${accepted === 1 ? 'issue' : 'issues'}`}.
      {lastApproval.reason && ` ${lastApproval.reason}`}
    </p>}
    {facts.length > 0 && <p className="case-meta-text">On the roster: {facts.join(' · ')}</p>}
    {note && <p className="case-meta-text case-gpa-note">{note}</p>}
    <div className="case-next-controls">
      {blocked && <button id="case-review-blockers" type="button" className="case-button case-primary"
        aria-expanded={showBlockers} aria-controls="case-blocker-list" onClick={onToggleBlockers}>
        <ListChecks aria-hidden="true" />{showBlockers ? 'Hide blockers' : 'Review blockers'}
        <ChevronDown className="case-blocker-chevron" aria-hidden="true" />
      </button>}
      {approved && <button type="button" className="case-button" onClick={event => onReopen(event.currentTarget)}>Reopen for review</button>}
      {editable && !approved && !blocked && <button type="button" className="case-button case-primary"
        onClick={event => onApprove(event.currentTarget)}>Approve</button>}
      {next}
      {!approved && <button type="button" className="case-button" onClick={event => onSnooze(event.currentTarget)}>
        <Clock3 aria-hidden="true" />Snooze</button>}
      {blocked && <button type="button" className="case-text-button" onClick={event => onOverride(event.currentTarget)}>Override approval</button>}
      {issueTotal > 0 && !approved && <button type="button" className="case-text-button" aria-controls="case-issues" onClick={onIssues}>
        {issueTotal === 1 ? 'Show the open issue' : `Show all ${issueTotal} open issues`}</button>}
    </div>
    {followUp}
    {blocked && <ul id="case-blocker-list" className="case-blockers" hidden={!showBlockers} aria-label="Approval blockers by cause">{groups.filter(group => group.blocking).map(group => {
      const guidance = group.key === 'conflict' ? 'Compare the sources and choose the correct value.'
            : ['missing', 'unreadable', 'redacted'].includes(group.key) ? 'Check the source or obtain the missing information.'
              : group.key === 'pages' ? 'Open the scan to identify the page or request a clearer copy.'
                : group.key === 'missing_document' ? 'Obtain the required document and attach an updated packet.'
                  : group.key === 'rules' ? 'Review the rule and its available inputs.' : 'Review the issue and its source.'
      return <li key={group.key} className="case-blocker">
        <div className="case-row-heading"><strong>{group.label}</strong>
          <CaseStatusMark badge status={[`${group.blocking} blocking`, 'bad']} />
        </div>
        <p className="case-meta-text">{guidance}</p>
        <ul className="case-blocker-items">{group.issues.filter(issue => issue.severity === 'blocking').map(issue => {
          const path = issue.path && readingPaths.has(issue.path) ? issue.path : undefined
          const label = issue.path ? fieldTitle(issue.path) : issueMessage(issue)
          const reading = path ? detail.values[path] : undefined
          const evidence = [...issue.evidence, ...(reading ? readingEvidence(reading) : [])]
            .filter(item => item.page != null || !item.document_id)
          return <li key={issue.index} className="case-blocker-item">
            <p><strong>{label}</strong></p>
            <div className="case-inline-controls">
              {path && editable && <button type="button" className="case-button" aria-label={`Review and correct ${label}`}
                onClick={event => onValues(event.currentTarget, path)}><ListChecks aria-hidden="true" />Review and correct</button>}
              <EvidenceRefs pages={pages} active={active} onOpen={onOpen} evidence={evidence} label={label} readingPath={path} />
            </div>
          </li>
        })}</ul>
      </li>
    })}</ul>}
    {groups.some(group => group.key === 'rules') && detail.rules.length > 0 && !approved &&
      <button type="button" className="case-text-button case-rule-review" onClick={() => onJump('case-rules')}>Review rule results</button>}
  </section>
}
