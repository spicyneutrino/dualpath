import { useState } from 'react'
import { caseName, type CaseRow } from '../../model'
import { followUpLabel, followUpOf, formatDue } from './followUp'

export function BulkFollowUpPolicy({ rows, busy }: { rows: CaseRow[]; busy: boolean }) {
  const existing = rows.flatMap(row => {
    const followUp = followUpOf(row)
    return followUp ? [{ row, followUp }] : []
  })
  if (!existing.length) return null
  const snapshot = JSON.stringify(rows.map(row => [row.case_id, followUpOf(row)]))
  return <ExistingFollowUps key={snapshot} existing={existing} busy={busy} />
}

function ExistingFollowUps({ existing, busy }: {
  existing: { row: CaseRow; followUp: NonNullable<ReturnType<typeof followUpOf>> }[]
  busy: boolean
}) {
  const [replace, setReplace] = useState(false)
  const dueDate = ({ row, followUp }: typeof existing[number]) => <li key={row.case_id}>
    <strong>{caseName(row)}</strong>{' · '}{followUpLabel[followUp.kind]}{' '}
    <time dateTime={followUp.due_at}>{formatDue(followUp.due_at)}</time>
  </li>
  return <div className="planning-field bulk-follow-up-policy">
    <label className="planning-field">
      {existing.length} selected {existing.length === 1 ? 'case has' : 'cases have'} a follow-up
      <select name="existing" value={replace ? 'replace' : 'keep'} disabled={busy}
        onChange={event => setReplace(event.target.value === 'replace')}>
        <option value="keep">Keep existing follow-ups</option>
        <option value="replace">Reschedule existing follow-ups</option>
      </select>
    </label>
    {existing.length === 1 ? <ul className="meta bulk-follow-up-dates">{existing.map(dueDate)}</ul>
      : <details><summary>View current follow-up dates</summary>
        <ul className="meta bulk-follow-up-dates">{existing.map(dueDate)}</ul>
      </details>}
    {replace && <label className="bulk-follow-up-confirm">
      <input type="checkbox" name="confirm-replacement" required disabled={busy} />
      Replace {existing.length} existing {existing.length === 1 ? 'follow-up' : 'follow-ups'}
    </label>}
  </div>
}
