import { useLayoutEffect, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { FileScan, Info, Search, X } from 'lucide-react'
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '../../components/ui/dialog'
import { Input } from '../../components/ui/input'
import { EvidenceRefs, type OpenCitation } from './CaseEvidence'
import { errorText, fieldTitle, needsAttention, reviewFieldCount, title, type Citation, type Reading, type SourcePage } from './case-data'

const identityOrder = ['fields.student.first_name', 'fields.student.last_name', 'fields.student.student_id']
const readingOrder = (path: string) => {
  const position = identityOrder.indexOf(path)
  return position === -1 ? identityOrder.length : position
}

const readingId = (path: string) => `case-reading-${encodeURIComponent(path)}`

const fieldGroups = ['Student', 'School', 'Application', 'Transcript', 'Assessments', 'Other fields'] as const

function fieldGroup(path: string): typeof fieldGroups[number] {
  if (path.startsWith('fields.student.')) return 'Student'
  if (path.startsWith('fields.school.')) return 'School'
  if (/^fields\.(application|certification|recommendation)\./.test(path)) return 'Application'
  if (path.startsWith('fields.transcript.') || path.startsWith('terms[')) return 'Transcript'
  if (path.startsWith('tests[')) return 'Assessments'
  return 'Other fields'
}

function termText(key: string) {
  return key.replace(/^(\d{4})(\d{4})(?=$|[@#])/, '$1–$2')
}

function attemptText(key: string) {
  const monthYear = /^(0[1-9]|1[0-2])((?:19|20)\d{2})$/.exec(key)
  if (monthYear) return `${monthYear[2]}-${monthYear[1]}`
  const yearFirst = /^((?:19|20)\d{2})(0[1-9]|1[0-2])(\d{2})?$/.exec(key)
  if (yearFirst) return yearFirst.slice(1).filter(Boolean).join('-')
  return key === 'nodate' ? 'Date not recorded' : key
}

function reviewFieldLabel(path: string, values: Map<string, string | null>) {
  const course = /^(terms\[([^\]]+)\]\.courses\[([^\]]+)\])\.(.+)$/.exec(path)
  if (course) {
    const [, base, term, courseKey, column] = course
    const name = values.get(`${base}.name`) || title(courseKey.split('#')[0])
    const entry = courseKey.split('#')[1]
    const context = [termText(term), entry && `Entry ${entry}`].filter(Boolean).join(' · ')
    return `${name} · ${title(column.replaceAll('.', ' '))} · ${context}`
  }
  const attempt = /^tests\[[^\]@]+@([^\]]+)\]/.exec(path)
  return attempt ? `${fieldTitle(path)} · ${attemptText(attempt[1])}` : fieldTitle(path)
}

export function CaseValues({ readings, pages, active, editable, refreshing, readError, focus, comparison, onCompare,
  onOpen, onSave, onSaved, onDismiss, onReturnFocus, onRetryRefresh }: {
  readings: Reading[]
  pages: SourcePage[]
  active: Citation | null
  editable: boolean
  refreshing: boolean
  readError: string
  focus?: { path: string; single?: boolean }
  comparison?: ReactNode
  onCompare: () => void
  onOpen: OpenCitation
  onSave: (reading: Reading, value: string, reason: string) => Promise<unknown>
  onSaved: (count: number) => void
  onDismiss: () => void
  onReturnFocus: () => void
  onRetryRefresh: () => void
}) {
  const [query, setQuery] = useState('')
  const [singleField, setSingleField] = useState(Boolean(focus?.single))
  const [attentionOnly, setAttentionOnly] = useState(false)
  const [drafts, setDrafts] = useState<Record<string, string>>({})
  const [reason, setReason] = useState('')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [savedCount, setSavedCount] = useState(0)
  const [confirmDiscard, setConfirmDiscard] = useState(false)
  const [mobileDocument, setMobileDocument] = useState(false)
  const [expandedEvidence, setExpandedEvidence] = useState<string>()
  const search = useRef<HTMLInputElement>(null)
  const reasonInput = useRef<HTMLInputElement>(null)
  const documentPane = useRef<HTMLElement>(null)
  const returnCitation = useRef<HTMLElement | null>(null)
  const returnFromDiscard = useRef<HTMLElement | null>(null)
  const keepEditingButton = useRef<HTMLButtonElement>(null)
  const inFlight = useRef(false)
  const changed = readings.filter(reading => drafts[reading.path] !== undefined &&
    drafts[reading.path] !== (reading.raw ?? ''))
  const attentionCount = readings.filter(needsAttention).length
  const valuesByPath = new Map(readings.map(reading => [reading.path, reading.raw]))
  const labels = new Map(readings.map(reading => [reading.path, reviewFieldLabel(reading.path, valuesByPath)]))
  const visible = readings.filter(reading => reading.path in drafts ||
    (singleField ? reading.path === focus?.path : (!attentionOnly || needsAttention(reading)) &&
      (labels.get(reading.path) ?? '').toLowerCase().includes(query.trim().toLowerCase())))
    .sort((a, b) => readingOrder(a.path) - readingOrder(b.path))
  const groups = new Map<string, Reading[]>()
  for (const reading of visible) {
    const group = fieldGroup(reading.path)
    const items = groups.get(group)
    if (items) items.push(reading)
    else groups.set(group, [reading])
  }

  function focusReading(path?: string) {
    const input = path && document.getElementById(readingId(path))
    if (input instanceof HTMLInputElement) {
      input.focus()
      return
    }
    search.current?.focus()
  }

  useLayoutEffect(() => {
    if (!focus) return
    setMobileDocument(false)
    setQuery('')
    setAttentionOnly(false)
    setSingleField(Boolean(focus.single))
    const frame = requestAnimationFrame(() => focusReading(focus.path))
    return () => cancelAnimationFrame(frame)
  }, [focus])

  function showValues() {
    setMobileDocument(false)
    const target = returnCitation.current
    returnCitation.current = null
    if (target) requestAnimationFrame(() => {
      if (target.getClientRects().length) target.focus()
    })
  }

  useLayoutEffect(() => {
    if (confirmDiscard) keepEditingButton.current?.focus()
  }, [confirmDiscard])

  function keepEditing() {
    setConfirmDiscard(false)
    const previous = returnFromDiscard.current
    returnFromDiscard.current = null
    if (previous?.getClientRects().length) previous.focus()
    else search.current?.focus()
  }

  function dismiss() {
    if (inFlight.current) return
    if (confirmDiscard) {
      keepEditing()
    } else if (changed.length) {
      const current = document.activeElement
      returnFromDiscard.current = current instanceof HTMLElement ? current : null
      setConfirmDiscard(true)
    } else {
      onDismiss()
    }
  }

  function update(reading: Reading, value: string) {
    setError('')
    setConfirmDiscard(false)
    setSavedCount(0)
    setDrafts(previous => {
      if (value !== (reading.raw ?? '')) return { ...previous, [reading.path]: value }
      const next = { ...previous }
      delete next[reading.path]
      return next
    })
  }

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!editable || !changed.length || inFlight.current || refreshing || readError || confirmDiscard) return
    const blank = changed.find(reading => !drafts[reading.path].trim())
    if (blank) {
      setError(`Enter a new value for ${labels.get(blank.path) ?? fieldTitle(blank.path)} or restore the previous value.`)
      focusReading(blank.path)
      return
    }
    if (!reason.trim()) {
      setError('Enter a reason for these changes.')
      reasonInput.current?.focus()
      return
    }

    setError('')
    setConfirmDiscard(false)
    setSavedCount(0)
    inFlight.current = true
    setSaving(true)
    let count = 0
    try {
      for (const reading of changed) {
        await onSave(reading, drafts[reading.path], reason.trim())
        count += 1
        setDrafts(previous => {
          const next = { ...previous }
          delete next[reading.path]
          return next
        })
      }
      setReason('')
    } catch (failure) {
      const failedPath = changed[count].path
      const failed = labels.get(failedPath) ?? fieldTitle(failedPath)
      setError(`Could not save ${failed}. ${errorText(failure)}`)
    } finally {
      if (count) {
        setSavedCount(count)
        onSaved(count)
      }
      inFlight.current = false
      setSaving(false)
    }
  }

  return <Dialog open>
    <DialogContent className="case-modal case-values-dialog" data-compare={comparison ? '' : undefined}
      showCloseButton={false}
      onOpenAutoFocus={event => { event.preventDefault(); focusReading(focus?.path) }}
      onCloseAutoFocus={event => { event.preventDefault(); onReturnFocus() }}
      onPointerDownOutside={event => event.preventDefault()}
      onEscapeKeyDown={event => { event.preventDefault(); dismiss() }}>
      <header className="case-values-header">
        <div>
          <DialogTitle className="case-modal-title">Extracted values</DialogTitle>
          <p className="case-meta-text">{singleField && focus ? labels.get(focus.path) : reviewFieldCount(readings.length, attentionCount)}</p>
          <DialogDescription className="sr-only">Review the values on file.{editable ? ' Corrections are recorded in the audit trail.' : ''}</DialogDescription>
        </div>
        <div className="case-inline-controls">
          {pages.length > 0 && <button type="button" className="case-button" aria-expanded={Boolean(comparison)}
            onClick={() => {
              if (comparison) showValues()
              else setMobileDocument(true)
              onCompare()
            }}>
            <FileScan aria-hidden="true" />{comparison ? 'Hide original' : 'Show original'}
          </button>}
          <button type="button" className="case-text-button case-icon-action" aria-label="Close extracted values"
            disabled={saving} onClick={dismiss}><X aria-hidden="true" /></button>
        </div>
      </header>
      {confirmDiscard && <div className="case-values-message">
        <p id="case-values-discard" role="alert">Discard your unsaved changes?</p>
        <div className="case-inline-controls">
          <button type="button" className="case-button" onClick={onDismiss}>Discard changes</button>
          <button type="button" className="case-button case-primary" ref={keepEditingButton}
            aria-describedby="case-values-discard" onClick={keepEditing}>Keep editing</button>
        </div>
      </div>}
      {readError && <div className="case-values-message">
        <p role="alert">Could not refresh the case. Saved corrections are still shown.</p>
        <button type="button" className="case-button" disabled={refreshing} onClick={() => {
          search.current?.focus()
          onRetryRefresh()
        }}>{refreshing ? 'Refreshing…' : 'Retry refresh'}</button>
      </div>}
      {comparison && <div className="case-values-mobile-switch case-reading-filter" role="group" aria-label="Comparison pane">
        <button type="button" aria-pressed={!mobileDocument} onClick={showValues}>Values</button>
        <button type="button" aria-pressed={mobileDocument} onClick={() => setMobileDocument(true)}>Original</button>
      </div>}
      <div className="case-values-body" data-mobile-document={comparison && mobileDocument ? '' : undefined}>
        <form className="case-values-form" onSubmit={submit} aria-busy={saving || refreshing}>
          {singleField ? <div className="case-values-tools">
            <button type="button" className="case-button" onClick={() => {
              setSingleField(false)
              requestAnimationFrame(() => search.current?.focus())
            }}>Show all fields</button>
          </div> : <div className="case-values-tools">
            <label className="case-values-search"><Search aria-hidden="true" />
              <Input type="search" ref={search} aria-label="Find a field" placeholder="Find a field"
                value={query} onChange={event => setQuery(event.target.value)}
                onKeyDown={event => { if (event.key === 'Enter') event.preventDefault() }} />
            </label>
            <div className="case-reading-filter case-values-filter" role="group" aria-label="Value filter">
              <button type="button" aria-pressed={!attentionOnly} onClick={() => setAttentionOnly(false)}>All fields</button>
              <button type="button" aria-pressed={attentionOnly} onClick={() => setAttentionOnly(true)}>Needs attention</button>
            </div>
          </div>}
          <div className="case-values-list">
            {visible.length ? fieldGroups.map(group => {
              const items = groups.get(group)
              return items && <section key={group} className="case-value-group" aria-label={group}>
                <h3>{group}</h3>
                <ul>{items.map(reading => {
                  const label = labels.get(reading.path) ?? fieldTitle(reading.path)
                  const dirty = reading.path in drafts
                  const id = readingId(reading.path)
                  const state = needsAttention(reading) && (reading.state === 'present' ? 'Needs review' : title(reading.state))
                  const excerpts = reading.evidence.filter(item => {
                    const snippet = item.snippet?.trim()
                    return snippet && snippet !== reading.raw?.trim() &&
                      !/^(typed|handwritten|blank|redaction|signature|checkbox|seal)$/i.test(snippet)
                  }).sort((a, b) => (a.page ?? Infinity) - (b.page ?? Infinity))
                  const candidates = [...reading.candidates].sort((a, b) =>
                    (a.evidence?.page ?? Infinity) - (b.evidence?.page ?? Infinity))
                  const details = reading.corrected || excerpts.length > 0 || candidates.length > 0
                  const showEvidence = expandedEvidence === reading.path
                  const refs = { pages, active, label, readingPath: reading.path,
                    onOpen: ((target, citation) => {
                      setMobileDocument(true)
                      onOpen(target, citation)
                      requestAnimationFrame(() => {
                        if (!target.getClientRects().length) {
                          returnCitation.current = target
                          documentPane.current?.focus()
                        }
                      })
                    }) satisfies OpenCitation }
                  const sources = reading.evidence.filter(item =>
                    item.page != null || item.method === 'roster' || item.method === 'counselor')
                  return <li key={reading.path} className="case-value-row" data-dirty={dirty || undefined}
                    data-current={active?.readingPath === reading.path || undefined}>
                    <div className="case-value-label">
                      <label htmlFor={id}>{label}</label>
                      <div id={`${id}-status`}>
                        {state && <span>{state}</span>}
                        {dirty ? <span>Unsaved</span> : reading.corrected && <span>Corrected</span>}
                      </div>
                    </div>
                    <Input id={id} aria-describedby={`${id}-status`} value={drafts[reading.path] ?? reading.raw ?? ''}
                      placeholder={reading.raw || 'No value'} readOnly={!editable || saving || refreshing || Boolean(readError)}
                      onChange={event => update(reading, event.target.value)} />
                    <div className="case-value-source">
                      <EvidenceRefs {...refs} evidence={sources} />
                      {dirty && <button type="button" className="case-text-button"
                        aria-label={`Restore ${label}`} disabled={saving || refreshing}
                        onClick={() => update(reading, reading.raw ?? '')}>Restore</button>}
                    </div>
                    {details && <button type="button" className="case-text-button case-value-info"
                      aria-label={`Field evidence for ${label}`} title={`Field evidence for ${label}`}
                      aria-expanded={showEvidence} aria-controls={`${id}-evidence`}
                      onClick={() => setExpandedEvidence(showEvidence ? undefined : reading.path)}>
                      <Info aria-hidden="true" />
                    </button>}
                    {details && <div id={`${id}-evidence`} hidden={!showEvidence} className="case-value-evidence">
                      {showEvidence && <>
                        {reading.corrected && <p><strong>Original value</strong> · {reading.original_raw || 'No value'}</p>}
                        {excerpts.length > 0 && <ul aria-label="Source excerpts">{excerpts.map((item, index) =>
                          <li key={index}><q>{item.snippet}</q><EvidenceRefs {...refs} evidence={[item]} /></li>)}</ul>}
                        {candidates.length > 0 && <>
                          <p><strong>Alternative readings</strong></p>
                          <ul aria-label="Alternative readings">{candidates.map((candidate, index) =>
                            <li key={index}>{candidate.raw ?? 'No value'} · {title(candidate.state)}
                              {candidate.evidence && <EvidenceRefs {...refs} evidence={[candidate.evidence]} />}
                            </li>)}</ul>
                        </>}
                      </>}
                    </div>}
                  </li>
                })}</ul>
              </section>
            }) : <p className="case-empty">{query ? 'No matching fields.'
              : attentionOnly ? 'No fields need attention.' : 'No values were extracted.'}</p>}
          </div>
          <footer className="case-values-footer">
            {changed.length > 0 && <label className="case-values-reason">
              Reason for change
              <Input ref={reasonInput} value={reason} readOnly={saving}
                onChange={event => setReason(event.target.value)} />
            </label>}
            {error && <p role="alert" className="case-error">{error}</p>}
            <div className="case-values-actions">
              <span role="status" className="case-meta-text">
                {changed.length > 0 && `${changed.length} unsaved ${changed.length === 1 ? 'change' : 'changes'}`}
                {savedCount > 0 && `${changed.length ? ' · ' : ''}${savedCount} ${savedCount === 1 ? 'correction' : 'corrections'} saved`}
              </span>
              {editable && <button type="submit" className="case-button case-primary"
                disabled={!changed.length || saving || refreshing || Boolean(readError) || confirmDiscard}>{saving ? 'Saving…' : 'Save changes'}</button>}
            </div>
          </footer>
        </form>
        {comparison && <section className="case-values-document" aria-label="Original scan" tabIndex={-1} ref={documentPane}>
          <h3>Original scan</h3>
          {comparison}
        </section>}
      </div>
    </DialogContent>
  </Dialog>
}
