import { useRef } from 'react'
import { Button } from '../../components/ui/button'

export type Candidate = {
  case_id: string | null
  student_name: string
  identifiers: Record<string, string>
  score: number
  reasons?: string[]
}
export type AmbiguousMatch = {
  secondary_key: string
  name: string
  identifiers: Record<string, string>
  reasons: string[]
  candidates: Candidate[]
}

export const identifierText = (values: Record<string, string>) => Object.entries(values)
  .map(([key, value]) => `${key.replaceAll('_', ' ')}: ${value}`).join(' · ')

const NAME_ONLY = 'name-only match requires counselor confirmation'
const readable = (reason: string) => reason.replaceAll('_', ' ')
const evidence = (item: AmbiguousMatch, candidate: Candidate) =>
  (candidate.reasons?.length ? candidate.reasons : item.reasons).filter(reason => reason !== NAME_ONLY).map(readable)

function CandidateList({ item, candidates }: { item: AmbiguousMatch; candidates: Candidate[] }) {
  return <ul className="imports-candidates">{candidates.map((candidate, position) => <li key={candidate.case_id ?? position}>
    <strong>{candidate.student_name}</strong>
    {identifierText(candidate.identifiers) && <span className="meta">{identifierText(candidate.identifiers)}</span>}
    {evidence(item, candidate).length > 0 && <span className="imports-evidence">{evidence(item, candidate).join(' · ')}</span>}
  </li>)}</ul>
}

// A bulk link is offered only for a lone candidate that matches on an identifier or birth date
// with no conflicting field. Name-only matches always stay per-row decisions.
export function trustedCandidate(item: AmbiguousMatch) {
  if (item.candidates.length !== 1) return undefined
  const [candidate] = item.candidates
  const reasons = candidate.reasons ?? []
  const exactId = reasons.some(reason => /^(student_id|local_student_id|act_id) exact$/.test(reason))
  const exactNameAndBirthDate = ['first name exact', 'last name exact', 'dob exact'].every(reason => reasons.includes(reason))
  return candidate.case_id && (exactId || exactNameAndBirthDate) && !reasons.some(reason => /mismatch|differs/.test(reason))
    ? candidate : undefined
}

export function MatchReview({ matches, choices, disabled, onChoose, onChooseMany }: {
  matches: AmbiguousMatch[]
  choices: Record<string, string>
  disabled: boolean
  onChoose: (key: string, caseId: string) => void
  onChooseMany: (next: Record<string, string>) => void
}) {
  const firstChoice = useRef<HTMLSelectElement>(null)
  const trusted = matches.flatMap(item => {
    const candidate = trustedCandidate(item)
    return candidate?.case_id ? [[item.secondary_key, candidate.case_id] as const] : []
  })
  const linked = matches.filter(item => choices[item.secondary_key]).length
  return <div className="imports-review">
    {(trusted.length > 0 || linked > 0) && (
      <div className="imports-review-tools">
        {trusted.length > 0 && <Button type="button" variant="outline" disabled={disabled}
          onClick={() => onChooseMany({ ...choices, ...Object.fromEntries(trusted) })}>
          Select {trusted.length} ID or birth-date {trusted.length === 1 ? 'match' : 'matches'}
        </Button>}
        {linked > 0 && <Button type="button" variant="ghost" disabled={disabled} onClick={() => {
          firstChoice.current?.focus()
          onChooseMany({})
        }}>
          Clear selections
        </Button>}
      </div>
    )}
    <table className="imports-matches" aria-label="Potential roster matches">
      <thead><tr>
        <th scope="col">Roster row</th>
        <th scope="col">Candidate students and evidence</th>
        <th scope="col">Action</th>
      </tr></thead>
      <tbody>{matches.map((item, index) => {
        const shown = item.candidates.filter((candidate, position) => position < 2 || candidate.case_id === choices[item.secondary_key])
        const remaining = item.candidates.filter(candidate => !shown.includes(candidate))
        return <tr key={item.secondary_key}>
          <th scope="row" data-label="Roster row">
            <strong>{item.name || item.secondary_key}</strong>
            {identifierText(item.identifiers) && <span className="meta">{identifierText(item.identifiers)}</span>}
          </th>
          <td data-label="Candidates">
            <CandidateList item={item} candidates={shown} />
            {remaining.length > 0 && <details className="imports-more-candidates">
              <summary>{remaining.length} more {remaining.length === 1 ? 'candidate' : 'candidates'}</summary>
              <CandidateList item={item} candidates={remaining} />
            </details>}
          </td>
          <td data-label="Action">
            <select ref={index === 0 ? firstChoice : undefined} aria-label={`Link ${item.name || item.secondary_key}`} disabled={disabled}
              value={choices[item.secondary_key] ?? ''} onChange={event => onChoose(item.secondary_key, event.target.value)}>
              <option value="">Leave unlinked</option>
              {item.candidates.map(candidate => {
                if (!candidate.case_id) return null
                const id = ['student_id', 'local_student_id', 'act_id', 'date_of_birth'].map(key => candidate.identifiers[key])
                  .find(value => value && item.candidates.filter(other => Object.values(other.identifiers).includes(value)).length === 1)
                return <option key={candidate.case_id} value={candidate.case_id}>
                  Link to {candidate.student_name}{item.candidates.length > 1 && ` · ${id || candidate.case_id.slice(0, 8)}`}
                </option>
              })}
            </select>
          </td>
        </tr>
      })}</tbody>
    </table>
  </div>
}
