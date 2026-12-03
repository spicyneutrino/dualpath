import { useEffect, useId, useRef, useState, type ReactNode } from 'react'
import { ChevronRight, CircleCheck, CircleMinus, CircleX, FileQuestion, TriangleAlert } from 'lucide-react'

export type QueueTone = 'review' | 'bad' | 'miss' | 'ok' | 'neutral'

export interface QueueRow {
  id: string
  label: string
  status?: string
  reason?: string
  href: string
  detail?: string
  statusTone?: QueueTone
  rules?: string
  action?: string
  actionHref?: string
}

export interface QueueLane {
  id: string
  label: string
  tone: QueueTone
  note?: string
  rows: readonly QueueRow[]
}

export interface QueueLedgerProps {
  lanes: readonly QueueLane[]
  empty?: ReactNode
  caption?: string
  laneHeadingLevel?: 2 | 3
  defaultCollapsed?: readonly string[]
  revealed?: readonly string[]
  selection?: { ids: ReadonlySet<string>; onToggle: (ids: string[], selected: boolean) => void }
}

const toneIcons = {
  review: TriangleAlert,
  bad: CircleX,
  miss: FileQuestion,
  ok: CircleCheck,
  neutral: CircleMinus,
}

function LaneButton({ lane, expanded, onToggle, controls }: {
  lane: QueueLane
  expanded: boolean
  onToggle: () => void
  controls?: string
}) {
  const Icon = toneIcons[lane.tone]
  return <button className="lane-trigger" type="button" data-tone={lane.tone}
    data-queue-control={`lane:${lane.id}`}
    aria-expanded={expanded} aria-controls={controls} onClick={onToggle}>
    <ChevronRight className="lane-chevron" aria-hidden="true" />
    <Icon className="lane-icon" aria-hidden="true" />
    {lane.label}<span className="lane-count numeric">{lane.rows.length.toLocaleString()}</span>
    {lane.note && !expanded && <span className="lane-note">{lane.note}</span>}
  </button>
}

function RowLink({ row }: { row: QueueRow }) {
  return <a className="student-link queue-row-link" href={row.href} data-queue-control={`case:${row.id}`}>
    {row.label}
    {row.detail && <span className="meta">{row.detail}</span>}
  </a>
}

function RowStatus({ row }: { row: QueueRow }) {
  const Icon = row.statusTone && toneIcons[row.statusTone]
  return <span className="queue-row-status" data-tone={row.statusTone}>
    {Icon && <Icon aria-hidden="true" />}{row.status}
  </span>
}

function RowWhy({ row }: { row: QueueRow }) {
  if (!row.status && !row.reason && !row.rules) return null
  return <div className="queue-row-why">
    {row.status && <RowStatus row={row} />}
    {row.reason && <p className="queue-row-reason">{row.reason}</p>}
    {row.rules && <p className="queue-row-rules">{row.rules}</p>}
  </div>
}

function RowAction({ row }: { row: QueueRow }) {
  return row.action ? <a className="queue-action" href={row.actionHref ?? row.href} data-queue-control={`action:${row.id}`}
    aria-label={`${row.action}: ${row.label}`}>
    {row.action}<ChevronRight aria-hidden="true" />
  </a> : null
}

export function QueueLedger({ lanes, empty = 'No students to show.', caption = 'Review queue by lane', laneHeadingLevel = 2, defaultCollapsed, revealed, selection }: QueueLedgerProps) {
  const id = useId()
  const LaneHeading = laneHeadingLevel === 3 ? 'h3' : 'h2'
  const [collapsed, setCollapsed] = useState<ReadonlySet<string>>(() => new Set(defaultCollapsed))
  const ledger = useRef<HTMLDivElement>(null)

  useEffect(() => {
    let previous: HTMLElement | undefined
    const breakpoint = window.matchMedia('(min-width: 1024px)')
    const trackFocus = (event: FocusEvent) => {
      const target = event.target
      previous = target instanceof HTMLElement && ledger.current?.contains(target) ? target : undefined
    }
    const restoreFocus = () => {
      const key = previous?.dataset.queueControl
      if (!key || previous?.getClientRects().length ||
        (document.activeElement !== document.body && document.activeElement !== previous)) return
      const matches = ledger.current?.querySelectorAll<HTMLElement>(`[data-queue-control="${CSS.escape(key)}"]`)
      Array.from(matches ?? []).find(control => control.getClientRects().length)?.focus()
    }
    document.addEventListener('focusin', trackFocus)
    breakpoint.addEventListener('change', restoreFocus)
    return () => {
      document.removeEventListener('focusin', trackFocus)
      breakpoint.removeEventListener('change', restoreFocus)
    }
  }, [])

  const [filterCollapsed, setFilterCollapsed] = useState<ReadonlySet<string>>(() => new Set())
  const revealKey = (revealed ?? []).join()
  useEffect(() => setFilterCollapsed(new Set()), [revealKey])
  const isCollapsed = (lane: string) => revealed?.includes(lane) ? filterCollapsed.has(lane) : collapsed.has(lane)

  function toggle(id: string) {
    const setLaneCollapse = revealed?.includes(id) ? setFilterCollapsed : setCollapsed
    setLaneCollapse(previous => {
      const next = new Set(previous)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  if (!lanes.some(lane => lane.rows.length)) return <div className="queue-ledger" ref={ledger}><div className="empty-state">{empty}</div></div>

  const columns = selection ? 4 : 3
  const visibleIds = lanes.flatMap(lane => isCollapsed(lane.id) ? [] : lane.rows.map(row => row.id))
  const allSelected = visibleIds.length > 0 && visibleIds.every(id => selection?.ids.has(id))
  const someSelected = visibleIds.some(id => selection?.ids.has(id))
  const selectVisible = () => selection && <label className="selection-target">
    <input type="checkbox" aria-label="Select visible cases" checked={allSelected} disabled={!visibleIds.length}
      ref={input => { if (input) input.indeterminate = someSelected && !allSelected }} data-queue-control="visible"
      onChange={event => selection.onToggle(visibleIds, event.target.checked)} />
  </label>
  const selector = (row: QueueRow) => selection && <label className="selection-target">
    <input type="checkbox" aria-label={`Select ${row.label}`} checked={selection.ids.has(row.id)}
      data-queue-control={`select:${row.id}`}
      onChange={event => selection.onToggle([row.id], event.target.checked)} />
  </label>
  return <div className="queue-ledger" ref={ledger}>
    <div className="panel ledger-desktop">
      <table className="ledger queue-table">
        <caption className="sr-only">{caption}</caption>
        <colgroup>{selection && <col className="queue-col-select" />}<col className="queue-col-student" /><col /><col className="queue-col-action" /></colgroup>
        <thead><tr>
          {selection && <th scope="col" className="queue-select-cell">{selectVisible()}</th>}
          <th scope="col">Student</th>
          <th scope="col">Why</th>
          <th scope="col">Next action</th>
        </tr></thead>
        {lanes.map(lane => {
          const expanded = !isCollapsed(lane.id)
          const controls = `${id}-desktop-${lane.id}`
          return <tbody key={lane.id} id={controls}>
            <tr className="lane-row"><th scope="rowgroup" colSpan={columns}>
              <LaneButton lane={lane} expanded={expanded} controls={controls} onToggle={() => toggle(lane.id)} />
            </th></tr>
            {expanded && (lane.rows.length ? lane.rows.map(row => <tr className="ledger-row" key={row.id} data-selected={selection?.ids.has(row.id) || undefined}>
              {selection && <td className="queue-select-cell">{selector(row)}</td>}
              <th scope="row"><RowLink row={row} /></th>
              <td><RowWhy row={row} /></td>
              <td><RowAction row={row} /></td>
            </tr>) : <tr><td className="empty-lane" colSpan={columns}>No students in this lane.</td></tr>)}
          </tbody>
        })}
      </table>
    </div>
    <div className="ledger-mobile">
      {selection && <div className="queue-select-visible">{selectVisible()}<span aria-hidden="true">Select visible cases</span></div>}
      {lanes.map((lane, index) => {
        const expanded = !isCollapsed(lane.id)
        const controls = `${id}-lane-${index}`
        return <section className="mobile-lane" key={lane.id}>
          <LaneHeading><LaneButton lane={lane} expanded={expanded} controls={controls} onToggle={() => toggle(lane.id)} /></LaneHeading>
          <ul id={controls} hidden={!expanded}>
            {expanded && (lane.rows.length ? lane.rows.map(row => <li className="queue-list-item" key={row.id}
              data-selected={selection?.ids.has(row.id) || undefined} data-selectable={!!selection || undefined}>
              {selector(row)}
              <RowLink row={row} />
              <RowWhy row={row} />
              <RowAction row={row} />
            </li>) : <li className="empty-lane">No students in this lane.</li>)}
          </ul>
        </section>
      })}
    </div>
  </div>
}
