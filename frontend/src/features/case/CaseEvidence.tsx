import { useEffect, useRef, useState, type FormEvent, type MouseEvent } from 'react'
import { casePath, RequestError, type Api } from '../../api'
import {
  errorText, locateCitation, title,
  type Citation, type Evidence, type SourcePage,
} from './case-data'

export type OpenCitation = (target: HTMLElement, citation: Citation) => void

export function EvidenceRefs({ evidence, pages, label, readingPath, active, onOpen }: {
  evidence: readonly (Evidence | null)[]
  pages: SourcePage[]
  label: string
  readingPath?: string
  active?: Citation | null
  onOpen: OpenCitation
}) {
  const unique = new Map(evidence.map(item => [item?.page != null
    ? `${item.document_id}:${item.page}` : item?.method ?? '', item]))
  const ordered = Array.from(unique.values()).sort((a, b) =>
    (locateCitation(pages, a)?.number ?? a?.page ?? Infinity) -
    (locateCitation(pages, b)?.number ?? b?.page ?? Infinity))
  return <>{ordered.map((item, index) => {
    const page = locateCitation(pages, item)
    if (page && item) {
      const selected = Boolean(active && active.evidence.document_id === item.document_id &&
        active.evidence.page === item.page && active.label === label && (!readingPath || active.readingPath === readingPath))
      return <button type="button" className="case-page-ref" key={index}
        aria-label={`Page ${page.number} for ${label}`} aria-pressed={selected}
        aria-description={title(page.document.label)} title={`${title(page.document.label)} · Page ${page.number}`}
        onClick={event => onOpen(event.currentTarget, { evidence: item, page, label, readingPath })}>
        <span className="case-page-prefix">p. </span>{page.number}
      </button>
    }
    if (item?.page != null || !item) return <span className="case-meta-text" key={index}>
      {item?.page != null ? `Page ${item.page} unavailable` : 'Source unavailable'}
    </span>
    return <span key={index} className="case-meta-text">{item.method === 'roster' ? 'Roster' : item.method === 'counselor'
      ? 'Counselor' : 'Source unavailable'}</span>
  })}</>
}

type PageImage = { key: string; url: string } | { key: string; error: string; stale?: boolean }

function PacketImage({ api, caseId, page, zoom, rotation, onRefresh }: {
  api: Api; caseId: string; page: SourcePage; zoom: string; rotation: number; onRefresh: () => void
}) {
  const [image, setImage] = useState<PageImage>()
  const [attempt, retry] = useState(0)
  const preview = useRef<HTMLDivElement>(null)
  const { number, document: { sha256 } } = page
  const key = `${caseId}:${sha256}:${number}:${rotation}:${attempt}`
  useEffect(() => {
    const controller = new AbortController()
    let objectUrl: string | undefined
    const uri = `${casePath(caseId)}/pages/${number}.png?sha256=${encodeURIComponent(sha256)}&rotation=${rotation}`
    void api.response(uri, { signal: controller.signal, cache: 'no-store' }).then(response => response.blob()).then(blob => {
      if (controller.signal.aborted) return
      objectUrl = URL.createObjectURL(blob)
      setImage({ key, url: objectUrl })
    }).catch(failure => {
      if (!controller.signal.aborted) setImage({ key, error: errorText(failure),
        stale: failure instanceof RequestError && failure.status === 409 })
    })
    preview.current?.scrollTo(0, 0)
    return () => {
      controller.abort()
      if (objectUrl) URL.revokeObjectURL(objectUrl)
    }
  }, [api, caseId, key, number, rotation, sha256])

  const loaded = image?.key === key ? image : undefined
  return <div className="case-preview" data-zoom={zoom} ref={preview}
    tabIndex={zoom !== 'fit' ? 0 : undefined} role="region" aria-label="Packet page preview">
    {!loaded ? <p role="status">Loading page {number}…</p> : 'url' in loaded
      ? <img src={loaded.url} alt={`${title(page.document.label)}, page ${number}`}
        onError={() => setImage({ key, error: 'The server returned an unreadable image.' })} />
      : <div>
        <p role="alert">Page {number} could not be loaded. {loaded.error}</p>
        <button type="button" className="case-button" onClick={loaded.stale ? onRefresh : () => retry(value => value + 1)}>
          {loaded.stale ? 'Refresh case' : 'Retry page'}
        </button>
      </div>}
  </div>
}

const recoveryLabels = [
  'application_academic', 'application_cte', 'transcript', 'act_report',
  'accuplacer_report', 'recommendation', 'supplemental',
]

function PageRecovery({ api, caseId, page, onRecovered, onRefresh }: {
  api: Api; caseId: string; page: SourcePage; onRecovered: (queued: boolean) => void; onRefresh: () => void
}) {
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (submitting) return
    const fields = new FormData(event.currentTarget)
    const reason = String(fields.get('reason') ?? '').trim()
    if (!reason) {
      setError('Enter a reason for identifying this page.')
      event.currentTarget.querySelector<HTMLInputElement>('input[name="reason"]')?.focus()
      return
    }
    setError('')
    setSubmitting(true)
    try {
      const result = await api.post<{ status: string }>(`${casePath(caseId)}/pages/${page.number}/classify`, {
        label: fields.get('label'), reason, upload_sha256: page.document.sha256,
      })
      onRecovered(result.status === 'processing')
    } catch (failure) {
      setError(errorText(failure))
      setSubmitting(false)
      if (failure instanceof RequestError && failure.status === 503) onRefresh()
    }
  }

  const action = page.document.label === 'unknown' ? 'Identify this page' : 'Change page label'
  return <details className="case-page-recovery">
    <summary>{action}</summary>
    <form aria-label={action} className="case-form" onSubmit={submit}>
      <p>Choose the document type you can see. DualPath will reprocess the packet and keep your corrections.</p>
      <label>Document type
        <select name="label" defaultValue="" required disabled={submitting}>
          <option value="" disabled>Choose a type</option>
          {recoveryLabels.filter(label => label !== page.document.label)
            .map(label => <option key={label} value={label}>{title(label)}</option>)}
        </select>
      </label>
      <label>Reason for the label
        <input name="reason" required maxLength={500} disabled={submitting} />
      </label>
      {error && <p className="case-error" role="alert">{error}</p>}
      <button className="case-button case-primary" type="submit" disabled={submitting}>
        {submitting ? 'Reprocessing…' : 'Save label and reprocess'}
      </button>
    </form>
  </details>
}

export function CaseEvidence({ api, caseId, pages, page, citation, canRelabel, onPage, onRefresh }: {
  api: Api
  caseId: string
  pages: SourcePage[]
  page: SourcePage | undefined
  citation: Citation | null
  canRelabel: boolean
  onPage: (page: SourcePage) => void
  onRefresh: () => void
}) {
  const [zoom, setZoom] = useState('fit')
  const [rotationState, setRotationState] = useState({ pageKey: '', value: 0 })
  const [notice, setNotice] = useState<{ pageKey: string; text: string }>()
  const picker = useRef<HTMLSelectElement>(null)
  if (!page) return <p className="case-empty">Source pages appear after the current packet is processed.</p>
  const pageKey = `${caseId}:${page.document.sha256}:${page.number}`
  const rotation = rotationState.pageKey === pageKey ? rotationState.value : 0
  const canIdentify = canRelabel && (page.document.label === 'unknown'
    || page.document.page_classes?.some(entry => entry.page === page.number && entry.labeled_by_reviewer))
  const orderedPages = [...pages].sort((a, b) => a.number - b.number)
  return <>
    <div className="case-source-caption">
      <select className="case-page-picker" aria-label="Original page" ref={picker} value={page.number} onChange={event => {
        const selected = orderedPages.find(item => item.number === Number(event.target.value))
        if (selected) onPage(selected)
      }}>
        {orderedPages.map(item => <option key={item.number} value={item.number}>
          Page {item.number} · {title(item.document.label)}
        </option>)}
      </select>
      <label className="case-zoom"><span className="sr-only">Page zoom</span>
        <select value={zoom} onChange={event => setZoom(event.target.value)}>
          <option value="fit">Fit</option><option value="150">150%</option><option value="200">200%</option>
        </select>
      </label>
      <button type="button" className="case-button"
        onClick={() => setRotationState({ pageKey, value: (rotation + 90) % 360 })}>
        Rotate preview
      </button>
    </div>
    {notice?.pageKey === pageKey && <p className="case-source-caption case-meta-text" role="status">{notice.text}</p>}
    {canIdentify &&
      <PageRecovery key={`${pageKey}:${page.document.label}`} api={api} caseId={caseId} page={page} onRefresh={onRefresh} onRecovered={queued => {
        setNotice({ pageKey, text: queued ? 'Page labeled. The packet is queued for processing.' : 'Page labeled. Review the updated case.' })
        picker.current?.focus()
        onRefresh()
      }} />}
    <PacketImage key={`${page.document.sha256}:${page.number}`} api={api} caseId={caseId}
      page={page} zoom={zoom} rotation={rotation} onRefresh={onRefresh} />
    {citation && <div className="case-citations">
      <p role="status" className="case-citation-selection">
        <strong>{citation.label}</strong>{citation.evidence.snippet && <> · <q>{citation.evidence.snippet}</q></>}
      </p>
    </div>}
  </>
}

export function jumpWithinCase(event: MouseEvent<HTMLAnchorElement>, id: string) {
  event.preventDefault()
  const target = document.getElementById(id)
  if (!target) return
  if (target instanceof HTMLDetailsElement) target.open = true
  const focus = target.querySelector<HTMLElement>('h2, summary') ?? target
  focus.focus({ preventScroll: true })
  focus.scrollIntoView({ block: 'start' })
}
